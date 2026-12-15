"""Paths and user configuration.

All state lives in a per-user directory (default ``~/.delfi``), never inside the
plugin directory (which changes on every plugin update) and never inside the
user's project (so nothing leaks into their repository).
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

DEFAULTS = {
    # "baseline": the agent bets but gets no feedback profile.
    # "feedback": the calibration profile is injected at session start.
    "phase": "baseline",
    # Projects where delfi is switched off (normalized absolute paths).
    "disabled_projects": [],
    # Fraction of ordinary (non-critical, non-read-only) shell commands that
    # are randomly sampled for a bet, so the agent cannot dodge awkward bets.
    "sample_rate": 0.08,
    # Hours after which the lines written by the agent are checked again.
    "survival_hours": 24,
    # Survival rate at or above which a task counts as "kept".
    "survival_threshold": 0.8,
    # Days after which an unresolved bet expires.
    "expiry_days": 7,
    # Minutes an armed bet waits for its command before it is voided.
    "arm_minutes": 30,
    # Maximum number of times the Stop hook may block within one turn.
    "max_stop_blocks": 2,
    "advisor_escalation": "feedback",  # feedback | always | never: when to suggest consulting the advisor
    "advisor_threshold": 0.7,          # stated p below which consulting the advisor is suggested
    "delegation_bets": True,           # require a bet before each delegation to a subagent
    "routing_min_n": 5,                # settled delegations per subagent and model before routing advice
}


def home() -> Path:
    base = os.environ.get("DELFI_HOME")
    path = Path(base) if base else Path.home() / ".delfi"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return home() / "delfi.db"


def log_path() -> Path:
    return home() / "errors.log"


def judge_log_path() -> Path:
    return home() / "judge.log"


def _config_file() -> Path:
    return home() / "config.json"


def load() -> dict:
    cfg = dict(DEFAULTS)
    f = _config_file()
    if f.exists():
        try:
            cfg.update(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    changed = False
    # Pseudonymous identity used only in exports.
    if not cfg.get("dev_id"):
        cfg["dev_id"] = "dev-" + secrets.token_hex(3)
        changed = True
    if not cfg.get("salt"):
        cfg["salt"] = secrets.token_hex(16)
        changed = True
    if changed:
        save(cfg)
    return cfg


def save(cfg: dict) -> None:
    f = _config_file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, f)
