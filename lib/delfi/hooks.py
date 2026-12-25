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
import time

from . import classify, config, db, judge, scoring, signatures, survival, transcript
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
   p = probability that the command SUCCEEDS (exit code 0). If you expect it to FAIL (e.g. a test written
   before the fix), add --expect-fail: then p = probability that it fails as expected.
   then run that command as your next command, on its own (no `;`, `|` or `||` after it), so that its own
   exit code settles the bet.
3. Before saying the work is done, if you changed files:
     {d} bet behavior <p> "<observable claim about behaviour>"
   then, as your very next command, run a check that exits non-zero if the claim is false.
   Prefer checks that compare two independent paths (e.g. the page or API result vs a direct database query).
   If the behaviour can only be verified elsewhere (a server, a device), add --deferred instead of a check.
4. Before each delegation to a subagent (Agent tool):
     {d} bet delegation <p> "<what the worker must deliver>"
   p = probability that you can use the worker's result as it is, without redoing it or delegating it again.
   One bet per delegation, placed in the same order as the Agent calls. To pair them explicitly, put
   "#<bet id>" in the Agent call's description. The model you choose for the worker is part of the bet.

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
           WHERE project=? AND status IN ('open','bound','delivered','awaiting') AND created_at < ?""",
        (t, project, t - cfg["expiry_days"] * 86400),
    )


def _effort(data: dict) -> str | None:
    """Effort level of the current request: the hook's `effort.level`, or $CLAUDE_EFFORT."""
    e = data.get("effort")
    if isinstance(e, dict):
        e = e.get("level")
    e = e or os.environ.get("CLAUDE_EFFORT")
    return str(e) if e else None


def _session(conn, data: dict, project: str, model: str | None = None):
    db.touch_session(conn, data["session_id"], project, model)
    if data.get("transcript_path"):
        conn.execute("UPDATE sessions SET transcript_path=? WHERE session_id=?",
                     (data["transcript_path"], data["session_id"]))
    effort = _effort(data)
    if effort and not data.get("agent_id"):  # a subagent may run at another effort: keep the main one
        conn.execute("UPDATE sessions SET effort=? WHERE session_id=?", (effort, data["session_id"]))
    if data.get("permission_mode") == "plan" and not data.get("agent_id"):
        _mark_plan(conn, data["session_id"])
    return conn.execute("SELECT * FROM sessions WHERE session_id=?", (data["session_id"],)).fetchone()


def _mark_plan(conn, session_id: str) -> None:
    """The main agent is planning (plan mode, e.g. with opusplan): remember which model plans."""
    row = conn.execute("SELECT model FROM sessions WHERE session_id=?", (session_id,)).fetchone()
    conn.execute("UPDATE sessions SET plan_model=? WHERE session_id=?",
                 ((row["model"] if row and row["model"] else "unknown model"), session_id))


