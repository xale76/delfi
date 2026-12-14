"""Independent judge: does this message of the user settle a bet, and how?

Real work is not sequential. A user may ask for A, then B, test A on a server
an hour later and say "A is fine" while B is still untested. So a message is
not assumed to be the verdict on the last piece of work. For every bet still
awaiting a verdict, the judge reads what the user originally asked, what the
agent said it delivered, the other pieces of work still awaiting a verdict, and
the user's message, and decides:

  accepted     -> won
  correction   -> lost
  new_request  -> void   (the user changed or extended the requirements of THIS work)
  unrelated    -> stays awaiting (the message is not a verdict on this work)
  ambiguous    -> stays awaiting, and the user is asked which work the message referred to

It never runs inside the user's path: it is launched as a background hook. It
is a separate model call with every hook disabled, so it is not the agent
judging its own bet and it cannot recurse into delfi.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request

from . import config, db
from .util import log_error, now


def _log(line: str) -> None:
    """Every judge call is logged, including the ones that produce no verdict."""
    try:
        with open(config.judge_log_path(), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line.replace("\n", " | ")[:1500] + "\n")
    except OSError:
        pass

LABELS = ("accepted", "correction", "new_request", "unrelated", "ambiguous")
OUTCOMES = {
    "accepted": ("won", 1),
    "correction": ("lost", 0),
    "new_request": ("void", None),
}

PROMPT = """\
You are an impartial judge for a calibration study of an AI coding agent. The user works on several pieces \
of work, often verifies them later (for example on a server), and may give a verdict on an earlier piece of \
work at any time. Decide whether the user's message is a verdict on ONE specific piece of work, below.

