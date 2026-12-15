# Changelog

## 0.3.1

Subagents and `opusplan`.

- **Delegation bets.** Before each delegation to a subagent, Claude bets that it will be able to use the
  worker's result. The bet is lost if the worker fails or the same work is delegated again (redone, or
  re-routed to another model). Otherwise it follows the user's verdict on the task, and delegations outside
  a task count as used if they are not redone by the end of the next turn. Parallel delegations pair with
  their bets in order, or by `#id` in the Agent call's description.
- **Routing advice**, in the `feedback` phase only: per subagent and model, how often the result was usable
  and the tokens per usable result, shown at session start and when Claude delegates.
- `delfi delegations` now shows usable rate, stated probability and tokens per usable result.
- **Plan mode.** Task bets record the model that planned the work (for example Opus with `opusplan`).
  `delfi report --by plan`.
- New report signal: delegations. Exports include `planned_by`; custom subagent names become
  `delegation:custom`.
- Settings: `delegation_bets` (default `true`) and `routing_min_n` (default 5).

## 0.3.0

delfi and the [advisor](https://code.claude.com/docs/en/advisor) (`/advisor opus`, the `advisorModel`
setting or `claude --advisor opus`).

- Every task bet records whether an advisor was available and how many times Claude consulted it during
  that work. The advisor is a server tool and never passes through the hooks, so delfi counts the
  consultations in the session transcript.
- `delfi report --by advisor` compares work where the advisor was consulted, work where it was available
  but not consulted, and work without one.
- Calibrated escalation, in the `feedback` phase only. When Claude states a task or behaviour probability
  below `advisor_threshold` (default 70%), delfi tells it to consult the advisor. With enough data it also
  reports how often its low-confidence bets came true in this project. Nothing is suggested during the
  baseline. Settings: `advisor_escalation` (`feedback`, `always`, `never`) and `advisor_threshold` in
  `~/.delfi/config.json`.
- `/delfi:status` shows the advisor in use and whether escalation hints are on.
- `delfi bets <id>` shows the advisor and the number of consultations.
- Exports include `advisor_model` and `advisor_calls`.
- README: how to keep delfi updated.

## 0.2.3

Calibration has a context: every bet records what produced it.

- The model that made the bet, following switches in the middle of a session (`/model`, fallbacks,
  `opusplan`), and the effort level (`low` … `max`).
- Who made it: the main agent, or a subagent and its type.
- Delegations to subagents: what was delegated, the model the coordinator asked for, the model that ran,
  tokens and time. New command: `delfi delegations`.
- The skills and MCP servers used during each task.
- `delfi report --by model|effort|agent_type|skills`.
- Exports stay sanitized: custom subagent names become `custom`, and skills are only counted.

## 0.2.2

- Expected-failure command bets: `delfi bet command 0.8 "..." --expect-fail` for a command that should
  fail, such as a test written before the fix. They are reported separately.
- A command chained with `;`, `|` or `||` is refused when a bet is attached to it, because the exit code
  would belong to the last command. Wrappers like `cmd /c` and `bash -c` are looked through.
- When a command's result event is lost, the bet is settled from the session transcript.

## 0.2.0 and 0.2.1

- An independent judge (a separate model with delfi disabled) reads your replies. One call covers every
  piece of work awaiting a verdict in the project. Your verdict can come later or in another session,
  a new request voids the bet instead of losing it, and when the judge can't tell which work you mean,
  delfi asks you.
- `/delfi:bets`, `/delfi:doctor` and `/delfi:profile --full`.
- One task bet per piece of work, kept open across messages sent while Claude is working.
- Windows: PowerShell commands are covered, and the agent gets the launcher's full path.
- macOS: symlinked project paths are resolved.

## 0.1.0

First release: task, command and behaviour bets, line survival, calibration report, baseline and
feedback phases, sanitized export and merge.
