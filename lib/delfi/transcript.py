"""Safety net: recover a command's real outcome from the session transcript.

A bet bound to a command is normally settled by the PostToolUse /
PostToolUseFailure hook. If that event never reaches delfi (seen in practice for
failed commands in some environments), the transcript still records the tool
result, with an error flag, under the same tool_use_id.

The transcript is written asynchronously and may lag, so callers retry later
(next prompt, next session) for anything not found yet.
"""

from __future__ import annotations

import json
from typing import Iterable


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def advisor_calls(path: str | None) -> int:
    """How many times the advisor has been consulted so far in this transcript.

    The advisor is a server tool: it never goes through the hooks, but each consultation
    is recorded as a `server_tool_use` block named "advisor".
    """
    if not path:
        return 0
    count, seen = 0, set()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "advisor" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                for node in _walk(obj):
                    if node.get("type") == "server_tool_use" and node.get("name") == "advisor":
                        key = node.get("id") or id(node)
                        if key not in seen:
                            seen.add(key)
                            count += 1
    except OSError:
        pass
    return count


def tool_results(path: str | None, ids: Iterable[str]) -> dict[str, bool]:
    """{tool_use_id: is_error} for the requested ids found in a JSONL transcript."""
    wanted = {i for i in ids if i}
    found: dict[str, bool] = {}
    if not path or not wanted:
        return found
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not any(i in line for i in wanted):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                for node in _walk(obj):
                    if node.get("type") == "tool_result" and node.get("tool_use_id") in wanted:
                        found[node["tool_use_id"]] = bool(node.get("is_error"))
    except OSError:
        pass
    return found
