"""Independent judge: which awaiting bets does this message of the user settle, and how?

Real work is not sequential. A user may ask for A, then B, test A on a server
an hour later and say "A is fine" while B is still untested, or say "everything
done today is fine". So a message is not assumed to be the verdict on the last
piece of work. The judge sees every piece of work still awaiting a verdict
(original request, what the agent said it delivered, its claim, when) and the
user's message, in ONE call, and gives a verdict for each:

  accepted     -> won
  correction   -> lost
  new_request  -> void   (the user changed what they themselves had asked for in THAT work)
  unrelated    -> stays awaiting (the message is not a verdict on that work)
  ambiguous    -> stays awaiting, and the user is asked which work the message referred to

It never runs inside the user's path: it is launched as a background hook. It
is a separate model call with every hook disabled, so it is not the agent
judging its own bet and it cannot recurse into delfi.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request

from . import config, db
from .util import log_error, now

LABELS = ("accepted", "correction", "new_request", "unrelated", "ambiguous")
OUTCOMES = {
    "accepted": ("won", 1),
    "correction": ("lost", 0),
    "new_request": ("void", None),
}
MAX_BATCH = 20
MODEL_OVERRIDE: str | None = None  # `delfi rejudge --model sonnet`: a stronger judge for one run

PROMPT = """\
You are an impartial judge for a calibration study of an AI coding agent. The user works on several pieces \
of work, often verifies them later (for example on a server), and may give a verdict on any of them at any \
time: on one, on several, or on all of them at once (e.g. "everything done today is fine").

PIECES OF WORK AWAITING THE USER'S VERDICT:
{works}

THE USER'S MESSAGE (written {written}):
<<<{reply}>>>

The question for each piece of work is: did the user accept it WITHOUT asking for any change to it?
Words like "today" in the message refer to the date the message was written, shown above.

For EACH piece of work above, give one label about that piece of work only:
- accepted: the message says this work is fine, works, is approved, or was deployed/tested successfully.
- correction: the message says this work is wrong, broken, or fails to do what its original request asked \
(explicitly, or as any competent engineer would understand it). ALSO a correction: an approval that comes \
with changes to what the agent delivered ("ok, but...", "all fine except...", "tutto ok a parte..."), when \
the changes concern choices the agent made itself (layout, placement, wording, behaviour) or pieces the \
original request implied but the agent left out. Pointing out what the agent missed is a correction even when \
it is phrased as a question or comes with pasted content ("but I also have these settings, ...").
Give a correction ONLY to the piece(s) of work that produced the problem. When several pieces are open, a \
complaint about one is unrelated to the others. A piece of work that is an operation (commit, push, package, \
deploy, rename, restart) is corrected only if the operation itself went wrong, never because the content it \
carried belongs to another piece of work that is wrong.
- new_request: the user changes something THEY had already specified, in the original request or in an \
earlier instruction it quotes (a change of mind: if the request said DD/MM/YYYY and the agent did DD/MM/YYYY, \
asking for YYYY-MM-DD is new_request; if the user asked for "icon only" and now wants the label back on \
mobile, that is new_request). Also new_request: asking for something new that the original request did not \
cover ("now also add spinners everywhere", "it could even skip the confirmation"), or dropping the work. \
Test: would a careful engineer, given only the original request, have been expected to do it? If yes and the \
agent did not, it is a correction; if no, it is new_request.
If the message approves this work AND asks for something new on top ("ok for the decisions, but could we also \
try with the other account?"), the work was accepted: label it accepted, not new_request.
- unrelated: the message gives no verdict on this work. This includes: asking for different work; asking a \
question, including what the agent meant by a word or how something works, unless it reports a defect; asking to continue, go on, or do the next step ("go on", "concludi step 3", "next phase"); asking \
the agent to do something operational (restart a server, push, commit); and reporting that the user carried \
out a step the agent gave them ("done", "fatto", "copied", "installed"), unless the user also says the \
result works or fails. Moving on is NOT a verdict.
- ambiguous: the message looks like a verdict, but you cannot tell whether it is about this work or another \
one (e.g. just "ok" while several are open). Never guess: say ambiguous.

A general approval ("everything is fine", "all done today is ok", "tutto a posto per oggi") applies to EVERY \
piece of work above that it plausibly covers: label all of them accepted, consistently, unless the message \
excludes one. Do not accept one and leave another delivered in the same period as unrelated.