THE PIECE OF WORK BEING JUDGED (bet #{id})
Original request: <<<{request}>>>
What the agent said it delivered: <<<{delivered}>>>
The agent's own claim: <<<{claim}>>>

OTHER PIECES OF WORK STILL AWAITING A VERDICT (for disambiguation only):
{others}
{earlier}
THE USER'S MESSAGE:
<<<{reply}>>>

Labels, about the piece of work being judged only:
- accepted: the message says this work is fine, works, is approved, or was deployed/tested successfully.
- correction: the message says this work is wrong, broken, or fails to do what its original request asked \
(explicitly, or as any competent engineer would understand it).
- new_request: the message changes or extends the requirements of THIS work after the agent did what was \
asked (a change of mind is not a correction: if the request said DD/MM/YYYY and the agent did DD/MM/YYYY, \
asking for YYYY-MM-DD is new_request).
- unrelated: the message gives no verdict on this work. For example it asks for different work, talks about \
one of the other pieces of work, or asks a question. Moving on to other work is NOT a verdict.
- ambiguous: the message looks like a verdict, but you cannot tell whether it is about this work or one of \
the other pieces of work (e.g. just "ok" while several are open). Never guess: say ambiguous.

Answer with JSON only, no other text: {{"label": "<accepted|correction|new_request|unrelated>", \
"reason": "<one short sentence>"}}"""


def _clip(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text[:n] + ("..." if len(text) > n else "")


def build_prompt(bet, reply: str, others=()) -> str:
    lines = [f"- #{o['id']}: {_clip(o['request'] or o['claim'], 160)}" for o in others if o["id"] != bet["id"]]
    return PROMPT.format(
        request=_clip(bet["request"] or "(not recorded)", 1500),
        delivered=_clip(bet["delivered"] or "(not recorded)", 1500),
        claim=_clip(bet["claim"], 300),
        others="\n".join(lines) if lines else "(none)",
        earlier=(
            "\nEARLIER, the user wrote this ambiguous message and was asked which piece of work it referred to; "
            f"the message below may be the answer:\n<<<{_clip(bet['ambiguous_reply'], 500)}>>>\nIf the message "
            "below identifies THIS work, give the verdict that the earlier message expressed.\n"
            if bet["ambiguous_reply"] else ""),
        reply=_clip(reply, 1000),
        id=bet["id"],
    )


def parse(text: str) -> tuple[str, str] | None:
    """Extract {"label", "reason"} from a model answer, tolerating code fences and chatter."""
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
    except ValueError:
        return None
    label = str(obj.get("label", "")).strip().lower()
    if label == "unclear":
        label = "unrelated"
    if label not in LABELS:
        return None
    return label, str(obj.get("reason", ""))[:200]


# ---------------------------------------------------------------- backends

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
        "model": cfg.get("judge_model_api", "claude-haiku-5-5"),
        "max_tokens": 200,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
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
            [exe, "-p", "--model", cfg.get("judge_model_cli", "haiku"), "--settings", settings],
            input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, env=env,
        )
        if raw is not None:
            raw.update(exe=exe, returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
        _log(f"cli exe={exe} rc={proc.returncode} stdout={proc.stdout.strip()[:400]!r} "
             f"stderr={proc.stderr.strip()[:400]!r}")
        return proc.stdout
    finally:
        try:
            os.unlink(settings)
        except OSError:
            pass


def ask(prompt: str, raw: dict | None = None) -> tuple[str, str] | None:
    cfg = config.load()
    kind = backend()
    try:
        if kind == "api":
            text = _ask_api(prompt, cfg)
            if raw is not None:
                raw.update(exe="api", returncode=0, stdout=text, stderr="")
            _log(f"api stdout={text.strip()[:400]!r}")
        elif kind == "claude-cli":
            text = _ask_cli(prompt, cfg, raw)
        else:
            return None
        verdict = parse(text)
        if verdict is None:
            _log("NO VERDICT: the answer above could not be read as a verdict")
        return verdict
    except Exception as exc:  # noqa: BLE001 - a failed judge leaves the bet awaiting
        _log(f"ERROR {type(exc).__name__}: {exc}")
        log_error("judge")
    return None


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
    """Background hook: judge every bet that this message may settle."""
    if backend() == "heuristic":
        return 0
    excerpt = prompt[:300]
    deadline = time.time() + wait_seconds
    while True:
        with db.connect() as conn:
            bets = conn.execute(
                "SELECT * FROM bets WHERE project=? AND status='awaiting' AND pending_reply=1 AND reply_excerpt=?",
                (project, excerpt),
            ).fetchall()
            others = awaiting_in_project(conn, project)
        if bets or time.time() >= deadline:
            break
        time.sleep(0.5)  # the synchronous hook may not have marked them yet
    if not bets:
        return 0
    # Ask the model outside any open transaction, then write the results.
    verdicts = {}
    for bet in bets:
        v = ask(build_prompt(bet, prompt, others))
        if v:
            verdicts[bet["id"]] = v
    with db.connect() as conn:
        for bet in bets:
            if bet["id"] in verdicts:
                apply(conn, bet, *verdicts[bet["id"]], prompt)
            else:
                # No verdict (see judge.log): keep waiting, but say so.
                conn.execute("UPDATE bets SET pending_reply=0 WHERE id=?", (bet["id"],))
                note(conn, bet["id"], f"judge gave no verdict (see judge.log) <- \"{_clip(prompt, 80)}\"")
    return len(verdicts)


def rejudge(conn, bets, project: str) -> int:
    """Re-judge settled verdicts that came from a user's message (CLI `delfi rejudge`)."""
    others = awaiting_in_project(conn, project)
    done = 0
    for bet in bets:
        reply = bet["reply_excerpt"] or ""
        v = ask(build_prompt(bet, reply, others))
        if v and v[0] not in ("unrelated", "ambiguous"):
            apply(conn, bet, *v, reply)
            conn.execute("UPDATE bets SET heuristic_label=COALESCE(heuristic_label, ?) WHERE id=?",
                         (bet["label"], bet["id"]))
            done += 1
    return done
