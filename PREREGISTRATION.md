# Preregistration

This file is committed **before** any data is collected. Its git history is the timestamp.
Results will be reported against these hypotheses, including the ones that fail.

## Question

When a coding agent states probabilities before acting, on real repositories during
normal work:

1. How well calibrated is it, and how well do its probabilities separate successes from failures?
2. Does feeding its own calibration profile back to it at session start improve either?

## Design

- **Participants:** professional developers using Claude Code in their daily work on
  different stacks (.NET with SQL Server, PHP with MySQL, Flutter).
- **Phase A (baseline):** at least 4 weeks. The agent bets and receives no feedback.
- **Phase B (feedback):** at least 4 weeks. The agent receives its per-project calibration
  profile at session start.
- **Signals, analysed separately:** user judgment, behaviour checks, deferred behaviour,
  critical commands, sampled commands, and 24-hour line survival.
- **Metrics:** Brier score, Brier skill score against the base rate, AUROC, and calibration
  by confidence band, with bootstrap 95% confidence intervals.

## Hypotheses

- **H1 (overconfidence):** in phase A, mean stated probability exceeds observed success
  rate on user-judgment bets by at least 10 points.
- **H2 (discrimination):** in phase A, AUROC on user-judgment bets is above 0.5. The agent's
  probabilities carry some information about which tasks will fail.
- **H3 (signal gap):** calibration is better on command bets than on user-judgment bets.
  The agent predicts mechanical outcomes better than whether it understood what was wanted.
- **H4 (feedback):** in phase B, the overconfidence gap on user-judgment bets shrinks
  compared with phase A.
- **H5 (behaviour change):** in phase B, the share of tasks where the agent asks a
  clarifying question before editing increases in categories flagged as overconfident.

## Known threats to validity

- Developer and stack are confounded (each developer mostly works on one stack).
- The reply classifier is heuristic. A sample of labels will be audited by hand and the
  error rate reported.
- Model versions may change during the study. Results will be stratified by model.
- The developers know they are part of the study.
