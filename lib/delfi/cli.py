"""delfi command line: used by the agent (bet, summary) and by people (report, void, ...)."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
from collections import defaultdict

from . import __version__, config, db, hooks, judge, scoring, survival
from .util import is_within, norm_path, now, parse_probability, project_of


def _out(text: str) -> None:
    sys.stdout.write(text.rstrip("\n") + "\n")


def _session_for_cwd(conn) -> sqlite3.Row | None:
    """The agent's shell does not know its session id: attach to the most recent
    session whose project contains the current directory."""
    cwd = norm_path(os.getcwd())
    for row in conn.execute("SELECT * FROM sessions ORDER BY last_activity DESC LIMIT 50"):
        if is_within(cwd, row["project"]):
            return row
    return None


def _project(conn) -> str:
    s = _session_for_cwd(conn)
    return s["project"] if s else project_of(os.getcwd())


# ------------------------------------------------------------------ agent

def cmd_bet(args) -> int:
    cfg = config.load()
    try:
        p = parse_probability(args.p)
    except ValueError as exc:
        _out(f"delfi: {exc}. Use a probability such as 0.8 or 80%.")
        return 2
    claim = " ".join(args.claim).strip()
    if not claim:
        _out('delfi: describe the claim, e.g. delfi bet task 0.8 "date filter on the appointments list"')
        return 2
    with db.connect() as conn:
        session = _session_for_cwd(conn)
        project = session["project"] if session else project_of(os.getcwd())
        if args.kind == "task" and session is not None:
            current = conn.execute("SELECT * FROM bets WHERE session_id=? AND kind='task' AND status='open' "
                                   "ORDER BY id DESC LIMIT 1", (session["session_id"],)).fetchone()
            if current is not None:
                _out(f"delfi: task bet #{current['id']} is already open for the work in progress "
                     f"(\"{current['claim'][:60]}\"). No new bet registered: carry on with the work.")
                return 0
        if args.kind in ("command", "behavior") and session is not None:  # delegations queue up instead
            # A new prediction about "the next command" replaces an older one that never ran.
            conn.execute("UPDATE bets SET status='void', label='superseded', resolver='timeout', resolved_at=? "
                         "WHERE session_id=? AND kind=? AND status='armed'", (now(), session["session_id"], args.kind))
        if args.kind == "task":
            status, category = "open", "task:unknown"
        elif args.kind == "command":
            status, category = "armed", "command:pending"
        elif args.kind == "delegation":
            status, category = "armed", "delegation:pending"
        else:  # behavior
            status = "open" if args.deferred else "armed"
            category = "behavior:unknown"
        if args.expect_fail and args.kind != "command":
            _out("delfi: --expect-fail only applies to command bets.")
            return 2
        bet = db.add_bet(conn, session=session, project=project, kind=args.kind, category=category,
                         claim=claim, p=p, status=status, deferred=args.deferred, phase=cfg.get("phase", "baseline"))
        if args.expect_fail:
            conn.execute("UPDATE bets SET expect_fail=1 WHERE id=?", (bet["id"],))
    if args.kind == "task":
        _out(f"🎲 #{bet['id']} task bet registered. It will be settled by the user's reply.")
    hint = _escalation_hint(cfg, session, project, args.kind, p)
    if hint:
        _out(hint)
    if args.kind == "task":
        return 0
    elif args.kind == "delegation":
        _out(f"🎲 #{bet['id']} delegation bet registered ({p:.0%}). Now make the Agent call; "
             f"add #{bet['id']} to its description if you are delegating several things at once.")
        if cfg.get("phase") == "feedback":
            with db.connect() as conn:
                advice = hooks.routing_advice(conn, project, cfg)
            if advice:
                _out(advice)
    elif args.kind == "command" and args.expect_fail:
        _out(f"🎲 #{bet['id']} command bet registered: {p:.0%} that the command FAILS as expected. "
             "Now run the command.")
    elif args.kind == "command":
        _out(f"🎲 #{bet['id']} command bet registered: {p:.0%} that the command succeeds. Now run the command.")
    elif args.deferred:
        _out(f"🎲 #{bet['id']} deferred behaviour bet registered ({p:.0%}). The user's verdict will settle it.")
    else:
        _out(f"🎲 #{bet['id']} behaviour bet registered ({p:.0%}). Your next command is the check: "
             f"it must exit non-zero if the claim is false.")
    return 0


def _escalation_hint(cfg: dict, session, project: str, kind: str, p: float) -> str:
    """Feedback phase only: low stated confidence + an available advisor -> consult it."""
    if kind not in ("task", "behavior") or session is None or not session["advisor_model"]:
        return ""
    if not hooks.escalation_active(cfg):
        return ""
    threshold = float(cfg.get("advisor_threshold", 0.7))
    if p >= threshold:
        return ""
    when = "before committing to an approach" if kind == "task" else "before declaring the work done"
    text = (f"delfi: your confidence is low ({p:.0%}). The advisor ({session['advisor_model']}) is available: "
            f"consult it {when}.")
    with db.connect() as conn:
        past = conn.execute(
            "SELECT outcome FROM bets WHERE project=? AND kind=? AND p<? AND status IN ('won','lost')",
            (project, kind, threshold)).fetchall()
    if len(past) >= 10:
        rate = sum(r["outcome"] for r in past) / len(past)
        text += (f" In this project, your {kind} bets below {threshold:.0%} came true {rate:.0%} of the time "
                 f"(n={len(past)}).")
    return text


def cmd_summary(args) -> int:
    with db.connect() as conn:
        s = _session_for_cwd(conn)
        if not s:
            _out("delfi: no session found for this directory.")
            return 1
        text = hooks.summary_text(conn, s["session_id"], s["turn"])
    _out(text or "delfi: no bets in this turn.")
    return 0


def cmd_settle(args) -> int:
    verdict = args.verdict
    status, outcome = {"won": ("won", 1), "lost": ("lost", 0), "void": ("void", None)}[verdict]
    with db.connect() as conn:
        bet = db.get_bet(conn, args.id)
        if bet is None:
            _out(f"delfi: bet #{args.id} not found.")
            return 1
        db.resolve(conn, bet["id"], outcome=outcome, status=status, resolver="user", label=f"settled:{verdict}")
    _out(f"delfi: #{args.id} settled as {verdict}.")
    return 0


def cmd_void(args) -> int:
    with db.connect() as conn:
        if args.id is not None:
            bet = db.get_bet(conn, args.id)
        else:
            project = _project(conn)
            bet = conn.execute(
                "SELECT * FROM bets WHERE project=? AND status IN ('won','lost') ORDER BY resolved_at DESC LIMIT 1",
                (project,),
            ).fetchone()
        if bet is None:
            _out("delfi: no settled bet to void.")
            return 1
        db.resolve(conn, bet["id"], outcome=None, status="void", resolver="manual", label="voided-by-user")
    _out(f"delfi: #{bet['id']} ({bet['kind']}: {bet['claim'][:60]}) is now void and will not count.")
    return 0


# ----------------------------------------------------------------- people

def _rows(conn, all_projects: bool) -> list[dict]:
    if all_projects:
        return [dict(r) for r in conn.execute("SELECT * FROM bets ORDER BY id")]
    return [dict(r) for r in conn.execute("SELECT * FROM bets WHERE project=? ORDER BY id", (_project(conn),))]


def cmd_report(args) -> int:
    cfg = config.load()
    with db.connect() as conn:
        project = _project(conn)
        survival.check_due(conn, project, cfg["survival_hours"])
        rows = _rows(conn, args.all)
    scope = "all projects" if args.all else project
    _out(f"[{scope}]")
    _out(scoring.report(rows, cfg["survival_threshold"], group_key=args.by))
    return 0


def _when(ts: float | None) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def _verdict(r) -> str:
    """Final label, plus the keyword label when the judge disagreed with it."""
    label = r["label"] or ""
    h = r["heuristic_label"]
    if r["resolver"] == "judge" and h and h != label:
        return f"{label} (keywords: {h})"
    return label


def _bet_detail(r) -> str:
    lines = [
        f"#{r['id']}  {r['kind']}  {r['category']}  {_when(r['created_at'])}",
        f"  claim      {r['claim']}",
        f"  stated     {r['p']:.0%}",
        f"  by         {r['agent_type'] or 'main agent'} · model {r['model'] or '?'} · effort {r['effort'] or '?'}",
        f"  status     {r['status']}" + (f"  (outcome {r['outcome']})" if r["outcome"] is not None else ""),
        f"  settled by {r['resolver'] or '-'}  {_when(r['resolved_at'])}",
        f"  verdict    {_verdict(r) or '-'}",
    ]
    if r["judge_reason"]:
        lines.append(f"  judge      {r['judge_reason']}")
    if r["judge_log"]:
        lines.append("  judge log")
        lines.extend(f"    {entry}" for entry in str(r["judge_log"]).splitlines()[-8:])
    if r["signature"]:
        lines.append(f"  command    {r['signature']}")
    if r["deferred"]:
        lines.append("  deferred   verified elsewhere, settled by the user")
    if r["sampled"]:
        lines.append("  sampled    chosen at random by delfi")
    if r["expect_fail"]:
        lines.append("  expects    the command to FAIL (stated p is the probability that it fails)")
    if r["skills"]:
        lines.append(f"  used       {r['skills'].replace(',', ', ')}")
    if r["advisor_model"]:
        lines.append(f"  advisor    {r['advisor_model']}, consulted {r['advisor_calls'] or 0} times")
    if r["planned_by"]:
        lines.append(f"  planned by {r['planned_by']} (plan mode)")
    if r["kind"] == "delegation":
        with db.connect() as conn:
            d = conn.execute("SELECT * FROM delegations WHERE bet_id=?", (r["id"],)).fetchone()
        if d is not None:
            model = d["resolved_model"] or d["requested_model"] or "inherited model"
            cost = f", {d['total_tokens']} tokens" if d["total_tokens"] else ""
            time_ = f", {d['duration_ms'] / 1000:.0f}s" if d["duration_ms"] else ""
            lines.append(f"  worker     {d['subagent_type']} on {model}{cost}{time_}")
        if r["task_id"]:
            lines.append(f"  for task   #{r['task_id']}")
    if r["survival_rate"] is not None:
        lines.append(f"  survival   {r['survival_rate']:.0%} of the lines still intact ({_when(r['survival_at'])})")
    for title, key in (("request", "request"), ("delivered", "delivered"), ("user reply", "reply_excerpt")):
        if r[key]:
            text = " ".join(str(r[key]).split())
            lines.append(f"  {title:<10} {text[:300]}{'...' if len(text) > 300 else ''}")
    return "\n".join(lines)


def cmd_bets(args) -> int:
    with db.connect() as conn:
        if args.id is not None:
            r = db.get_bet(conn, args.id)
            if r is None:
                _out(f"delfi: bet #{args.id} not found.")
                return 1
            _out(_bet_detail(r))
            return 0
        q, params = "SELECT * FROM bets WHERE 1=1", []
        if not args.all:
            q += " AND project=?"
            params.append(_project(conn))
        if args.kind:
            q += " AND kind=?"
            params.append(args.kind)
        if args.status:
            q += " AND status=?"
            params.append(args.status)
        if args.judged:
            q += " AND resolver='judge'"
        if args.disagree:
            q += " AND resolver='judge' AND heuristic_label IS NOT NULL AND heuristic_label != label"
        if args.sample:
            q += " ORDER BY RANDOM() LIMIT ?"
            params.append(args.sample)
        else:
            q += " ORDER BY id DESC LIMIT ?"
            params.append(args.limit)
        rows = conn.execute(q, params).fetchall()
    if not rows:
        _out("delfi: no bets match.")
        return 0
    if args.sample or args.detail:
        _out("\n\n".join(_bet_detail(r) for r in rows))
        return 0
    _out(f"{'id':>5}  {'date':<16}  {'kind':<8}  {'category':<20}  {'p':>4}  {'status':<8}  {'verdict':<34}  claim")
    for r in rows:
        claim = " ".join(r["claim"].split())
        _out(f"{r['id']:>5}  {_when(r['created_at']):<16}  {r['kind']:<8}  {r['category'][:20]:<20}  "
             f"{r['p']:>4.0%}  {r['status']:<8}  {_verdict(r)[:34]:<34}  {claim[:50]}")
    _out("\nDetails: delfi bets <id>    Judge disagreements: delfi bets --disagree    "
         "Audit sample: delfi bets --sample 20")
    return 0


def cmd_profile(args) -> int:
    cfg = config.load()
    with db.connect() as conn:
        rows = _rows(conn, False)
        if args.full:
            session = _session_for_cwd(conn)
            project = session["project"] if session else project_of(os.getcwd())
            _out("Exactly what the agent receives at the start of a session in this project:")
            _out("-" * 72)
            _out(hooks.session_context(conn, cfg, project, None))
            _out("-" * 72)
            if cfg.get("phase") != "feedback":
                _out("Phase is 'baseline': no calibration profile is included, on purpose.")
            return 0
    text = scoring.profile(rows, cfg["survival_threshold"])
    _out(text or f"delfi: not enough data yet (need {scoring.MIN_N_PROFILE} settled bets per category "
                 "before delfi says anything about it).")
    if cfg.get("phase") != "feedback":
        _out("\nPhase is 'baseline': the agent does NOT receive this profile yet. That is deliberate: first we "
             "measure its natural calibration, then `delfi phase feedback` turns the profile on.")
    else:
        _out("\nPhase is 'feedback': the agent receives this profile at the start of every session.")
    return 0


def cmd_status(args) -> int:
    cfg = config.load()
    with db.connect() as conn:
        project = _project(conn)
        counts = dict(conn.execute(
            "SELECT status, COUNT(*) FROM bets WHERE project=? GROUP BY status", (project,)).fetchall())
        sessions = conn.execute("SELECT COUNT(*) AS n, MAX(last_activity) AS last FROM sessions WHERE project=?",
                                (project,)).fetchone()
    disabled = any(is_within(project, p) for p in cfg.get("disabled_projects", []))
    _out(f"delfi {__version__}  project: {project}")
    _out(f"state: {'OFF' if disabled else 'on'}   phase: {cfg.get('phase')}   data: {config.db_path()}")
    if sessions["n"]:
        ago = int(now() - sessions["last"])
        _out(f"hooks: active ({sessions['n']} sessions seen here, last activity {ago}s ago)")
    else:
        _out("hooks: NOT SEEN in this project yet. Start a new session after installing; if this persists, "
             "the hooks are not running (on Windows they need Git Bash).")
    with db.connect() as conn:
        s = _session_for_cwd(conn)
    adv = (s["advisor_model"] if s is not None else None) or hooks.advisor_model(os.getcwd())
    _out(f"advisor: {adv or 'not configured'}" + (
        f"   escalation hints: {'on' if hooks.escalation_active(cfg) else 'off (baseline)'}" if adv else ""))
    jb = judge.backend()
    _out("judge: " + {"api": "independent model via ANTHROPIC_API_KEY",
                      "claude-cli": "independent model via the claude CLI (hooks disabled)",
                      "heuristic": "keywords only (no claude CLI or API key found): verdicts on replies "
                                   "cannot tell a correction from a change of requirements"}[jb])
    errors = config.log_path()
    if errors.exists() and errors.stat().st_size:
        _out(f"errors: see {errors}")
    _out("bets: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none yet"))
    return 0


def cmd_onoff(args) -> int:
    cfg = config.load()
    with db.connect() as conn:
        project = _project(conn)
    dis = [p for p in cfg.get("disabled_projects", []) if p != project]
    if args.command == "off":
        dis.append(project)
    cfg["disabled_projects"] = dis
    config.save(cfg)
    _out(f"delfi is now {'OFF' if args.command == 'off' else 'on'} for {project}. Start a new session to apply.")
    return 0


def cmd_phase(args) -> int:
    cfg = config.load()
    if args.value:
        cfg["phase"] = args.value
        config.save(cfg)
    _out(f"delfi phase: {cfg['phase']}")
    return 0


def cmd_delegations(args) -> int:
    """What the coordinator delegated, to which model, how often it was usable, at what cost."""
    with db.connect() as conn:
        project = _project(conn)
        q = ("SELECT d.*, b.status AS bet_status, b.p AS bet_p FROM delegations d LEFT JOIN bets b ON b.id=d.bet_id"
             + ("" if args.all else " WHERE d.project=?"))
        rows = conn.execute(q + " ORDER BY d.created_at DESC", () if args.all else (project,)).fetchall()
    if not rows:
        _out("delfi: no delegations to subagents recorded yet.")
        return 0
    groups = defaultdict(list)
    for r in rows:
        groups[(r["subagent_type"], r["resolved_model"] or r["requested_model"] or "inherit")].append(r)
    _out(f"{'subagent':<20} {'model':<22} {'runs':>5} {'avg tokens':>11} {'avg time':>9} {'usable':>9} "
         f"{'stated':>7} {'tokens/usable':>14}")
    for (kind, model), items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        tokens = [i["total_tokens"] for i in items if i["total_tokens"]]
        times = [i["duration_ms"] for i in items if i["duration_ms"]]
        settled = [i for i in items if i["bet_status"] in ("won", "lost")]
        won = sum(1 for i in settled if i["bet_status"] == "won")
        stated = [i["bet_p"] for i in settled]
        per_usable = f"{sum(tokens) / won / 1000:.0f}k" if tokens and won else "-"
        _out(f"{kind[:20]:<20} {str(model)[:22]:<22} {len(items):>5} "
             f"{(sum(tokens) // len(tokens)) if tokens else '-':>11} "
             f"{(f'{sum(times) / len(times) / 1000:.0f}s') if times else '-':>9} "
             f"{(f'{won}/{len(settled)}') if settled else '-':>9} "
             f"{(f'{sum(stated) / len(stated):.0%}') if stated else '-':>7} {per_usable:>14}")
    _out("\nusable = delegation bets won / settled: the result was used without redoing or re-delegating it.")
    return 0


def cmd_doctor(args) -> int:
    """End-to-end check of the judge on a synthetic case, with the raw output."""
    import time as _t
    kind = judge.backend()
    _out(f"judge backend: {kind}")
    if kind == "heuristic":
        _out("No model available: install the claude CLI or set ANTHROPIC_API_KEY. Verdicts use keywords only.")
        return 1
    fake = {"id": 1, "created_at": _t.time(), "request": "Make hello.py print today's date as DD/MM/YYYY.",
            "delivered": "Created hello.py; it prints 14/12/2026.", "claim": "hello.py prints the date",
            "ambiguous_reply": None}
    raw: dict = {}
    started = _t.time()
    verdicts = judge.ask(judge.build_prompt([fake], "perfect, it works"), [1], raw)
    verdict = verdicts.get(1)
    elapsed = _t.time() - started
    _out(f"executable:  {raw.get('exe')}")
    _out(f"exit code:   {raw.get('returncode')}")
    _out(f"stdout:      {str(raw.get('stdout', '')).strip()[:500]!r}")
    _out(f"stderr:      {str(raw.get('stderr', '')).strip()[:500]!r}")
    _out(f"verdict:     {verdict}   (expected: accepted)")
    _out(f"time:        {elapsed:.1f}s")
    _out(f"log:         {config.judge_log_path()}")
    if verdict and verdict[0] == "accepted":
        _out("OK: the judge works.")
        return 0
    _out("PROBLEM: the judge did not return the expected verdict. The output above says why.")
    return 1


def cmd_rejudge(args) -> int:
    """Re-run the independent judge on past verdicts that came from the user's replies."""
    if judge.backend() == "heuristic":
        _out("delfi: no judge available (install the claude CLI or set ANTHROPIC_API_KEY).")
        return 1
    with db.connect() as conn:
        project = _project(conn)
        q = "SELECT * FROM bets WHERE resolver IN ('user-reply','judge') AND reply_excerpt IS NOT NULL"
        rows = conn.execute(q + ("" if args.all else " AND project=?"), () if args.all else (project,)).fetchall()
    if not args.force:
        rows = [r for r in rows if r["resolver"] == "user-reply"]
    if args.model:
        judge.MODEL_OVERRIDE = args.model
    if not rows:
        _out("delfi: nothing to re-judge.")
        return 0
    _out(f"delfi: re-judging {len(rows)} verdicts{' (dry run: nothing is changed)' if args.dry_run else ''}...")
    changes = judge.rejudge(rows, dry_run=args.dry_run,
                            progress=lambda n, tot: print(f"  message {n}/{tot}", flush=True))
    for bet_id, old, new, label, reason in changes:
        _out(f"#{bet_id:<5} {old:>5} -> {new:<5} [{label}] {reason}")
    _out(f"delfi: {len(changes)} of {len(rows)} verdicts {'would change' if args.dry_run else 'changed'}.")
    return 0


