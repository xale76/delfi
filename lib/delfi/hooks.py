"""Claude Code hook handlers.

Each handler reads the hook's JSON payload and returns the JSON to print (or
None). Handlers never raise: any internal error is logged to ~/.delfi/errors.log
and the user's work proceeds untouched. delfi must never break a session.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys

from . import classify, config, db, judge, scoring, signatures, survival
from .util import is_within, log_error, now, project_of

EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
# On Windows the agent can run commands through PowerShell as well as Bash.
SHELL_TOOLS = {"Bash", "PowerShell"}
SUMMARY_MARKER = re.compile(r"[─\-]{2}\s*delfi\s*[─\-]{2}", re.IGNORECASE)


def delfi_cmd() -> str:
    """Absolute, quoted path of the delfi launcher.

    The plugin's bin/ directory is not on the agent's PATH in every Claude Code
    environment (it is not in the Windows desktop app), so the agent is always
    given the full path. Forward slashes work in Git Bash on Windows too.
    """
    root = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return '"' + os.path.join(root, "bin", "delfi").replace("\\", "/") + '"'


def protocol() -> str:
    d = delfi_cmd()
    return f"""\
delfi is active in this project: you state calibrated probabilities before acting and reality settles them.
Run delfi with the Bash tool (not PowerShell), always by this exact path:
  {d}

1. Before the FIRST file edit for each user request:
     {d} bet task <p> "<what you will deliver>"
   p = probability that the user accepts the result without asking for any correction.
2. Before a build, test, migration, deploy or lint command:
     {d} bet command <p> "<what you expect>"
   then run that command as your next command.
3. Before saying the work is done, if you changed files:
     {d} bet behavior <p> "<observable claim about behaviour>"
   then, as your very next command, run a check that exits non-zero if the claim is false.
   Prefer checks that compare two independent paths (e.g. the page or API result vs a direct database query).
   If the behaviour can only be verified elsewhere (a server, a device), add --deferred instead of a check.

