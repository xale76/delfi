"""Independent judge for the user's reply, with the context the keyword heuristic lacks.

The heuristic cannot tell "you did it wrong" from "I changed my mind": both can
say "it must be YYYY-MM-DD". The judge sees three things: what the user
originally asked, what the agent said it delivered, and the user's reply.

It never runs inside the user's path: it is launched as a background hook and
updates the verdict afterwards. It is a separate model call with every hook
disabled, so it is not the agent judging its own bet and cannot recurse into
delfi. If no model is available, the heuristic verdict stands.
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
from .classify import LABEL_TO_OUTCOME
from .util import log_error, now

LABELS = ("accepted", "correction", "new_request", "unclear")

PROMPT = """\
You are an impartial judge for a calibration study of an AI coding agent. Decide what the user's reply says \
about the work the agent delivered. Judge only from the three texts below.

ORIGINAL REQUEST (what the user asked for):
<<<{request}>>>

WHAT THE AGENT SAID IT DELIVERED:
<<<{delivered}>>>

THE USER'S NEXT MESSAGE:
<<<{reply}>>>

Labels:
- accepted: the user approves the work, or moves on without pointing out any problem with it.
- correction: the user points out that the delivered work is wrong, broken, or fails to do something the \
ORIGINAL REQUEST asked for (explicitly, or as any competent engineer would understand it).
- new_request: the user asks for something beyond the original request, or changes a requirement they had \
themselves specified (a change of mind is NOT a correction: if the request said DD/MM/YYYY and the agent did \
DD/MM/YYYY, asking for YYYY-MM-DD is new_request).
- unclear: the message does not say anything about the delivered work (e.g. an unrelated question).

Answer with JSON only, no other text: {{"label": "<one of accepted|correction|new_request|unclear>", \
"reason": "<one short sentence>"}}"""


def build_prompt(request: str | None, delivered: str | None, reply: str) -> str:
    return PROMPT.format(
        request=(request or "(not recorded)")[:2000],
        delivered=(delivered or "(not recorded)")[:2000],
        reply=(reply or "")[:1000],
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


def _ask_cli(prompt: str, cfg: dict) -> str:
    exe = _claude_cli()
    # Every hook off in the judge's own session: no delfi inside the judge, no recursion.
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump({"disableAllHooks": True}, fh)
        settings = fh.name
    try:
        env = dict(os.environ, DELFI_DISABLED="1")
        proc = subprocess.run(
            [exe, "-p", "--model", cfg.get("judge_model_cli", "haiku"), "--settings", settings],
            input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=120, env=env,
        )
        return proc.stdout
    finally:
        try:
            os.unlink(settings)
        except OSError:
            pass


def ask(prompt: str) -> tuple[str, str] | None:
    cfg = config.load()
    kind = backend()
    try:
        if kind == "api":
            return parse(_ask_api(prompt, cfg))
        if kind == "claude-cli":
            return parse(_ask_cli(prompt, cfg))
    except Exception:  # noqa: BLE001 - a failed judge leaves the heuristic verdict in place
        log_error("judge")
    return None


# ------------------------------------------------------------------ verdicts

def apply(conn, bet, label: str, reason: str) -> None:
    status, outcome = LABEL_TO_OUTCOME[label]
    # If the judge changes the verdict, show the new one in the next summary.
    conn.execute(
        """UPDATE bets SET status=?, outcome=?, label=?, judge_reason=?, resolver='judge',
                          heuristic_label=COALESCE(heuristic_label, label),
                          shown=CASE WHEN status != ? THEN 0 ELSE shown END
           WHERE id=?""",
        (status, outcome, label, reason, status, bet["id"]),
    )


def judge_bets(conn, bets) -> int:
    done = 0
    for bet in bets:
        verdict = ask(build_prompt(bet["request"], bet["delivered"], bet["reply_excerpt"] or ""))
        if verdict:
            apply(conn, bet, *verdict)
            done += 1
    return done


def run_for_prompt(session_id: str, prompt: str, wait_seconds: float = 15.0) -> int:
    """Background hook: wait for the synchronous hook to settle the bets with this reply, then judge them."""
    if backend() == "heuristic":
        return 0
    excerpt = prompt[:300]
    deadline = time.time() + wait_seconds
    while True:
        with db.connect() as conn:
            bets = conn.execute(
                """SELECT * FROM bets WHERE session_id=? AND resolver='user-reply' AND reply_excerpt=?
                   AND resolved_at >= ?""",
                (session_id, excerpt, now() - 300),
            ).fetchall()
        if bets or time.time() >= deadline:
            break
        time.sleep(0.5)
    if not bets:
        return 0
    # Ask the model outside any open transaction, then write the results.
    verdicts = {}
    for bet in bets:
        v = ask(build_prompt(bet["request"], bet["delivered"], bet["reply_excerpt"] or ""))
        if v:
            verdicts[bet["id"]] = v
    with db.connect() as conn:
        for bet in bets:
            if bet["id"] in verdicts:
                apply(conn, bet, *verdicts[bet["id"]])
    return len(verdicts)