# ---------------------------------------------------------- export / merge

EXPORT_FIELDS = ["uid", "kind", "category", "resolver", "label", "heuristic_label", "p", "status", "outcome",
                 "sampled", "deferred", "expect_fail", "survival_rate", "model", "effort", "phase",
                 "advisor_model", "advisor_calls", "planned_by"]
BUILTIN_AGENTS = {"Explore", "Plan", "general-purpose", "statusline-setup"}


def _iso_week(ts: float) -> str:
    y, w, _ = dt.date.fromtimestamp(ts).isocalendar()
    return f"{y}-W{w:02d}"


def export_records(rows: list[dict], cfg: dict) -> list[dict]:
    """Sanitized records: no code, no file names, no commands, no claims, no replies."""
    out = []
    for r in rows:
        rec = {k: r.get(k) for k in EXPORT_FIELDS}
        if rec["label"] and rec["resolver"] == "exit-code" and r.get("outcome") is not None:
            # The command's real exit status, also for --expect-fail bets (where winning means it failed).
            exited_ok = (r.get("outcome") == 1) != bool(r.get("expect_fail"))
            rec["label"] = "exit 0" if exited_ok else "failed"
        # Custom subagent and skill names can reveal internal tooling: only built-ins are named.
        at = r.get("agent_type")
        rec["agent_type"] = None if at is None else (at if at in BUILTIN_AGENTS else "custom")
        if (rec["category"] or "").startswith("delegation:") and rec["category"][11:] not in BUILTIN_AGENTS | {"pending"}:
            rec["category"] = "delegation:custom"
        rec["skills_used"] = len([s for s in (r.get("skills") or "").split(",") if s])
        rec["dev"] = cfg["dev_id"]
        rec["repo"] = "r-" + hashlib.sha256((cfg["salt"] + r["project"]).encode()).hexdigest()[:8]
        rec["week"] = _iso_week(r["created_at"])
        out.append(rec)
    return out


