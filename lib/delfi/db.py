"""SQLite ledger: bets, sessions and the fingerprints used for survival checks."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from typing import Iterator

from . import config
from .util import now

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    project        TEXT NOT NULL,
    model          TEXT,
    started_at     REAL NOT NULL,
    last_activity  REAL NOT NULL,
    turn           INTEGER NOT NULL DEFAULT 0,
    edits_in_turn  INTEGER NOT NULL DEFAULT 0,
    stop_blocks    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    uid            TEXT NOT NULL UNIQUE,
    created_at     REAL NOT NULL,
    session_id     TEXT,
    project        TEXT NOT NULL,
    turn           INTEGER,
    kind           TEXT NOT NULL,          -- task | command | behavior | delegation
    category       TEXT NOT NULL,
    claim          TEXT NOT NULL,
    p              REAL NOT NULL,
    sampled        INTEGER NOT NULL DEFAULT 0,
    deferred       INTEGER NOT NULL DEFAULT 0,
    -- open | armed | bound | delivered | awaiting | won | lost | void | expired
    status         TEXT NOT NULL,
    tool_use_id    TEXT,
    signature      TEXT,
    resolver       TEXT,                   -- exit-code | user-reply | user | manual
    label          TEXT,                   -- classifier label or note
    reply_excerpt  TEXT,                   -- local only, never exported
    resolved_at    REAL,
    outcome        INTEGER,                -- 1 won, 0 lost, NULL otherwise
    survival_rate  REAL,
    survival_at    REAL,
    model          TEXT,
    phase          TEXT
);

CREATE INDEX IF NOT EXISTS bets_session ON bets(session_id, turn);
CREATE INDEX IF NOT EXISTS bets_status ON bets(status);
CREATE INDEX IF NOT EXISTS bets_project ON bets(project);

CREATE TABLE IF NOT EXISTS delegations (
    tool_use_id     TEXT PRIMARY KEY,
    session_id      TEXT,
    project         TEXT,
    turn            INTEGER,
    created_at      REAL,
    subagent_type   TEXT,
    description     TEXT,
    requested_model TEXT,           -- the model alias the coordinator asked for, if any
    resolved_model  TEXT,           -- the model that actually ran
    models_used     TEXT,
    agent_id        TEXT,
    total_tokens    INTEGER,
    duration_ms     INTEGER,
    status          TEXT,
    finished_at     REAL
);

CREATE TABLE IF NOT EXISTS tool_uses (
    session_id TEXT,
    turn       INTEGER,
    kind       TEXT,                -- skill | mcp
    name       TEXT,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS fingerprints (
    bet_id   INTEGER NOT NULL,
    file     TEXT NOT NULL,
    hash     TEXT NOT NULL,
    count    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (bet_id, file, hash)
);
"""

# Columns added after 0.1.0. Existing databases are upgraded in place.
MIGRATIONS = {
    "sessions": {
        "last_prompt": "TEXT", "transcript_path": "TEXT", "sample_pending": "INTEGER",
        "effort": "TEXT",           # current effort level (low|medium|high|xhigh|max), from the hooks
        "agent_id": "TEXT",         # who ran the last delfi command: a subagent's id, or NULL for the main agent
        "agent_type": "TEXT",
        "advisor_model": "TEXT",    # advisor configured in Claude Code settings, if any
        "advisor_seen": "INTEGER",  # advisor consultations already attributed to work
        "plan_model": "TEXT",       # model seen in plan mode, until the planned work is handed over
    },
    "delegations": {
        "bet_id": "INTEGER",        # the coordinator's delegation bet on this run
        "prompt": "TEXT",           # what was delegated (local only, used to recognise a redo)
    },
    "bets": {
        "request": "TEXT",          # the user's request that started the turn (local only)
        "delivered": "TEXT",        # what the agent said it delivered (local only)
        "heuristic_label": "TEXT",  # keyword verdict kept for auditing the judge
        "judge_reason": "TEXT",     # the judge's one-sentence reason
        "shown": "INTEGER",         # 1 once a verdict from a reply has been shown in a summary
        "pending_reply": "INTEGER", # 1 while the judge checks whether the latest message settles it
        "ambiguous_reply": "TEXT",  # a message that may be a verdict on this or another bet
        "clarify_asked": "INTEGER", # 1 once the user has been asked which work it referred to
        "judge_log": "TEXT",        # every judge decision on this bet, settling or not (local only)
        "expect_fail": "INTEGER",   # 1: the bet is that the command FAILS (e.g. a test written before the fix)
        "effort": "TEXT",           # effort level when the bet was made
        "agent_id": "TEXT",         # set when a subagent made the bet
        "agent_type": "TEXT",       # the subagent's type (Explore, general-purpose, a custom name...)
        "skills": "TEXT",           # skills and MCP servers used during the task (comma separated)
        "advisor_model": "TEXT",    # advisor available while the task ran
        "advisor_calls": "INTEGER", # times the agent consulted the advisor during the task
        "planned_by": "TEXT",       # model that planned the work in plan mode (e.g. opusplan), if any
        "task_id": "INTEGER",       # delegation bets: the task the delegated work belongs to
    },
}