def advisor_model(cwd: str | None) -> str | None:
    """The advisor configured for Claude Code here (`advisorModel` in the settings), or None."""
    if os.environ.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL") == "1":
        return None
    base = os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd()
    for path in (os.path.join(base, ".claude", "settings.local.json"),
                 os.path.join(base, ".claude", "settings.json"),
                 os.path.join(os.path.expanduser("~"), ".claude", "settings.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                value = json.load(fh).get("advisorModel")
        except (OSError, ValueError, AttributeError):
            continue
        if value and str(value).lower() not in ("off", "none", "false"):
            return str(value)
    return None


def _attribute_advisor(conn, session) -> None:
    """Give new advisor consultations (found in the transcript) to the work they were made for.

    The work in progress if there is one, otherwise the work just handed to the user.
    """
    total = transcript.advisor_calls(session["transcript_path"])
    delta = total - (session["advisor_seen"] or 0)
    if delta <= 0:
        return
    targets = conn.execute("SELECT id FROM bets WHERE session_id=? AND kind='task' AND status='open'",
                           (session["session_id"],)).fetchall()
    if not targets:
        targets = conn.execute("SELECT id FROM bets WHERE session_id=? AND kind='task' ORDER BY id DESC LIMIT 1",
                               (session["session_id"],)).fetchall()
    conn.executemany("UPDATE bets SET advisor_calls=COALESCE(advisor_calls, 0)+? WHERE id=?",
                     [(delta, r["id"]) for r in targets])
    conn.execute("UPDATE sessions SET advisor_seen=? WHERE session_id=?", (total, session["session_id"]))


def escalation_active(cfg: dict) -> bool:
    """Calibrated escalation is feedback: off during the baseline unless explicitly forced."""
    mode = cfg.get("advisor_escalation", "feedback")
    return mode == "always" or (mode == "feedback" and cfg.get("phase") == "feedback")


def _record_tool(conn, session, data: dict) -> None:
    """Skills and MCP servers used: a task done with a skill is not the same task done without it."""
    tool = data.get("tool_name", "")
    tin = data.get("tool_input") or {}
    if tool == "Skill":
        name = tin.get("skill") or tin.get("name") or tin.get("command") or "?"
        kind = "skill"
    elif tool.startswith("mcp__"):
        name = tool.split("__")[1] if tool.count("__") >= 2 else tool
        kind = "mcp"
    else:
        return
    conn.execute("INSERT INTO tool_uses(session_id, turn, kind, name, created_at) VALUES (?,?,?,?,?)",
                 (session["session_id"], session["turn"], kind, str(name)[:80], now()))


def _record_delegation(conn, session, data: dict) -> None:
    tin = data.get("tool_input") or {}
    conn.execute(
        """INSERT OR REPLACE INTO delegations(tool_use_id, session_id, project, turn, created_at, subagent_type,
                                              description, requested_model, prompt)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (data.get("tool_use_id", ""), session["session_id"], session["project"], session["turn"], now(),
         tin.get("subagent_type") or "general-purpose", str(tin.get("description") or "")[:200],
         tin.get("model"), str(tin.get("prompt") or "")[:4000]),
    )


def _finish_delegation(conn, data: dict) -> None:
    """The Agent tool's result says which model really ran, and at what cost in tokens and time."""
    resp = data.get("tool_response") or {}
    if not isinstance(resp, dict):
        return
    models = resp.get("modelsUsed")
    resolved = resp.get("resolvedModel")
    agent_id = resp.get("agentId")
    conn.execute(
        """UPDATE delegations SET resolved_model=?, models_used=?, agent_id=?, total_tokens=?, duration_ms=?,
                                  status=?, finished_at=? WHERE tool_use_id=?""",
        (resolved, json.dumps(models) if models is not None else None, agent_id, resp.get("totalTokens"),
         resp.get("totalDurationMs"), resp.get("status"), now(), data.get("tool_use_id", "")),
    )
    if agent_id and resolved:
        # Bets the subagent made carry the main session's model until now: give them the model that ran.
        conn.execute("UPDATE bets SET model=? WHERE agent_id=?", (resolved, agent_id))
    row = conn.execute("SELECT * FROM delegations WHERE tool_use_id=?", (data.get("tool_use_id", ""),)).fetchone()
    bet = db.get_bet(conn, row["bet_id"]) if row is not None and row["bet_id"] else None
    if bet is None or bet["status"] != "bound":
        return
    if resolved:
        conn.execute("UPDATE bets SET model=? WHERE id=?", (resolved, bet["id"]))
    status = str(resp.get("status") or "").lower()
    if status in FAILED_RUNS:
        db.resolve(conn, bet["id"], outcome=0, status="lost", resolver="delegation", label=f"worker {status}")
        return
    task_id = bet["task_id"]
    if task_id is None:
        # The worker may have opened the task itself (its edits need a task bet).
        session = conn.execute("SELECT * FROM sessions WHERE session_id=?", (bet["session_id"],)).fetchone()
        task = _active_task(conn, session) if session is not None else None
        task_id = task["id"] if task is not None else None
    conn.execute("UPDATE bets SET status='delivered', task_id=? WHERE id=?", (task_id, bet["id"]))


FAILED_RUNS = {"error", "failed", "failure", "killed", "cancelled", "canceled", "interrupted", "timeout"}
REDO_SIMILARITY = 0.6


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", (text or "").lower()) if len(w) > 2}


def _similar(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def _bind_delegation(conn, session, data: dict):
    """Pair this Agent call with an armed delegation bet: the one named as #id, otherwise the oldest."""
    tin = data.get("tool_input") or {}
    armed = conn.execute("SELECT * FROM bets WHERE session_id=? AND kind='delegation' AND status='armed' "
                         "ORDER BY id", (session["session_id"],)).fetchall()
    if not armed:
        return None
    tagged = {int(n) for n in re.findall(r"#(\d+)", f"{tin.get('description') or ''} {tin.get('prompt') or ''}")}
    order = [b for b in armed if b["id"] in tagged] or armed
    task = _active_task(conn, session)
    subagent = tin.get("subagent_type") or "general-purpose"
    for bet in order:
        # Parallel Agent calls run their hooks at the same time: claim the bet atomically.
        cur = conn.execute(
            "UPDATE bets SET status='bound', tool_use_id=?, category=?, model=?, task_id=? "
            "WHERE id=? AND status='armed'",
            (data.get("tool_use_id", ""), f"delegation:{subagent}", tin.get("model") or "inherit",
             task["id"] if task is not None else None, bet["id"]))
        if cur.rowcount:
            conn.execute("UPDATE delegations SET bet_id=? WHERE tool_use_id=?", (bet["id"], data.get("tool_use_id", "")))
            return bet
    return None


def _detect_redo(conn, session, data: dict) -> None:
    """Delegating again what a worker already delivered means its result was not usable."""
    tin = data.get("tool_input") or {}
    text = f"{tin.get('description') or ''} {tin.get('prompt') or ''}"
    earlier = conn.execute(
        """SELECT b.id, d.description, d.prompt, d.resolved_model, d.requested_model, d.subagent_type
           FROM bets b JOIN delegations d ON d.bet_id=b.id
           WHERE b.session_id=? AND b.kind='delegation' AND b.status='delivered'""",
        (session["session_id"],)).fetchall()
    for e in earlier:
        if _similar(text, f"{e['description'] or ''} {e['prompt'] or ''}") < REDO_SIMILARITY:
            continue
        new_model = tin.get("model") or "inherit"
        old_model = e["resolved_model"] or e["requested_model"] or "inherit"
        label = "redone" if new_model in (old_model, "inherit") else f"re-routed to {new_model}"
        db.resolve(conn, e["id"], outcome=0, status="lost", resolver="redo", label=label)


def _settle_delegations(conn, project: str) -> None:
    """Delivered delegations follow the verdict on the work they belong to.

    With no task (research, reviews), a delegation that is not redone by the end of the following
    turn counts as used.
    """
    rows = conn.execute(
        """SELECT b.*, t.status AS task_status, s.turn AS session_turn FROM bets b
           LEFT JOIN bets t ON t.id=b.task_id LEFT JOIN sessions s ON s.session_id=b.session_id
           WHERE b.project=? AND b.kind='delegation' AND b.status='delivered'""", (project,)).fetchall()
    for r in rows:
        if r["task_id"] is not None:
            ts = r["task_status"]
            if ts == "won":
                db.resolve(conn, r["id"], outcome=1, status="won", resolver="task", label="task accepted")
            elif ts == "lost":
                db.resolve(conn, r["id"], outcome=0, status="lost", resolver="task", label="task corrected")
            elif ts in ("void", "expired"):
                db.resolve(conn, r["id"], outcome=None, status=ts, resolver="task", label=f"task {ts}")
        elif (r["session_turn"] or 0) > (r["turn"] or 0):
            db.resolve(conn, r["id"], outcome=1, status="won", resolver="delegation", label="used, not redone")


def routing_advice(conn, project: str, cfg: dict) -> str:
    """Feedback phase: what each model delivered per kind of delegation in this project, and at what cost."""
    rows = conn.execute(
        """SELECT b.category, b.model, b.p, b.outcome, d.total_tokens FROM bets b
           LEFT JOIN delegations d ON d.bet_id=b.id
           WHERE b.project=? AND b.kind='delegation' AND b.status IN ('won','lost')""", (project,)).fetchall()
    return scoring.routing([dict(r) for r in rows], int(cfg.get("routing_min_n", 5)))


def _settle_bound(conn, project: str) -> None:
    """Settle bets whose command ran but whose result event never reached delfi, from the transcript."""
    bound = conn.execute(
        """SELECT b.id, b.tool_use_id, s.transcript_path FROM bets b JOIN sessions s ON s.session_id=b.session_id
           WHERE b.project=? AND b.status='bound' AND b.tool_use_id IS NOT NULL AND b.kind!='delegation'""",
        (project,),
    ).fetchall()
    by_path: dict[str, list] = {}
    for r in bound:
        by_path.setdefault(r["transcript_path"], []).append(r)
    for path, rows in by_path.items():
        results = transcript.tool_results(path, [r["tool_use_id"] for r in rows])
        for r in rows:
            if r["tool_use_id"] in results:
                bet = db.get_bet(conn, r["id"])
                _settle_command(conn, bet, failed=results[r["tool_use_id"]], detail="failed (transcript)")


def _armed(conn, session_id: str, kind: str | None = None):
    q = "SELECT * FROM bets WHERE session_id=? AND status='armed'"
    args: list = [session_id]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    return conn.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()


def _settle_command(conn, bet, failed: bool, detail: str = "", interrupted: bool = False) -> None:
    """Settle a bet bound to a command from its exit status.

    A normal bet wins when the command succeeds. An --expect-fail bet wins when it fails.
    """
    if interrupted:
        db.resolve(conn, bet["id"], outcome=None, status="void", resolver="exit-code", label="interrupted")
        return
    won = failed if bet["expect_fail"] else not failed
    label = (detail or "failed") if failed else "exit 0"
    if bet["expect_fail"]:
        label += " (failure was expected)" if failed else " (a failure was expected)"
    db.resolve(conn, bet["id"], outcome=int(won), status="won" if won else "lost", resolver="exit-code",
               label=label)


def _bind(conn, bet, tool_use_id: str, info: dict, sampled: bool = False) -> None:
    category = bet["category"]
    if bet["kind"] == "command":
        category = ("sampled-" if sampled else "") + ("xfail-" if bet["expect_fail"] else "") + \
            signatures.command_category(info)
    conn.execute(
        "UPDATE bets SET status='bound', tool_use_id=?, signature=?, category=?, sampled=? WHERE id=?",
        (tool_use_id, info["signature"], category, int(sampled or bet["sampled"]), bet["id"]),
    )


def _active_task(conn, session):
    """The task bet of the work in progress: registered in this session and not yet handed to the user.

    A message sent while the agent is still working starts a new turn but not new work, so the
    work keeps its bet instead of needing a duplicate one.
    """
    return conn.execute(
        "SELECT * FROM bets WHERE session_id=? AND kind='task' AND status='open' ORDER BY id DESC LIMIT 1",
        (session["session_id"],),
    ).fetchone()


def summary_text(conn, session_id: str, turn: int, mark_shown: bool = False, extra_ids=()) -> str:
    """This turn's bets, plus verdicts from the user's replies that have not been shown yet (once each)."""
    rows = db.turn_bets(conn, session_id, turn)
    have = {r["id"] for r in rows}
    rows += [r for r in (db.get_bet(conn, i) for i in extra_ids if i not in have) if r is not None]
    # Verdicts can arrive for work done in earlier turns or sessions of the same project.
    earlier = conn.execute(
        "SELECT * FROM bets WHERE project=(SELECT project FROM sessions WHERE session_id=?) "
        "AND NOT (COALESCE(session_id, '')=? AND turn=?) AND resolved_at IS NOT NULL AND resolved_at >= ? "
        "AND resolver IN ('user-reply','judge') AND COALESCE(shown, 0)=0 ORDER BY id",
        (session_id, session_id, turn, now() - 86400),
    ).fetchall()
    rows += earlier
    # Messages the judge could not attribute: ask the user once which work they meant.
    unclear = conn.execute(
        "SELECT * FROM bets WHERE project=(SELECT project FROM sessions WHERE session_id=?) AND status='awaiting' "
        "AND ambiguous_reply IS NOT NULL AND COALESCE(clarify_asked, 0)=0 ORDER BY id",
        (session_id,),
    ).fetchall()
    if not rows and not unclear:
        return ""
    if mark_shown and earlier:
        conn.executemany("UPDATE bets SET shown=1 WHERE id=?", [(r["id"],) for r in earlier])
    if mark_shown and unclear:
        conn.executemany("UPDATE bets SET clarify_asked=1 WHERE id=?", [(r["id"],) for r in unclear])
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
        xfail = ", expects failure" if r["expect_fail"] else ""
        lines.append(f"#{r['id']} {r['kind']:<9} {claim}  ({r['p']:.0%}{xfail}) {mark}")
    groups: dict[str, list] = {}
    for r in unclear:
        groups.setdefault(r["ambiguous_reply"], []).append(r)
    for message, bets in groups.items():
        short = " ".join(message.split())
        short = short if len(short) <= 60 else short[:57] + "..."
        works = " or ".join(f"#{b['id']} ({b['claim'][:40]})" for b in bets)
        lines.append(f"? Your message \"{short}\" may be a verdict on {works}. Which work did you mean?")
    return "\n".join(lines)


# ----------------------------------------------------------------- handlers

def session_start(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    with db.connect() as conn:
        session = _session(conn, data, project, data.get("model"))
        conn.execute("UPDATE sessions SET advisor_model=? WHERE session_id=?",
                     (advisor_model(data.get("cwd")), session["session_id"]))
        _settle_bound(conn, project)
        _settle_delegations(conn, project)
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
        if judge.backend() != "heuristic":
            how = ("Their answer is judged automatically by an independent judge: do not settle these bets "
                   "yourself.")
        else:
            how = (f"Record exactly what they say with `{d} settle <id> won|lost|void` (void if it was a change "
                   "of requirements, not a mistake). Do not guess: if the user does not say, leave them open.")
        parts.append(
            "Bets from earlier work in this project are still waiting for the user's verdict:\n" + items +
            "\nAt a natural moment, ask the user ONCE, briefly, how these went. " + how
        )
    if cfg.get("phase") == "feedback":
        rows = conn.execute("SELECT * FROM bets WHERE project=?", (project,)).fetchall()
        prof = scoring.profile(rows, cfg["survival_threshold"])
        if prof:
            parts.append(prof)
    if cfg.get("phase") == "feedback":
        routes = routing_advice(conn, project, cfg)
        if routes:
            parts.append(routes)
    adv = conn.execute("SELECT advisor_model FROM sessions WHERE session_id=?", (session_id or "",)).fetchone()
    if escalation_active(cfg) and adv is not None and adv["advisor_model"]:
        parts.append(
            f"An advisor ({adv['advisor_model']}) is available. Consult it when your stated p for a task is below "
            f"{float(cfg.get('advisor_threshold', 0.7)):.0%}, and before declaring done any work whose behaviour "
            "bet is below that threshold: that is where your own confidence says help is worth its cost.")
    return "\n\n".join(parts)


# Messages Claude Code injects into the conversation as if the user had written them.
AUTOMATIC_MESSAGES = ("<agent-message", "<task-notification")


def is_automatic(prompt: str) -> bool:
    """A subagent hand-back or a background task notification: not the user speaking."""
    return prompt.lstrip().startswith(AUTOMATIC_MESSAGES)


def user_prompt_submit(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    prompt = data.get("prompt") or ""
    if is_automatic(prompt):
        return None  # not a verdict, not a new request: the turn and the last request stay as they are
    note = ""
    with db.connect() as conn:
        session = _session(conn, data, project)
        _settle_bound(conn, project)
        _settle_delegations(conn, project)
        _attribute_advisor(conn, session)
        if prompt.strip().startswith("/"):
            db.new_turn(conn, data["session_id"])
            return None  # a slash command is not a verdict on any work
        # Any bet in this project may be settled by this message, not only the latest one:
        # users verify work later (e.g. on a server) and interleave several pieces of work.
        awaiting = judge.awaiting_in_project(conn, project)
        if awaiting:
            label = classify.classify_reply(prompt)
            kind = judge.backend()
            judge._log(f"hook: {len(awaiting)} bets awaiting, judge backend={kind}, "
                       f"claude={judge._claude_cli()!r}")
            if kind != "heuristic":
                for b in awaiting:
                    conn.execute("UPDATE bets SET pending_reply=1, reply_excerpt=?, heuristic_label=? WHERE id=?",
                                 (prompt[:300], label, b["id"]))
                ids = ", ".join(f"#{b['id']}" for b in awaiting)
                note = (f"delfi: bets {ids} are awaiting the user's verdict. An independent judge is checking in the "
                        "background whether this message is a verdict on any of them. Do not settle them yourself.")
            elif label in ("accepted", "correction"):
                # Keywords cannot tell which work a message is about: they only judge the work delivered in
                # the latest turn of this session, and only when the message clearly accepts or corrects it.
                mine = [b for b in awaiting if b["session_id"] == data["session_id"]]
                if mine:
                    latest = max(b["turn"] or 0 for b in mine)
                    status, outcome = classify.LABEL_TO_OUTCOME[label]
                    done = []
                    for b in mine:
                        if (b["turn"] or 0) == latest:
                            db.resolve(conn, b["id"], outcome=outcome, status=status, resolver="user-reply",
                                       label=label, excerpt=prompt[:300])
                            conn.execute("UPDATE bets SET heuristic_label=? WHERE id=?", (label, b["id"]))
                            done.append(f"#{b['id']} {b['kind']} (you said {b['p']:.0%}): {status} [{label}]")
                    if done:
                        note = ("delfi settled bets from the user's reply (keywords only):\n" + "\n".join(done) +
                                "\nIf a verdict is clearly wrong, the user can fix it with /delfi:void.")
        db.new_turn(conn, data["session_id"])
        conn.execute("UPDATE sessions SET last_prompt=? WHERE session_id=?", (prompt[:2000], data["session_id"]))
    return _context("UserPromptSubmit", note) if note else None


def judge_reply(data: dict) -> dict | None:
    """Background hook: decide which awaiting bets this message settles, with the full context."""
    prompt = data.get("prompt") or ""
    if not prompt.strip() or prompt.strip().startswith("/") or is_automatic(prompt):
        return None
    project = project_of(data.get("cwd"))
    if _disabled(_cfg(), project):
        return None
    judge.run_for_prompt(project, prompt)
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
        session = _session(conn, data, project)
        if tool in SHELL_TOOLS:
            command = tin.get("command", "")
            info = signatures.classify_command(command)
            if any(signatures.segment_signature(s).startswith("delfi")
                   for s in signatures.segments(command)):
                # Never bet on delfi itself. Remember who is calling, so a subagent's bet is attributed to it.
                conn.execute("UPDATE sessions SET agent_id=?, agent_type=? WHERE session_id=?",
                             (data.get("agent_id"), data.get("agent_type"), session["session_id"]))
                return None
            tool_use_id = data.get("tool_use_id", "")
            _expire(conn, cfg, project)
            behavior = _armed(conn, session["session_id"], "behavior")
            armed_cmd = None if info["read_only"] else _armed(conn, session["session_id"], "command")
            masked = signatures.masking_operators(command)
            if masked and (behavior or armed_cmd or info["critical"]):
                # With ; | || the exit code is the last command's, not the one the bet is about.
                what = "your behaviour check" if behavior else f"`{info['signature']}`"
                return _deny(
                    f"delfi: run {what} on its own, without `{masked[0]}` and further commands after it, so that "
                    "its own exit code settles the bet (a `cd ... &&` before it is fine). If the output is long, "
                    "send it to a file (`> out.log 2>&1`) and read the file in a separate command."
                    + ("" if behavior or armed_cmd else
                       f"\nAlso register your prediction first:\n  {d} bet command <p> \"<what you expect>\"")
                )
            if behavior:
                _bind(conn, behavior, tool_use_id, info)
                return None
            if armed_cmd:
                # The agent bet on "the command I run next": whatever it is, this is it.
                _bind(conn, armed_cmd, tool_use_id, info, sampled=bool(session["sample_pending"]))
                conn.execute("UPDATE sessions SET sample_pending=0 WHERE session_id=?", (session["session_id"],))
                return None
            if info["critical"]:
                return _deny(
                    f"delfi: `{info['signature']}` is a {info['action']} command. Before running it, register "
                    f"your prediction with the Bash tool:\n  {d} bet command <p> \"<what you expect>\"\n"
                    "then run the same command again."
                )
            if not info["read_only"] and _sample_hit(tool_use_id, cfg["sample_rate"]):
                conn.execute("UPDATE sessions SET sample_pending=1 WHERE session_id=?", (session["session_id"],))
                return _deny(
                    "delfi randomly sampled this command for a bet. Register what you expect with the Bash tool:\n"
                    f"  {d} bet command <p> \"<what you expect this command to do>\"\n"
                    "then run the same command again."
                )
            return None
        if tool == "Agent" or tool == "Task":
            _record_delegation(conn, session, data)
            _detect_redo(conn, session, data)
            if _bind_delegation(conn, session, data) is not None or not cfg.get("delegation_bets", True):
                return None
            advice = routing_advice(conn, project, cfg) if cfg.get("phase") == "feedback" else ""
            return _deny(
                f"delfi: before delegating, register your delegation bet with the Bash tool:\n"
                f"  {d} bet delegation <p> \"<what the worker must deliver>\"\n"
                "p = probability that you can use the worker's result without redoing it or delegating it again, "
                "with the model you are choosing for it. Then retry this call."
                + (f"\n\n{advice}" if advice else ""))
        if tool == "ExitPlanMode":
            _mark_plan(conn, session["session_id"])
            return None
        if tool == "Skill" or tool.startswith("mcp__"):
            _record_tool(conn, session, data)
            return None
        if tool in EDIT_TOOLS:
            path = tin.get("file_path") or tin.get("notebook_path") or ""
            if path and (is_within(path, str(config.home())) or is_within(path, os.path.expanduser("~/.claude"))):
                return None
            if _active_task(conn, session) is None:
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
        session = _session(conn, data, project)
        if tool in SHELL_TOOLS:
            bet = conn.execute("SELECT * FROM bets WHERE tool_use_id=? AND status='bound'",
                               (data.get("tool_use_id", ""),)).fetchone()
            if bet:
                _settle_command(conn, bet, failed=False)
        elif tool in ("Agent", "Task"):
            _finish_delegation(conn, data)
        elif tool in EDIT_TOOLS:
            conn.execute("UPDATE sessions SET edits_in_turn=edits_in_turn+1 WHERE session_id=?",
                         (session["session_id"],))
            task = _active_task(conn, session)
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
    if data.get("tool_name") in ("Agent", "Task"):
        with db.connect() as conn:
            _session(conn, data, project)
            bet = conn.execute("SELECT * FROM bets WHERE tool_use_id=? AND status='bound' AND kind='delegation'",
                               (data.get("tool_use_id", ""),)).fetchone()
            if bet:
                label = "interrupted" if data.get("is_interrupt") else "worker failed"
                db.resolve(conn, bet["id"], outcome=None if data.get("is_interrupt") else 0,
                           status="void" if data.get("is_interrupt") else "lost", resolver="delegation", label=label)
        return None
    if data.get("tool_name") not in SHELL_TOOLS:
        return None
    with db.connect() as conn:
        _session(conn, data, project)
        bet = conn.execute("SELECT * FROM bets WHERE tool_use_id=? AND status='bound'",
                           (data.get("tool_use_id", ""),)).fetchone()
        if bet:
            err = (data.get("error") or "").splitlines()[0][:80] if data.get("error") else "failed"
            _settle_command(conn, bet, failed=True, detail=err, interrupted=bool(data.get("is_interrupt")))
    return None


def post_model_switch(data: dict) -> dict | None:
    """The session's model changed (/model, picker, fallback, opusplan, resume): bets from now on use the new one."""
    project = project_of(data.get("cwd"))
    if _disabled(_cfg(), project) or not data.get("to_model"):
        return None
    with db.connect() as conn:
        _session(conn, data, project)
        conn.execute("UPDATE sessions SET model=? WHERE session_id=?", (data["to_model"], data["session_id"]))
    return None


def _wait_for_judge(project: str, cfg: dict) -> None:
    """Give the background judge a few seconds, so its verdict appears in this reply's summary."""
    if judge.backend() == "heuristic":
        return
    deadline = time.time() + float(cfg.get("judge_wait_seconds", 25))
    while time.time() < deadline:
        with db.connect() as conn:
            busy = conn.execute("SELECT 1 FROM bets WHERE project=? AND status='awaiting' AND pending_reply=1 "
                                "AND COALESCE(reply_excerpt, '') != '' LIMIT 1", (project,)).fetchone()
        if not busy:
            return
        time.sleep(0.5)


def stop(data: dict) -> dict | None:
    cfg = _cfg()
    project = project_of(data.get("cwd"))
    if _disabled(cfg, project):
        return None
    d = delfi_cmd()
    _wait_for_judge(project, cfg)
    with db.connect() as conn:
        session = _session(conn, data, project)
        _settle_bound(conn, project)
        _settle_delegations(conn, project)
        _attribute_advisor(conn, session)
        sid, turn = session["session_id"], session["turn"]
        can_block = session["stop_blocks"] < cfg["max_stop_blocks"]
        msg = data.get("last_assistant_message") or ""
        if msg:
            # What the agent says it delivered: context for the judge (local only, never exported).
            # The delfi summary block itself is noise for the judge, so it is cut off.
            marker = SUMMARY_MARKER.search(msg)
            delivered = (msg[:marker.start()] if marker else msg).rstrip(" `\n")
            if delivered:
                conn.execute("UPDATE bets SET delivered=? WHERE session_id=? AND (turn=? OR "
                             "(kind='task' AND status='open'))", (delivered[:2000], sid, turn))
        bets = db.turn_bets(conn, sid, turn)

        # A behaviour bet whose check never ran cannot be scored.
        for b in bets:
            if b["kind"] == "behavior" and b["status"] == "armed":
                db.resolve(conn, b["id"], outcome=None, status="void", resolver="timeout", label="no-check")
            elif b["kind"] == "delegation" and b["status"] == "armed":
                db.resolve(conn, b["id"], outcome=None, status="void", resolver="timeout", label="never delegated")

        has_behavior = any(b["kind"] == "behavior" and b["label"] != "no-check" for b in bets)
        if session["edits_in_turn"] > 0 and not has_behavior and can_block:
            conn.execute("UPDATE sessions SET stop_blocks=stop_blocks+1 WHERE session_id=?", (sid,))
            return {"decision": "block", "reason": (
                "delfi: you changed files in this turn but made no behaviour bet. Before finishing, with the "
                f"Bash tool:\n  {d} bet behavior <p> \"<observable claim about what now works>\"\n"
                "then run a check that exits non-zero if the claim is false. If it can only be verified "
                "elsewhere (server, device), add --deferred instead of a check. Then finish your reply.")}

        # The work is handed to the user: its task bets (whichever turn they started in) and
        # deferred behaviour bets now wait for the user's verdict.
        stack = None
        task = _active_task(conn, session)
        if task is not None:
            stack = task["category"].split(":", 1)[-1]
        handed = conn.execute("SELECT id FROM bets WHERE session_id=? AND kind='task' AND status='open'",
                              (sid,)).fetchall()
        handed_ids = [r["id"] for r in handed]
        if handed_ids and session["plan_model"]:
            # The plan made in plan mode (e.g. Opus with opusplan) belongs to the work now handed over.
            conn.executemany("UPDATE bets SET planned_by=COALESCE(planned_by, ?) WHERE id=?",
                             [(session["plan_model"], i) for i in handed_ids])
            conn.execute("UPDATE sessions SET plan_model=NULL WHERE session_id=?", (sid,))
        for i in handed_ids:
            started = db.get_bet(conn, i)["created_at"]
            used = [r["name"] for r in conn.execute(
                "SELECT DISTINCT kind || ':' || name AS name FROM tool_uses WHERE session_id=? AND created_at>=? "
                "ORDER BY name", (sid, started))]
            conn.execute("UPDATE bets SET status='awaiting', skills=? WHERE id=?", (",".join(used) or None, i))
        for b in db.turn_bets(conn, sid, turn):
            if b["kind"] == "behavior":
                if stack and b["category"].endswith(":unknown"):
                    conn.execute("UPDATE bets SET category=? WHERE id=?", (f"behavior:{stack}", b["id"]))
                if b["deferred"] and b["status"] == "open":
                    conn.execute("UPDATE bets SET status='awaiting' WHERE id=?", (b["id"],))

        if cfg.get("summary", "message") == "message" and can_block:
            text = summary_text(conn, sid, turn, extra_ids=handed_ids)
            if text and not SUMMARY_MARKER.search(msg):
                summary_text(conn, sid, turn, mark_shown=True, extra_ids=handed_ids)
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
    "post-model-switch": post_model_switch,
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
