"""Calibration metrics, the report and the feedback profile.

Every metric is computed per signal type and never blended into one number:
command results, behaviour checks, the user's judgment and code survival
measure different things and must stay separate.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

BINS = [(0.0, 0.5), (0.5, 0.7), (0.7, 0.85), (0.85, 0.95), (0.95, 1.0001)]
MIN_N_PROFILE = 10


def brier(ps: list[float], ys: list[int]) -> float:
    return sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ps)


def skill_score(ps: list[float], ys: list[int]) -> float | None:
    """Brier skill score against always predicting the observed base rate.

    0 means "no better than the base rate", 1 is perfect, negative is worse
    than not trying. Saying 0.99 on things that always succeed earns nothing.
    """
    base = sum(ys) / len(ys)
    ref = base * (1 - base)
    if ref == 0:
        return None
    return 1 - brier(ps, ys) / ref


def auroc(ps: list[float], ys: list[int]) -> float | None:
    """Probability that a random success got a higher stated p than a random failure."""
    pos = [p for p, y in zip(ps, ys) if y == 1]
    neg = [p for p, y in zip(ps, ys) if y == 0]
    if not pos or not neg:
        return None
    wins = 0.0
    for a in pos:
        for b in neg:
            wins += 1.0 if a > b else 0.5 if a == b else 0.0
    return wins / (len(pos) * len(neg))


def calibration_bins(ps: list[float], ys: list[int]) -> list[dict]:
    out = []
    for lo, hi in BINS:
        idx = [i for i, p in enumerate(ps) if lo <= p < hi]
        if idx:
            out.append({
                "range": f"{lo:.2f}-{min(hi, 1):.2f}",
                "n": len(idx),
                "stated": sum(ps[i] for i in idx) / len(idx),
                "observed": sum(ys[i] for i in idx) / len(idx),
            })
    return out


def summarize(ps: list[float], ys: list[int]) -> dict:
    n = len(ps)
    if n == 0:
        return {"n": 0}
    return {
        "n": n,
        "stated": sum(ps) / n,
        "observed": sum(ys) / n,
        "brier": brier(ps, ys),
        "skill": skill_score(ps, ys),
        "auroc": auroc(ps, ys),
        "bins": calibration_bins(ps, ys),
    }


# ------------------------------------------------------------- data views

def signals(rows: Iterable[dict], survival_threshold: float = 0.8) -> dict[str, list[tuple]]:
    """Group resolved predictions by signal type -> [(category, p, outcome)]."""
    out: dict[str, list[tuple]] = defaultdict(list)
    for r in rows:
        if r["status"] in ("won", "lost") and r["outcome"] is not None:
            if r["kind"] == "task":
                signal = "judgment"
            elif r["kind"] == "behavior":
                signal = "behavior-deferred" if r["deferred"] else "behavior-check"
            elif r["kind"] == "delegation":
                signal = "delegation"
            else:
                signal = "command-sampled" if r["sampled"] else "command"
            out[signal].append((r["category"], r["p"], int(r["outcome"])))
        if r["kind"] == "task" and r.get("survival_rate") is not None:
            kept = int(r["survival_rate"] >= survival_threshold)
            out["survival"].append((r["category"], r["p"], kept))
    return out


SIGNAL_ORDER = ["judgment", "behavior-check", "behavior-deferred", "survival", "command", "command-sampled",
                "delegation"]
SIGNAL_TITLES = {
    "judgment": "Your judgment (task accepted without corrections)",
    "behavior-check": "Behaviour verified by a check",
    "behavior-deferred": "Behaviour verified elsewhere (e.g. on a server)",
    "survival": "Code survival (lines still intact after the survival window)",
    "command": "Critical commands (build, test, migration, deploy, lint)",
    "command-sampled": "Randomly sampled commands",
    "delegation": "Delegations (worker's result used without redo)",
}


def _fmt(x: float | None, pct: bool = True) -> str:
    if x is None:
        return "  n/a"
    return f"{x * 100:4.0f}%" if pct else f"{x:5.2f}"


def report(rows: list[dict], survival_threshold: float = 0.8, group_key: str | None = None) -> str:
    rows = [dict(r) for r in rows]
    lines: list[str] = []
    total = len(rows)
    by_status = defaultdict(int)
    for r in rows:
        by_status[r["status"]] += 1
    resolved = by_status["won"] + by_status["lost"]
    lines.append(f"delfi report: {total} bets, {resolved} resolved "
                 f"({by_status['won']} won, {by_status['lost']} lost), "
                 f"{by_status['void']} void, {by_status['expired']} expired, "
                 f"{total - resolved - by_status['void'] - by_status['expired']} open")
    if total and by_status["void"]:
        lines.append(f"void rate {by_status['void'] / total:.0%} (new requests and unclear replies are not judged)")

    groups = {"all": rows}
    if group_key == "skills":
        # A task can use several skills: it counts in each of their groups.
        groups = defaultdict(list)
        for r in rows:
            for name in (r.get("skills") or "(none)").split(","):
                groups[name].append(r)
    elif group_key == "advisor":
        groups = defaultdict(list)
        for r in rows:
            if r.get("kind") != "task":
                continue
            if not r.get("advisor_model"):
                groups["no advisor available"].append(r)
            elif r.get("advisor_calls"):
                groups["advisor consulted"].append(r)
            else:
                groups["advisor available, not consulted"].append(r)
    elif group_key == "plan":
        groups = defaultdict(list)
        for r in rows:
            if r.get("kind") == "task":
                groups[f"planned by {r['planned_by']}" if r.get("planned_by") else "no plan mode"].append(r)
    elif group_key:
        groups = defaultdict(list)
        for r in rows:
            value = r.get(group_key)
            if group_key == "agent_type" and value is None:
                value = "(main agent)"
            groups[str(value)].append(r)

    for gname, grows in sorted(groups.items()):
        if group_key:
            lines.append("")
            lines.append(f"=== {group_key}: {gname} ===")
        sig = signals(grows, survival_threshold)
        for s in SIGNAL_ORDER:
            items = sig.get(s)
            if not items:
                continue
            lines.append("")
            lines.append(SIGNAL_TITLES[s])
            lines.append(f"  {'category':<26}{'n':>5}{'stated':>8}{'real':>7}{'brier':>7}{'skill':>7}{'auroc':>7}")
            by_cat = defaultdict(list)
            for cat, p, y in items:
                by_cat[cat].append((p, y))
            by_cat["ALL"] = [(p, y) for _, p, y in items]
            for cat in sorted(by_cat, key=lambda c: (c == "ALL", c)):
                ps = [p for p, _ in by_cat[cat]]
                ys = [y for _, y in by_cat[cat]]
                m = summarize(ps, ys)
                lines.append(f"  {cat:<26}{m['n']:>5}{_fmt(m['stated']):>8}{_fmt(m['observed']):>7}"
                             f"{_fmt(m['brier'], False):>7}{_fmt(m['skill'], False):>7}{_fmt(m['auroc'], False):>7}")
            allm = summarize([p for _, p, _ in items], [y for _, _, y in items])
            if allm["n"] >= 5:
                bins = "  ".join(f"{b['range']}: said {b['stated']:.0%}, got {b['observed']:.0%} (n={b['n']})"
                                 for b in allm["bins"])
                lines.append(f"  calibration  {bins}")
    if resolved < 30:
        lines.append("")
        lines.append(f"Note: {resolved} resolved bets. Calibration needs ~100 per confidence band to be reliable.")
    return "\n".join(lines)


_ADVICE = {
    ("judgment", "over"): "the user often asks for corrections here: restate the requirement or ask one "
                          "clarifying question before starting, and double-check details such as formats.",
    ("behavior-check", "over"): "verify behaviour against real data before saying the work is done.",
    ("behavior-deferred", "over"): "work verified elsewhere often fails: list what could break in that "
                                   "environment and say so before handing it over.",
    ("survival", "over"): "your code here is often rewritten soon after: keep changes smaller and closer to "
                          "existing conventions.",
    ("command", "over"): "run it rather than assume it will pass, and check prerequisites first.",
    ("command-sampled", "over"): "your expectations about ordinary commands are often wrong: check before relying "
                                 "on their output.",
    ("delegation", "over"): "your workers' results are often redone here: give them more context, or choose a "
                            "stronger model for this kind of delegation.",
}


def profile(rows: list[dict], survival_threshold: float = 0.8) -> str:
    """Plain-language calibration profile injected at session start (feedback phase)."""
    sig = signals([dict(r) for r in rows], survival_threshold)
    statements = []
    for s in SIGNAL_ORDER:
        by_cat = defaultdict(list)
        for cat, p, y in sig.get(s, []):
            by_cat[cat].append((p, y))
        for cat, items in sorted(by_cat.items()):
            if len(items) < MIN_N_PROFILE:
                continue
            stated = sum(p for p, _ in items) / len(items)
            real = sum(y for _, y in items) / len(items)
            gap = stated - real
            if abs(gap) < 0.10:
                statements.append(f"- {s} / {cat}: you state {stated:.0%}, reality {real:.0%} "
                                  f"(n={len(items)}). Well calibrated: trust your estimate here.")
            elif gap > 0:
                advice = _ADVICE.get((s, "over"), "be more careful here.")
                statements.append(f"- {s} / {cat}: you state {stated:.0%}, reality {real:.0%} "
                                  f"(n={len(items)}). Overconfident: {advice}")
            else:
                statements.append(f"- {s} / {cat}: you state {stated:.0%}, reality {real:.0%} "
                                  f"(n={len(items)}). Underconfident: you can be more decisive here.")
    if not statements:
        return ""
    return "Your calibration in this project so far:\n" + "\n".join(statements)


def routing(rows: list[dict], min_n: int = 5) -> str:
    """Per kind of delegation and model: how often the result was usable, and tokens per usable result.

    The cheapest model is not the one with the fewest tokens per run: a result that has to be
    redone costs its tokens and then the redo's.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("outcome") is None:
            continue
        groups[(r["category"].split(":", 1)[-1], r.get("model") or "inherit")].append(r)
    lines = []
    for (subagent, model), items in sorted(groups.items()):
        if len(items) < min_n:
            continue
        usable = sum(int(r["outcome"]) for r in items)
        stated = sum(r["p"] for r in items) / len(items)
        tokens = [r["total_tokens"] for r in items if r.get("total_tokens")]
        cost = ""
        if tokens and usable:
            cost = f", ~{sum(tokens) / usable / 1000:.0f}k tokens per usable result"
        lines.append(f"- {subagent} on {model}: usable {usable}/{len(items)} ({usable / len(items):.0%}), "
                     f"you stated {stated:.0%}{cost}")
    if not lines:
        return ""
    return ("Delegations in this project so far (choose the worker's model with this in mind; "
            "a result that must be redone costs twice):\n" + "\n".join(lines))