OPEN_STATES = ("open", "armed", "bound", "delivered", "awaiting")
FINAL_STATES = ("won", "lost", "void", "expired")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(config.db_path()), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


# ---------------------------------------------------------------- sessions

def touch_session(conn, session_id: str, project: str, model: str | None = None) -> sqlite3.Row:
    t = now()
    row = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO sessions(session_id, project, model, started_at, last_activity) VALUES (?,?,?,?,?)",
            (session_id, project, model, t, t),
        )
    else:
        conn.execute(
            "UPDATE sessions SET last_activity=?, model=COALESCE(?, model) WHERE session_id=?",
            (t, model, session_id),
        )
    return conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()


def new_turn(conn, session_id: str) -> int:
    conn.execute(
        "UPDATE sessions SET turn=turn+1, edits_in_turn=0, stop_blocks=0, last_activity=? WHERE session_id=?",
        (now(), session_id),
    )
    return conn.execute("SELECT turn FROM sessions WHERE session_id=?", (session_id,)).fetchone()["turn"]


def current_session(conn, project: str) -> sqlite3.Row | None:
    """The most recently active session of a project.

    The CLI runs inside the agent's shell, which does not know the session id,
    so it attaches to the latest session the hooks saw for this project.
    """
    return conn.execute(
        "SELECT * FROM sessions WHERE project=? ORDER BY last_activity DESC LIMIT 1", (project,)
    ).fetchone()


# -------------------------------------------------------------------- bets

def add_bet(conn, *, session: sqlite3.Row | None, project: str, kind: str, category: str,
            claim: str, p: float, status: str, sampled: bool = False, deferred: bool = False,
            phase: str = "baseline") -> sqlite3.Row:
    cur = conn.execute(
        """INSERT INTO bets(uid, created_at, session_id, project, turn, kind, category, claim, p,
                            sampled, deferred, status, model, phase, request, effort, agent_id, agent_type,
                            advisor_model, planned_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            uuid.uuid4().hex[:12], now(),
            session["session_id"] if session else None, project,
            session["turn"] if session else None,
            kind, category, claim.strip()[:300], p, int(sampled), int(deferred), status,
            session["model"] if session else None, phase,
            (session["last_prompt"] if session else None),
            (session["effort"] if session else None),
            (session["agent_id"] if session else None),
            (session["agent_type"] if session else None),
            (session["advisor_model"] if session else None),
            (session["plan_model"] if session and kind == "task" else None),
        ),
    )
    return conn.execute("SELECT * FROM bets WHERE id=?", (cur.lastrowid,)).fetchone()


def resolve(conn, bet_id: int, *, outcome: int | None, status: str, resolver: str,
            label: str | None = None, excerpt: str | None = None) -> None:
    conn.execute(
        """UPDATE bets SET status=?, outcome=?, resolver=?, label=COALESCE(?, label),
                          reply_excerpt=COALESCE(?, reply_excerpt), resolved_at=?
           WHERE id=?""",
        (status, outcome, resolver, label, excerpt, now(), bet_id),
    )


def get_bet(conn, bet_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM bets WHERE id=?", (bet_id,)).fetchone()


def turn_bets(conn, session_id: str, turn: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM bets WHERE session_id=? AND turn=? ORDER BY id", (session_id, turn)
    ).fetchall()


def to_json(row: sqlite3.Row) -> str:
    return json.dumps(dict(row), ensure_ascii=False)
