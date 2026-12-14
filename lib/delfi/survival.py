"""Line fingerprints: did the code the agent wrote survive?

When the agent writes or edits a file we store hashes of the meaningful lines it
added. After ``survival_hours`` we look at the same files again and measure the
fraction of those lines still present. No git required: the comparison uses
the file contents only, normalized for line endings, indentation and spacing.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter

from .util import norm_path, now, read_text

_WS = re.compile(r"\s+")
# Lines that carry no information on their own.
_TRIVIAL = re.compile(r"^[\s{}()\[\];,.:]*$|^(end (if|sub|function|class|module|try|select|while|property)"
                      r"|else|end|begin|try|finally|next|loop|wend|\}\s*else\s*\{|return;?|break;?)$", re.I)


def normalize_line(line: str) -> str:
    return _WS.sub(" ", line.replace("\r", "")).strip()


def meaningful_lines(text: str) -> list[str]:
    out = []
    for raw in (text or "").split("\n"):
        line = normalize_line(raw)
        if len(line.replace(" ", "")) < 6 or _TRIVIAL.match(line):
            continue
        out.append(line)
    return out


def line_hash(line: str) -> str:
    return hashlib.sha1(line.encode("utf-8", "replace")).hexdigest()[:16]


def added_lines(tool_name: str, tool_input: dict) -> dict[str, list[str]]:
    """Meaningful lines the agent added, per file, from a Write/Edit tool call."""
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if not path:
        return {}
    if tool_name == "Write":
        return {path: meaningful_lines(tool_input.get("content", ""))}
    if tool_name == "Edit":
        new = Counter(meaningful_lines(tool_input.get("new_string", "")))
        old = Counter(meaningful_lines(tool_input.get("old_string", "")))
        return {path: list((new - old).elements())}
    if tool_name == "MultiEdit":
        new, old = Counter(), Counter()
        for e in tool_input.get("edits", []) or []:
            new.update(meaningful_lines(e.get("new_string", "")))
            old.update(meaningful_lines(e.get("old_string", "")))
        return {path: list((new - old).elements())}
    if tool_name == "NotebookEdit":
        return {path: meaningful_lines(tool_input.get("new_source", ""))}
    return {}


def record(conn, bet_id: int, tool_name: str, tool_input: dict) -> int:
    stored = 0
    for path, lines in added_lines(tool_name, tool_input).items():
        key = norm_path(path)
        for h, n in Counter(line_hash(l) for l in lines).items():
            conn.execute(
                """INSERT INTO fingerprints(bet_id, file, hash, count) VALUES (?,?,?,?)
                   ON CONFLICT(bet_id, file, hash) DO UPDATE SET count = count + excluded.count""",
                (bet_id, key, h, n),
            )
            stored += n
    return stored


def survival_rate(conn, bet_id: int) -> float | None:
    rows = conn.execute("SELECT file, hash, count FROM fingerprints WHERE bet_id=?", (bet_id,)).fetchall()
    if not rows:
        return None
    by_file: dict[str, list] = {}
    for r in rows:
        by_file.setdefault(r["file"], []).append(r)
    total = kept = 0
    for path, items in by_file.items():
        text = read_text(path)
        present = Counter(line_hash(l) for l in meaningful_lines(text)) if text is not None else Counter()
        for r in items:
            total += r["count"]
            kept += min(r["count"], present.get(r["hash"], 0))
    return kept / total if total else None


def check_due(conn, project: str, hours: float) -> int:
    """Measure survival for every finished task bet of a project that is old enough."""
    cutoff = now() - hours * 3600
    due = conn.execute(
        """SELECT id FROM bets WHERE project=? AND kind='task' AND survival_at IS NULL
           AND created_at <= ? AND id IN (SELECT DISTINCT bet_id FROM fingerprints)""",
        (project, cutoff),
    ).fetchall()
    for row in due:
        rate = survival_rate(conn, row["id"])
        conn.execute("UPDATE bets SET survival_rate=?, survival_at=? WHERE id=?", (rate, now(), row["id"]))
    return len(due)