Answer with JSON only, no other text, one entry per piece of work:
{{"verdicts": [{{"id": <number>, "label": "<accepted|correction|new_request|unrelated|ambiguous>", \
"reason": "<one short sentence>"}}]}}"""


def _clip(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text[:n] + ("..." if len(text) > n else "")


def _when(ts) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "unknown"


def build_prompt(bets, reply: str, written: float | None = None) -> str:
    blocks = []
    for b in bets[:MAX_BATCH]:
        block = (f"[#{b['id']}] (delivered {_when(b['created_at'])})\n"
                 f"Original request: <<<{_clip(b['request'] or '(not recorded)', 700)}>>>\n"
                 f"What the agent said it delivered: <<<{_clip(b['delivered'] or '(not recorded)', 700)}>>>\n"
                 f"The agent's claim: <<<{_clip(b['claim'], 250)}>>>")
        if b["ambiguous_reply"]:
            block += (f"\nEarlier the user wrote this ambiguous message about it and was asked which work it "
                      f"referred to: <<<{_clip(b['ambiguous_reply'], 300)}>>>. If the message below identifies "
                      "this work, give the verdict that the earlier message expressed.")
        blocks.append(block)
    return PROMPT.format(works="\n\n".join(blocks), reply=_clip(reply, 1500), written=_when(written or now()))


def parse(text: str, ids) -> dict[int, tuple[str, str]]:
    """{bet id: (label, reason)} from a model answer, tolerating code fences and chatter."""
    out: dict[int, tuple[str, str]] = {}
    if not text:
        return out
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return out
    try:
        obj = json.loads(text[start:end + 1])
    except ValueError:
        return out
    items = obj.get("verdicts") if isinstance(obj, dict) else None
    if items is None and isinstance(obj, dict) and "label" in obj:
        items = [dict(obj, id=next(iter(ids), None))]  # a single verdict for a single piece of work
    wanted = set(ids)
    for item in items or []:
        try:
            bet_id = int(str(item.get("id")).lstrip("#"))
        except (TypeError, ValueError):
            continue
        label = str(item.get("label", "")).strip().lower()
        if label == "unclear":
            label = "unrelated"
        if bet_id in wanted and label in LABELS:
            out[bet_id] = (label, str(item.get("reason", ""))[:200])
    return out


# ---------------------------------------------------------------- backends

def _log(line: str) -> None:
    """Every judge call is logged, including the ones that produce no verdict."""
    try:
        with open(config.judge_log_path(), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line.replace("\n", " | ")[:2000] + "\n")
    except OSError:
        pass


def _claude_cli() -> str | None:
    override = os.environ.get("DELFI_CLAUDE") or config.load().get("claude_path")
    if override and os.path.exists(override):
        return override
    return shutil.which("claude")


def backend() -> str:
    """Which judge is available: 'api', 'claude-cli' or 'heuristic'."""
    cfg = config.load()
    if cfg.get("judge", "auto") == "heuristic":
        return "heuristic"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "api"
    if _claude_cli():
        return "claude-cli"
    return "heuristic"


def _ask_api(prompt: str, cfg: dict) -> str:
    body = json.dumps({
        "model": MODEL_OVERRIDE or cfg.get("judge_model_api", "claude-sonnet-5-5"),
        "max_tokens": 1500,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return "".join(part.get("text", "") for part in data.get("content", []))


def _ask_cli(prompt: str, cfg: dict, raw: dict | None = None) -> str:
    exe = _claude_cli()
    # Every hook off in the judge's own session: no delfi inside the judge, no recursion.
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump({"disableAllHooks": True}, fh)
        settings = fh.name
    try:
        env = dict(os.environ, DELFI_DISABLED="1")
        proc = subprocess.run(
            [exe, "-p", "--model", MODEL_OVERRIDE or cfg.get("judge_model_cli", "sonnet"), "--settings", settings],
            input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180, env=env,
        )
        if raw is not None:
            raw.update(exe=exe, returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
        _log(f"cli exe={exe} rc={proc.returncode} stdout={proc.stdout.strip()[:800]!r} "
             f"stderr={proc.stderr.strip()[:400]!r}")
        return proc.stdout
    finally:
        try:
            os.unlink(settings)
        except OSError:
            pass


def ask(prompt: str, ids, raw: dict | None = None) -> dict[int, tuple[str, str]]:
    """One model call for every piece of work in the prompt."""
    cfg = config.load()
    kind = backend()
    try:
        if kind == "api":
            text = _ask_api(prompt, cfg)
            if raw is not None:
                raw.update(exe="api", returncode=0, stdout=text, stderr="")
            _log(f"api stdout={text.strip()[:800]!r}")
        elif kind == "claude-cli":
            text = _ask_cli(prompt, cfg, raw)
        else:
            return {}
        verdicts = parse(text, ids)
        missing = [i for i in ids if i not in verdicts]
        if missing:
            _log(f"NO VERDICT for {missing}: the answer above did not contain one")
        return verdicts
    except Exception as exc:  # noqa: BLE001 - a failed judge leaves the bets awaiting
        _log(f"ERROR {type(exc).__name__}: {exc}")
        log_error("judge")
    return {}


# ------------------------------------------------------------------ verdicts

def note(conn, bet_id: int, text: str) -> None:
    """Append to the bet's judge history, shown by `delfi bets <id>`."""
    line = time.strftime("%Y-%m-%d %H:%M ") + " ".join(text.split())[:300]
    conn.execute("UPDATE bets SET judge_log = COALESCE(judge_log || char(10), '') || ? WHERE id=?",
                 (line, bet_id))