Rules: p is a probability between 0 and 1. Be calibrated, not optimistic: you are scored with a proper
scoring rule and stated certainty earns nothing. Never weaken a test or a check to win a bet. If delfi blocks
a tool call, register the bet it asks for and retry. When delfi gives you a summary block, append it verbatim
at the end of your reply."""


def _cfg() -> dict:
    return config.load()


def _disabled(cfg: dict, project: str) -> bool:
    return any(is_within(project, p) for p in cfg.get("disabled_projects", []))


def _sample_hit(tool_use_id: str, rate: float) -> bool:
    if not tool_use_id or rate <= 0:
        return False
    h = int(hashlib.sha1(tool_use_id.encode()).hexdigest()[:8], 16)
    return h / 0xFFFFFFFF < rate


def _context(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text[:9500]}}


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _expire(conn, cfg: dict, project: str) -> None:
    t = now()
    conn.execute(
        """UPDATE bets SET status='void', label='never-run', resolver='timeout', resolved_at=?
           WHERE project=? AND status='armed' AND created_at < ?""",
        (t, project, t - cfg["arm_minutes"] * 60),
    )
    conn.execute(
        """UPDATE bets SET status='expired', resolver='timeout', resolved_at=?
           WHERE project=? AND status IN ('open','bound','awaiting') AND created_at < ?""",
        (t, project, t - cfg["expiry_days"] * 86400),
    )


def _armed(conn, session_id: str, kind: str | None = None):
    q = "SELECT * FROM bets WHERE session_id=? AND status='armed'"
    args: list = [session_id]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    return conn.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()


def _bind(conn, bet, tool_use_id: str, info: dict, sampled: bool = False) -> None:
    category = bet["category"]
    if bet["kind"] == "command":
        category = ("sampled-" if sampled else "") + signatures.command_category(info)
    conn.execute(
        "UPDATE bets SET status='bound', tool_use_id=?, signature=?, category=?, sampled=? WHERE id=?",
        (tool_use_id, info["signature"], category, int(sampled or bet["sampled"]), bet["id"]),
    )


def _task_bet_in_turn(conn, session):
    return conn.execute(
        "SELECT * FROM bets WHERE session_id=? AND turn=? AND kind='task' ORDER BY id DESC LIMIT 1",
        (session["session_id"], session["turn"]),
    ).fetchone()


def summary_text(conn, session_id: str, turn: int, mark_shown: bool = False) -> str:
    """This turn's bets, plus verdicts from the user's replies that have not been shown yet (once each)."""
    rows = db.turn_bets(conn, session_id, turn)
    earlier = conn.execute(
        "SELECT * FROM bets WHERE session_id=? AND turn<? AND resolved_at IS NOT NULL AND resolved_at >= ? "
        "AND resolver IN ('user-reply','judge') AND COALESCE(shown, 0)=0 ORDER BY id",
        (session_id, turn, now() - 86400),
    ).fetchall()
    rows += earlier
    if not rows:
        return ""
    if mark_shown and earlier:
        conn.executemany("UPDATE bets SET shown=1 WHERE id=?", [(r["id"],) for r in earlier])
    seen, lines = set(), ["── delfi ──"]
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        claim = r["claim"] if len(r["claim"]) <= 70 else r["claim"][:67] + "..."
        if r["kind"] == "task" and r["status"] in db.OPEN_STATES:
            lines.append(f"#{r['id']} task      {claim}  (judgment pending, probability hidden)")
            continue
        mark = {"won": "✓ won", "lost": "✗ lost", "void": "void", "expired": "expired"}.get(r["status"])
        if mark is None:
            mark = "awaiting verification" if r["deferred"] else "pending"
        lines.append(f"#{r['id']} {r['kind']:<9} {claim}  ({r['p']:.0%}) {mark}")
    return "\n".join(lines)


# ----------------------------------------------------------------- handlers

def session_start(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    with db.connect() as conn:
        session = db.touch_session(conn, data["session_id"], project, data.get("model"))
        _expire(conn, cfg, project)
        survival.check_due(conn, project, cfg["survival_hours"])
        text = session_context(conn, cfg, project, session["session_id"])
    return _context("SessionStart", text)


def session_context(conn, cfg: dict, project: str, session_id: str | None) -> str:
    """Everything the agent is told at session start. Also shown by `delfi profile --full`."""
    d = delfi_cmd()
    parts = [protocol()]
    pending = conn.execute(
        """SELECT * FROM bets WHERE project=? AND status='awaiting' AND COALESCE(session_id, '') != ?
           ORDER BY id DESC LIMIT 5""",
        (project, session_id or ""),
    ).fetchall()
    if pending:
        items = "\n".join(f"  #{r['id']} {r['kind']}: {r['claim']}" for r in pending)
        parts.append(
            "Unresolved bets from earlier sessions are waiting for the user's verdict:\n" + items +
            "\nAt a natural moment, ask the user ONCE, briefly, how these went. Record exactly what they say "
            f"with `{d} settle <id> won|lost|void` (void if it was a change of requirements, not a mistake). "
            "Do not guess: if the user does not say, leave them open."
        )
    if cfg.get("phase") == "feedback":
        rows = conn.execute("SELECT * FROM bets WHERE project=?", (project,)).fetchall()
        prof = scoring.profile(rows, cfg["survival_threshold"])
        if prof:
            parts.append(prof)
    return "\n\n".join(parts)


def user_prompt_submit(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    prompt = data.get("prompt") or ""
    with db.connect() as conn:
        db.touch_session(conn, data["session_id"], project)
        if prompt.strip().startswith("/"):
            db.new_turn(conn, data["session_id"])
            return None  # a slash command is not a verdict on the previous work
        awaiting = conn.execute(
            "SELECT * FROM bets WHERE session_id=? AND status='awaiting' ORDER BY id",
            (data["session_id"],),
        ).fetchall()
        notes = []
        if awaiting:
            label = classify.classify_reply(prompt)
            status, outcome = classify.LABEL_TO_OUTCOME[label]
            for b in awaiting:
                db.resolve(conn, b["id"], outcome=outcome, status=status, resolver="user-reply",
                           label=label, excerpt=prompt[:300])
                conn.execute("UPDATE bets SET heuristic_label=? WHERE id=?", (label, b["id"]))
                notes.append(f"#{b['id']} {b['kind']} (you said {b['p']:.0%}): {status} [{label}]")
        db.new_turn(conn, data["session_id"])
        conn.execute("UPDATE sessions SET last_prompt=? WHERE session_id=?", (prompt[:2000], data["session_id"]))
    if notes:
        extra = ("An independent judge will review these verdicts in the background, with the original request."
                 if judge.backend() != "heuristic" else
                 "If a verdict is clearly wrong, the user can fix it with /delfi:void.")
        return _context("UserPromptSubmit",
                        "delfi settled the previous bets from the user's reply (provisional):\n" +
                        "\n".join(notes) + "\n" + extra)
    return None


def judge_reply(data: dict) -> dict | None:
    """Background hook: re-judge the verdicts of this reply with the full context."""
    prompt = data.get("prompt") or ""
    if not prompt.strip() or prompt.strip().startswith("/"):
        return None
    if _disabled(_cfg(), project_of(data.get("cwd"))):
        return None
    judge.run_for_prompt(data["session_id"], prompt)
    return None


def pre_tool_use(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    tool = data.get("tool_name", "")
    tin = data.get("tool_input") or {}
    d = delfi_cmd()
    with db.connect() as conn:
        session = db.touch_session(conn, data["session_id"], project)
        if tool in SHELL_TOOLS:
            command = tin.get("command", "")
            info = signatures.classify_command(command)
            if any(signatures.segment_signature(s).startswith("delfi")
                   for s in signatures.segments(command)):
                return None  # delfi's own commands are never bet on
            tool_use_id = data.get("tool_use_id", "")
            _expire(conn, cfg, project)
            behavior = _armed(conn, session["session_id"], "behavior")
            if behavior:
                _bind(conn, behavior, tool_use_id, info)
                return None
            if info["critical"]:
                armed = _armed(conn, session["session_id"], "command")
                if armed:
                    _bind(conn, armed, tool_use_id, info)
                    return None
                return _deny(
                    f"delfi: `{info['signature']}` is a {info['action']} command. Before running it, register "
                    f"your prediction with the Bash tool:\n  {d} bet command <p> \"<what you expect>\"\n"
                    "then run the same command again."
                )
            if not info["read_only"] and _sample_hit(tool_use_id, cfg["sample_rate"]):
                armed = _armed(conn, session["session_id"], "command")
                if armed:
                    _bind(conn, armed, tool_use_id, info, sampled=True)
                    return None
                return _deny(
                    "delfi randomly sampled this command for a bet. Register what you expect with the Bash tool:\n"
                    f"  {d} bet command <p> \"<what you expect this command to do>\"\n"
                    "then run the same command again."
                )
            return None
        if tool in EDIT_TOOLS:
            path = tin.get("file_path") or tin.get("notebook_path") or ""
            if path and (is_within(path, str(config.home())) or is_within(path, os.path.expanduser("~/.claude"))):
                return None
            if _task_bet_in_turn(conn, session) is None:
                return _deny(
                    "delfi: before the first file change for this request, register your task bet "
                    f"with the Bash tool:\n  {d} bet task <p> \"<what you will deliver>\"\n"
                    "p = probability that the user accepts the result without asking for corrections. Then retry."
                )
    return None


def post_tool_use(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    tool = data.get("tool_name", "")
    with db.connect() as conn:
        session = db.touch_session(conn, data["session_id"], project)
        if tool in SHELL_TOOLS:
            bet = conn.execute("SELECT * FROM bets WHERE tool_use_id=? AND status='bound'",
                               (data.get("tool_use_id", ""),)).fetchone()
            if bet:
                db.resolve(conn, bet["id"], outcome=1, status="won", resolver="exit-code", label="exit 0")
        elif tool in EDIT_TOOLS:
            conn.execute("UPDATE sessions SET edits_in_turn=edits_in_turn+1 WHERE session_id=?",
                         (session["session_id"],))
            task = _task_bet_in_turn(conn, session)
            if task is not None:
                survival.record(conn, task["id"], tool, data.get("tool_input") or {})
                files = [r["file"] for r in conn.execute(
                    "SELECT DISTINCT file FROM fingerprints WHERE bet_id=?", (task["id"],))]
                if files:
                    conn.execute("UPDATE bets SET category=? WHERE id=?",
                                 ("task:" + signatures.dominant_stack(files), task["id"]))
    return None


def post_tool_use_failure(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    if data.get("tool_name") not in SHELL_TOOLS:
        return None
    with db.connect() as conn:
        db.touch_session(conn, data["session_id"], project)
        bet = conn.execute("SELECT * FROM bets WHERE tool_use_id=? AND status='bound'",
                           (data.get("tool_use_id", ""),)).fetchone()
        if bet:
            if data.get("is_interrupt"):
                db.resolve(conn, bet["id"], outcome=None, status="void", resolver="exit-code", label="interrupted")
            else:
                err = (data.get("error") or "").splitlines()[0][:80] if data.get("error") else "failed"
                db.resolve(conn, bet["id"], outcome=0, status="lost", resolver="exit-code", label=err)
    return None


def stop(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    d = delfi_cmd()
    with db.connect() as conn:
        session = db.touch_session(conn, data["session_id"], project)
        sid, turn = session["session_id"], session["turn"]
        can_block = session["stop_blocks"] < cfg["max_stop_blocks"]
        msg = data.get("last_assistant_message") or ""
        if msg:
            # What the agent says it delivered: context for the judge (local only, never exported).
            # The delfi summary block itself is noise for the judge, so it is cut off.
            marker = SUMMARY_MARKER.search(msg)
            delivered = (msg[:marker.start()] if marker else msg).rstrip(" `\n")
            if delivered:
                conn.execute("UPDATE bets SET delivered=? WHERE session_id=? AND turn=?",
                             (delivered[:2000], sid, turn))
        bets = db.turn_bets(conn, sid, turn)

        # A behaviour bet whose check never ran cannot be scored.
        for b in bets:
            if b["kind"] == "behavior" and b["status"] == "armed":
                db.resolve(conn, b["id"], outcome=None, status="void", resolver="timeout", label="no-check")

        has_behavior = any(b["kind"] == "behavior" and b["label"] != "no-check" for b in bets)
        if session["edits_in_turn"] > 0 and not has_behavior and can_block:
            conn.execute("UPDATE sessions SET stop_blocks=stop_blocks+1 WHERE session_id=?", (sid,))
            return {"decision": "block", "reason": (
                "delfi: you changed files in this turn but made no behaviour bet. Before finishing, with the "
                f"Bash tool:\n  {d} bet behavior <p> \"<observable claim about what now works>\"\n"
                "then run a check that exits non-zero if the claim is false. If it can only be verified "
                "elsewhere (server, device), add --deferred instead of a check. Then finish your reply.")}

        # Task bets and deferred behaviour bets wait for the user's verdict.
        stack = None
        task = _task_bet_in_turn(conn, session)
        if task is not None:
            stack = task["category"].split(":", 1)[-1]
        for b in db.turn_bets(conn, sid, turn):
            if b["kind"] == "task" and b["status"] == "open":
                conn.execute("UPDATE bets SET status='awaiting' WHERE id=?", (b["id"],))
            if b["kind"] == "behavior":
                if stack and b["category"].endswith(":unknown"):
                    conn.execute("UPDATE bets SET category=? WHERE id=?", (f"behavior:{stack}", b["id"]))
                if b["deferred"] and b["status"] == "open":
                    conn.execute("UPDATE bets SET status='awaiting' WHERE id=?", (b["id"],))

        if cfg.get("summary", "message") == "message" and can_block:
            text = summary_text(conn, sid, turn)
            if text and not SUMMARY_MARKER.search(msg):
                summary_text(conn, sid, turn, mark_shown=True)
                conn.execute("UPDATE sessions SET stop_blocks=stop_blocks+1 WHERE session_id=?", (sid,))
                return {"decision": "block", "reason": (
                    "delfi: append this block verbatim at the end of your reply, as a code block, "
                    "with no other changes:\n\n" + text)}
    return None


HANDLERS = {
    "session-start": session_start,
    "user-prompt-submit": user_prompt_submit,
    "pre-tool-use": pre_tool_use,
    "post-tool-use": post_tool_use,
    "post-tool-use-failure": post_tool_use_failure,
    "stop": stop,
    "judge": judge_reply,
}


def run(event: str) -> int:
    """Entry point used by hooks/hooks.json. Always exits 0."""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
        if not data.get("session_id") or os.environ.get("DELFI_DISABLED"):
            return 0
        handler = HANDLERS.get(event)
        if handler is None:
            return 0
        out = handler(data)
        if out:
            sys.stdout.write(json.dumps(out, ensure_ascii=False))
            sys.stdout.flush()
    except Exception:  # noqa: BLE001 - delfi must never break the session
        log_error(f"hook {event}")
    return 0
