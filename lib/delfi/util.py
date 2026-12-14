"""Small helpers shared by the CLI and the hooks."""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

from . import config


def now() -> float:
    return time.time()


def norm_path(path: str | os.PathLike | None) -> str:
    """Normalize a filesystem path so the same file always compares equal.

    Windows and macOS file systems are usually case-insensitive and tools mix
    ``\\`` and ``/`` separators, so we compare on a canonical lowercase form
    with forward slashes on those platforms.
    """
    if not path:
        return ""
    p = str(path).strip().strip('"')
    # Git Bash style /c/Users/... -> C:/Users/...
    if os.name == "nt" and len(p) > 2 and p[0] == "/" and p[2] == "/" and p[1].isalpha():
        p = p[1].upper() + ":" + p[2:]
    # realpath, not abspath: on macOS /var is a symlink to /private/var and the
    # shell's cwd and CLAUDE_PROJECT_DIR may name the same folder differently.
    p = os.path.normpath(os.path.realpath(os.path.expanduser(p)))
    p = p.replace("\\", "/")
    if os.name == "nt" or sys.platform == "darwin":
        p = p.lower()
    return p.rstrip("/") or "/"


def project_of(cwd: str | None) -> str:
    return norm_path(os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd())


def is_within(child: str, parent: str) -> bool:
    child, parent = norm_path(child), norm_path(parent)
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def parse_probability(text: str) -> float:
    """Accept 0.85, .85, 85, 85% and return a probability in [0.01, 0.99]."""
    t = str(text).strip().replace(",", ".")
    pct = t.endswith("%")
    if pct:
        t = t[:-1]
    value = float(t)
    if pct or value > 1:
        value /= 100.0
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"probability out of range: {text}")
    # Certainty is never a calibrated statement about real work.
    return min(0.99, max(0.01, value))


def log_error(where: str) -> None:
    try:
        with open(config.log_path(), "a", encoding="utf-8") as fh:
            fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {where}\n")
            fh.write(traceback.format_exc())
    except OSError:
        pass


def read_text(path: str | Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