def cmd_export(args) -> int:
    cfg = config.load()
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM bets ORDER BY id")]
    records = export_records(rows, cfg)
    if args.dry_run:
        _out(f"delfi export (dry run): {len(records)} records. Exactly this would be written:")
        for rec in records[:20]:
            _out(json.dumps(rec, ensure_ascii=False))
        if len(records) > 20:
            _out(f"... and {len(records) - 20} more records with the same fields.")
        return 0
    path = args.output or f"delfi-{cfg['dev_id']}-{dt.date.today().isoformat()}.jsonl"
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    _out(f"delfi: wrote {len(records)} records to {path}")
    return 0


def cmd_merge(args) -> int:
    cfg = config.load()
    latest: dict[str, dict] = {}
    for path in args.files:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rec = json.loads(line)
                    latest[rec["dev"] + ":" + rec["uid"]] = rec  # later exports win
    rows = list(latest.values())
    _out(f"delfi merge: {len(rows)} bets from {len(args.files)} files, "
         f"{len({r['dev'] for r in rows})} developers, {len({r['repo'] for r in rows})} repos")
    _out(scoring.report(rows, cfg["survival_threshold"], group_key=args.by))
    return 0


# -------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="delfi", description="Know thyself, for AI agents.")
    ap.add_argument("--version", action="version", version=f"delfi {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    b = sub.add_parser("bet", help="register a prediction")
    b.add_argument("kind", choices=["task", "command", "behavior", "delegation"])
    b.add_argument("p", help="probability, e.g. 0.8 or 80%%")
    b.add_argument("claim", nargs="+")
    b.add_argument("--deferred", action="store_true", help="behaviour verified elsewhere, settled by the user")
    b.add_argument("--expect-fail", action="store_true",
                   help="command bets: you expect the command to FAIL; p is the probability that it fails")
    b.set_defaults(func=cmd_bet)

    s = sub.add_parser("summary", help="print the summary block for the current turn")
    s.set_defaults(func=cmd_summary)

    st = sub.add_parser("settle", help="record the user's verdict on a bet")
    st.add_argument("id", type=int)
    st.add_argument("verdict", choices=["won", "lost", "void"])
    st.set_defaults(func=cmd_settle)

    v = sub.add_parser("void", help="void a settled bet (default: the most recent one)")
    v.add_argument("id", type=int, nargs="?")
    v.set_defaults(func=cmd_void)

    r = sub.add_parser("report", help="calibration report")
    r.add_argument("--all", action="store_true", help="all projects")
    r.add_argument("--by", choices=["kind", "category", "model", "effort", "agent_type", "skills", "advisor",
                                    "plan", "phase"],
                   help="group the report")
    r.set_defaults(func=cmd_report)

    bl = sub.add_parser("bets", help="list bets, or show one in detail")
    bl.add_argument("id", type=int, nargs="?", help="show this bet in detail")
    bl.add_argument("--all", action="store_true", help="all projects")
    bl.add_argument("--limit", type=int, default=20)
    bl.add_argument("--kind", choices=["task", "command", "behavior", "delegation"])
    bl.add_argument("--status", choices=["open", "armed", "bound", "delivered", "awaiting", "won", "lost", "void",
                                         "expired"])
    bl.add_argument("--judged", action="store_true", help="only verdicts given by the judge")
    bl.add_argument("--disagree", action="store_true", help="only verdicts where the judge overruled the keywords")
    bl.add_argument("--sample", type=int, metavar="N", help="N random bets in detail, for a manual audit")
    bl.add_argument("--detail", action="store_true", help="show every listed bet in detail")
    bl.set_defaults(func=cmd_bets)

    sub.add_parser("doctor", help="check the judge end to end").set_defaults(func=cmd_doctor)

    dg = sub.add_parser("delegations", help="subagent runs: model, tokens, time, bets won/lost")
    dg.add_argument("--all", action="store_true", help="all projects")
    dg.set_defaults(func=cmd_delegations)

    rj = sub.add_parser("rejudge", help="re-run the independent judge on verdicts from user replies")
    rj.add_argument("--all", action="store_true", help="all projects")
    rj.add_argument("--force", action="store_true", help="also re-judge verdicts already judged")
    rj.add_argument("--dry-run", action="store_true", help="show what would change without changing it")
    rj.add_argument("--model", help="judge model for this run only, e.g. sonnet")
    rj.set_defaults(func=cmd_rejudge)

    pr = sub.add_parser("profile", help="what the agent would be told about itself")
    pr.add_argument("--full", action="store_true", help="everything the agent receives at session start")
    pr.set_defaults(func=cmd_profile)
    sub.add_parser("status", help="state of delfi for this project").set_defaults(func=cmd_status)
    sub.add_parser("on", help="enable delfi for this project").set_defaults(func=cmd_onoff)
    sub.add_parser("off", help="disable delfi for this project").set_defaults(func=cmd_onoff)

    ph = sub.add_parser("phase", help="show or set the experiment phase")
    ph.add_argument("value", nargs="?", choices=["baseline", "feedback"])
    ph.set_defaults(func=cmd_phase)

    e = sub.add_parser("export", help="write sanitized records for sharing")
    e.add_argument("--dry-run", action="store_true")
    e.add_argument("-o", "--output")
    e.set_defaults(func=cmd_export)

    m = sub.add_parser("merge", help="combined report from several exports")
    m.add_argument("files", nargs="+")
    m.add_argument("--by", choices=["dev", "repo", "kind", "category", "model", "effort", "agent_type", "advisor",
                                    "plan", "phase"])
    m.set_defaults(func=cmd_merge)

    h = sub.add_parser("hook", help=argparse.SUPPRESS)
    h.add_argument("event", choices=sorted(hooks.HANDLERS))
    h.set_defaults(func=lambda a: hooks.run(a.event))
    return ap


def main(argv: list[str] | None = None) -> int:
    # Windows consoles may not be UTF-8; never crash on the 🎲 or ✓ characters.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)