def apply(conn, bet, label: str, reason: str, reply: str) -> None:
    note(conn, bet["id"], f"{label}: {reason}  <- \"{_clip(reply, 80)}\"")
    if label == "unrelated":
        # Not a verdict on this work: the bet keeps waiting for one.
        conn.execute("UPDATE bets SET pending_reply=0 WHERE id=?", (bet["id"],))
        return
    if label == "ambiguous":
        # Never guess: keep waiting and ask the user which work the message was about.
        conn.execute("UPDATE bets SET pending_reply=0, ambiguous_reply=?, clarify_asked=0 WHERE id=?",
                     (reply[:300], bet["id"]))
        return
    status, outcome = OUTCOMES[label]
    conn.execute(
        """UPDATE bets SET status=?, outcome=?, label=?, judge_reason=?, resolver='judge',
                          reply_excerpt=?, resolved_at=?, pending_reply=0, shown=0,
                          ambiguous_reply=NULL
           WHERE id=?""",
        (status, outcome, label, reason, reply[:300], now(), bet["id"]),
    )


def awaiting_in_project(conn, project: str):
    return conn.execute(
        "SELECT * FROM bets WHERE project=? AND status='awaiting' ORDER BY id", (project,)
    ).fetchall()


def run_for_prompt(project: str, prompt: str, wait_seconds: float = 15.0) -> int:
    """Background hook: one judge call for every bet that this message may settle."""
    if backend() == "heuristic":
        return 0
    excerpt = prompt[:300]
    deadline = time.time() + wait_seconds
    while True:
        with db.connect() as conn:
            if not awaiting_in_project(conn, project):
                return 0  # nothing waits for a verdict: no reason to wait or to call the model
            bets = conn.execute(
                """SELECT * FROM bets WHERE project=? AND status='awaiting' AND pending_reply=1
                   AND reply_excerpt=? ORDER BY id DESC LIMIT ?""",
                (project, excerpt, MAX_BATCH),
            ).fetchall()
        if bets or time.time() >= deadline:
            break
        time.sleep(0.5)  # the synchronous hook may not have marked them yet
    if not bets:
        return 0
    bets = list(reversed(bets))
    ids = [b["id"] for b in bets]
    verdicts = ask(build_prompt(bets, prompt), ids)  # outside any open transaction
    with db.connect() as conn:
        for bet in bets:
            if bet["id"] in verdicts:
                apply(conn, bet, *verdicts[bet["id"]], prompt)
            else:
                # No verdict (see judge.log): keep waiting, but say so.
                conn.execute("UPDATE bets SET pending_reply=0 WHERE id=?", (bet["id"],))
                note(conn, bet["id"], f"judge gave no verdict (see judge.log) <- \"{_clip(prompt, 80)}\"")
    return len(verdicts)


def rejudge(bets, dry_run: bool = False, progress=None) -> list[tuple]:
    """Re-judge verdicts that came from a user's message (CLI `delfi rejudge`).

    Each bet is judged again on the message that settled it. If that message turns out not to be a
    verdict on the work (unrelated or ambiguous), the bet becomes void: the conversation is over, so no
    other verdict will come. Returns [(bet id, old status, new status, label, reason)] for every change.

    The model is called outside any database transaction, so a long re-judge never blocks the hooks of
    a session that is running at the same time.
    """
    by_reply: dict[str, list] = {}
    for b in bets:
        by_reply.setdefault(b["reply_excerpt"] or "", []).append(b)
    changes = []
    for n, (reply, group) in enumerate(by_reply.items(), 1):
        if progress:
            progress(n, len(by_reply))
        # The message was written when it settled the bet: "today" in it means that day.
        written = max((b["resolved_at"] or b["created_at"]) for b in group)
        verdicts = ask(build_prompt(group, reply, written), [b["id"] for b in group])
        for b in group:
            v = verdicts.get(b["id"])
            if not v:
                continue  # the model gave no usable answer: keep the old verdict
            label, reason = v
            new_status = OUTCOMES[label][0] if label in OUTCOMES else "void"
            if new_status == b["status"] and (label == b["label"] or label not in OUTCOMES):
                continue
            changes.append((b["id"], b["status"], new_status, label, reason))
            if dry_run:
                continue
            with db.connect() as conn:
                conn.execute("UPDATE bets SET heuristic_label=COALESCE(heuristic_label, ?) WHERE id=?",
                             (b["label"], b["id"]))
                if label in OUTCOMES:
                    apply(conn, b, label, reason, reply)
                else:
                    note(conn, b["id"], f"rejudged {label}: {reason}  <- \"{_clip(reply, 80)}\"")
                    conn.execute(
                        """UPDATE bets SET status='void', outcome=NULL, label='no verdict', judge_reason=?,
                                          resolver='judge', resolved_at=?, ambiguous_reply=NULL WHERE id=?""",
                        (reason, now(), b["id"]))
    return changes
