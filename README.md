# delfi

**Know thyself, for AI agents.**

At Delphi, the oracle made predictions and the temple entrance said *know thyself*.
delfi does both for coding agents. Before it acts, Claude states how confident it is.
Reality settles every prediction automatically. Over time you get an honest picture of
where Claude's confidence holds and where it doesn't, on **your** codebase.

```
── delfi ──
#13 command   solution builds  (85%) ✗ lost
#14 command   builds after the Nullable fix  (90%) ✓ won
#15 behavior  filter for 12/01 returns the same 14 rows as a direct SELECT  (85%) ✓ won
#12 task      date filter on the appointments list  (judgment pending, probability hidden)
```

**New in 0.3:** delfi works with the ways Claude Code combines a strong model with lighter ones:
the [advisor](#delfi-and-the-advisor) (`/advisor`), [subagents](#delfi-and-subagents) running on cheaper
models, and [`opusplan`](#delfi-and-opusplan). It measures whether the strong model is used where Claude's
own confidence is low, whether each delegation was worth it, and what a usable result costs per model.
Since 0.2.3 every bet also records the model, the effort level, the subagent and the skills behind it.
See the [changelog](CHANGELOG.md).

## Why

Every team that uses a coding agent makes the same decision many times a day: *can I trust
this, or do I need to check it?* Today the answer is a feeling.

Research keeps finding that agents are overconfident. In one study, agents that succeeded
22% of the time predicted 77% success
([Agentic Uncertainty Reveals Agentic Overconfidence](https://arxiv.org/abs/2602.06948)).
Those numbers come from benchmarks. Nobody measures calibration on real repositories, in
daily work, with a loop that feeds the result back to the agent. delfi does.

A calibrated agent is worth more than one that is right more often. If an agent is right 80%
of the time and you can't tell which 20% is wrong, you have to review everything. If it is
right 80% of the time and tells you which outputs are doubtful, you review only those.

## How it works

delfi is a Claude Code plugin. Hooks decide **when** Claude must bet, so Claude can't skip
the uncomfortable bets. Claude only states the probability.

| Bet | When it is required | How it is settled |
|---|---|---|
| **task** | Before the first file edit for a request | Your verdict, whenever you give it: right after, or later after testing on a server, even in another session. An independent judge decides which work each of your messages is about, and asks you when it can't tell |
| **command** | Before build, test, migration, deploy and lint commands, plus a random sample of other commands | The command's exit code. `p` is the probability that it succeeds. With `--expect-fail`, the bet is that it fails (for example a test written before the fix), and it is reported separately |
| **delegation** | Before each delegation to a subagent | Whether Claude could use the worker's result: lost if the worker fails or the same work is delegated again; otherwise it follows your verdict on the task it was part of |
| **behavior** | Before Claude says "done" after changing files | A check that must exit non-zero if the claim is false, ideally comparing two independent paths. Or `--deferred`, which waits for your verdict when the behaviour can only be verified elsewhere, such as on a server |

Line survival adds a fourth, secondary signal. delfi fingerprints the lines Claude wrote. After
24 hours it measures how many are still intact, with no git required. Line endings,
indentation and path case are normalised, so Windows and macOS give the same results.

### How your verdicts are judged

Real work isn't sequential. You may ask for A, then B, test A on a server an hour later
and say *"A is fine"* while B is still untested. So a bet waits for **your** verdict on
**that** work for up to 7 days, across turns and sessions.

For every bet still waiting, an independent judge reads your original request and what the agent
said it delivered, together with your message. It reads all open work in one call, so a single
message such as *"everything done today is fine"* can settle several bets at once. For each
bet it then decides:

| Verdict | Effect |
|---|---|
| accepted | won |
| correction | lost |
| change of requirements | void: changing your mind is not the agent's mistake |
| not about this work | the bet keeps waiting |
| ambiguous | the bet keeps waiting, and delfi asks you which work you meant |

The question is always the same: did you accept the work **without asking for any change**? So:

- *"ok, all fine except the logout button, it belongs in settings"* is a **correction**: you approved,
  but not the work as it was delivered. So is pointing out something the request implied and the agent
  left out.
- Changing something you yourself had specified, or asking for something the request did not cover
  (*"now add spinners everywhere"*), is a **change of requirements**. The test: would a careful engineer,
  given only your request, have been expected to do it?
- *"go on"*, *"next step"*, *"restart the server"*, and *"done"* after the agent gave you steps to carry
  out are **not verdicts**. The bet keeps waiting for one.
- *"everything done today is fine"* settles every piece of work it covers, all in the same way.
- A complaint counts only against the work that caused the problem. A commit or a push is not lost
  because the code it carried was wrong: that code has its own bet.

The judge is a separate model call with every hook disabled, so the agent never judges its
own bet. A keyword label is stored next to every verdict, so the error rate of the naive
method can be measured.

**Auditing the judge.** `delfi bets --kind task --sample 20` shows 20 random verdicts with your request,
the delivered work, your reply and the judge's reason. If the judge's rules change, `delfi rejudge --all
--force --dry-run` shows which past verdicts would change, and the same command without `--dry-run`
applies the changes. `--model` picks the judge model for that run. The live judge uses Sonnet by default: on 65 real verdicts,
Haiku was unstable on the distinctions above (it contradicted itself on a change of format), while Sonnet got
them right. To use a cheaper model, set `judge_model_cli` (e.g. `haiku`) or `judge_model_api` in
`~/.delfi/config.json`. A past verdict that turns out not to be a verdict becomes void, because no other
verdict will come for that work.

### Calibration has a context

Calibration belongs to a model, at an effort level, with certain tools. It doesn't belong to "the agent"
in general. Every bet records:

- **the model** that made it, following model switches in the middle of a session (`/model`, fallbacks,
  `opusplan`);
- **the effort level** (`low` … `max`);
- **who made it**: the main agent, or a subagent and its type. For subagents, delfi also records what was
  delegated, which model the coordinator asked for, which one really ran, and its tokens and time
  (`delfi delegations`);
- **the skills and MCP servers** used during the task. An infographic made with a dedicated skill is not
  the same task as one made without it.

`delfi report --by model|effort|agent_type|skills` separates the results along each of these.

### delfi and the advisor

With the [advisor](https://code.claude.com/docs/en/advisor) on (`/advisor opus`), a cheaper main model
consults a stronger one at the moments it chooses. Claude decides when, and nothing tells it whether those
were the right moments. delfi measures this:

- every task bet records whether an advisor was available and **how many times it was consulted** during
  that work (delfi reads the consultations from the session transcript, because the advisor is a server
  tool and never passes through the hooks);
- `delfi report --by advisor` compares the work done with the advisor consulted, available but not
  consulted, and without an advisor. The question it answers is not whether the advisor helps on average.
  It asks whether the model consults it **when its own confidence is low**, and whether those tasks then
  close as often as the confident ones.

In the `feedback` phase, delfi turns this into **calibrated escalation**. When the agent states a task p,
or a behaviour p, below `advisor_threshold` (default 70%), it is told to consult the advisor before
committing to an approach or before declaring the work done. Once there is enough data, it is also told
how often its low-confidence bets came true in this project. The agent's own calibrated confidence then
decides when the expensive model is worth paying for. During the `baseline` phase nothing is suggested:
first we measure when the agent consults the advisor on its own.

| setting (`~/.delfi/config.json`) | default | meaning |
|---|---|---|
| `advisor_escalation` | `feedback` | `feedback`: hints only in the feedback phase; `always`; `never` |
| `advisor_threshold` | `0.7` | stated p below which consulting the advisor is suggested |

### delfi and subagents

A coordinator that hands simpler work to subagents on cheaper models (`model: haiku` on the Agent call, or
in the subagent's definition) chooses the model by feel, and nobody checks the choice afterwards. delfi
turns each delegation into a bet:

```
delfi bet delegation 0.7 "unit tests for CalendarService.GetSlots"
```

`p` is the probability that Claude can use the worker's result as it is. The bet is settled without
asking Claude:

- **lost** if the worker fails, or if the same work is delegated again (to the same model: *redone*;
  to another one: *re-routed to sonnet*);
- otherwise it follows **your verdict** on the task the work belonged to;
- delegations outside any task (searches, reviews) count as used if they are not redone by the end of
  the next turn.

`delfi delegations` shows, per subagent and model, the runs, tokens, time, how often the result was
usable, and the **tokens per usable result**. That last figure is the one that matters: Haiku is cheaper
per run, but a result that has to be redone costs its own tokens plus the redo's.

In the `feedback` phase, Claude sees these numbers at session start, when it places a delegation bet, and
when it tries to delegate without one. Then it chooses the worker's model knowing, for example, that in
this project Haiku delivers usable tests 50% of the time and Sonnet 90%.

| setting | default | meaning |
|---|---|---|
| `delegation_bets` | `true` | require a bet before each delegation |
| `routing_min_n` | `5` | settled delegations per subagent and model before they are shown to Claude |

### delfi and opusplan

With `/model opusplan`, Opus plans in plan mode and Sonnet carries out the plan. The work is done by
Sonnet, so its bets carry Sonnet as their model. delfi also records **who planned it**: when the work
started from plan mode, its task bet carries the model that was planning. `delfi report --by plan`
compares work planned by Opus with work done without plan mode, which tells you whether the plan was
worth its cost in your project.

### Design principles

- **Claude never chooses when to bet.** Hooks block the tool call until a bet exists, and they
  randomly sample ordinary commands too.
- **Claude never decides the outcome.** Exit codes, your replies and file contents decide.
- **Certainty earns nothing.** Scores are relative to the base rate (Brier skill score), and
  discrimination is measured separately (AUROC).
- **Signals stay separate.** Exit codes, behaviour checks, your judgment and survival measure
  different things, so the report never blends them into one number.
- **The judge is not told the prediction.** The probability on a task bet stays hidden until you
  have replied, so Claude's confidence can't sway your verdict.
- **A change of requirements is not a mistake.** If your reply is a new request, the bet is void,
  like a bet on a cancelled match.
- **delfi fails open.** Any internal error is logged to `~/.delfi/errors.log` and your session
  continues as if delfi were not there.

## Install

Requirements: Claude Code, Python 3.10 or newer, and on Windows Git Bash (which Claude Code
uses for its shell). There are no Python dependencies.

```
/plugin marketplace add xale76/delfi
/plugin install delfi@delfi
```

Then start a new session. That's all. Keep working as you normally do.

### Updating

Claude Code updates plugins on its own only for Anthropic's official marketplaces. For delfi,
auto-update is **off** until you turn it on. Turn it on once:

1. In Claude Code, run `/plugin` and open the **Marketplaces** tab.
2. Select `delfi` and turn on auto-update.

From then on, each new session downloads new versions and shows
`Plugin updated: delfi · Run /reload-plugins to apply`. Run `/reload-plugins`, or just start a new session.

To update by hand instead:

```
claude plugin update delfi@delfi
```

Run it in your shell (PowerShell, Terminal), or in Claude Code use `/plugin` → **Installed** → delfi →
**Update now**. Then start a new session, so that Claude receives the new instructions.

Your data is kept. Bets live in `~/.delfi/delfi.db`, outside the plugin, and new versions add their
columns to it automatically. `/delfi:status` shows the version you are running. What changed in each
version is in the [changelog](CHANGELOG.md).

## Commands

For people:

| Command | What it does |
|---|---|
| `/delfi:report [--by ...]` | Calibration report for this project. `--by model`, `effort`, `agent_type`, `skills`, `advisor`, `plan`, `category`, `kind` or `phase` splits it; `--all` covers every project |
| `/delfi:profile [--full]` | What delfi has learned about Claude here. `--full` shows exactly what Claude receives at session start |
| `/delfi:status` | Version, whether delfi is on, its phase, the judge, the advisor in use, and bet counts |
| `/delfi:bets [id]` | List bets, or one in detail with the request, the reply and the judge's reason. `--disagree` shows where the judge overruled the keywords, and `--sample 20` gives a random audit sample |
| `/delfi:void [id]` | Void a bet that was judged wrongly (default: the last one) |
| `delfi delegations` | Delegations per subagent and model: runs, tokens, time, how often the result was usable, tokens per usable result |
| `/delfi:doctor` | Checks the independent judge end to end on this machine and shows its raw output. Every judge call is also logged to `~/.delfi/judge.log` |
| `/delfi:off`, `/delfi:on` | Switch delfi off or on for this project |

For the agent: `delfi bet`, `delfi settle`, `delfi summary`. The agent is given the launcher's
full path at session start, because the plugin's `bin/` folder is not on its PATH in every
Claude Code environment. For experiments: `delfi phase`, `delfi export`, `delfi merge`.

## An experiment, not just a tool

delfi runs in two phases:

1. **baseline** (default): Claude bets but receives no feedback. This measures its natural
   calibration.
2. **feedback** (`delfi phase feedback`): at session start Claude receives its own calibration
   profile for the project. For example: *"on dotnet builds you state 86%, reality 61%:
   run it rather than assume it will pass."*

Comparing the two phases answers the question that matters: **does telling an agent how
calibrated it is change its behaviour?** See [PREREGISTRATION.md](PREREGISTRATION.md) for the
hypotheses, written down before any data.

### Sharing data across a team

Data stays on each machine (`~/.delfi/delfi.db`). To pool results:

```
delfi export --dry-run       # shows exactly what would leave your machine
delfi export -o alice.jsonl  # sanitized records only
delfi merge *.jsonl --by dev # combined report
```

Exports contain no code, file names, commands, claims or replies. They contain probabilities,
outcomes, generic categories (such as `build:dotnet`), a pseudonymous developer id, a salted
repository hash and the ISO week.

## Limitations

These are known, and listed so you can judge the data:

- **The judge is a model, and models make mistakes.** Every decision is stored with its reason
  (`/delfi:bets <id>`) and every call is logged to `~/.delfi/judge.log`. A wrong verdict can be
  voided with `/delfi:void` or corrected with `delfi settle <id> won|lost|void`, and
  `/delfi:bets --sample 20` draws a random sample for a manual audit. The judge needs the `claude`
  CLI or an `ANTHROPIC_API_KEY`. Without either, only a keyword classifier is left: it judges
  only the latest delivered work, and only clear acceptances or corrections. Check which
  one you have with `/delfi:doctor`.
- **The probability shows in the tool call line.** The summary hides the task probability, but
  `delfi bet task 0.75 ...` is visible if you expand the tool call. For the cleanest judgment
  data, don't look.
- **Survival is a noisy proxy.** Code can be rewritten for reasons that have nothing to do with
  quality. That's why it is reported separately and never decides a bet.
- **One active session per project.** The agent's shell doesn't know its session id, so the
  CLI attaches to the most recent session for the current directory.
- **Windows needs Git Bash.** The hooks are POSIX shell scripts. Commands the agent runs
  through PowerShell are intercepted too.

## Roadmap

- Optional automatic routing: delfi sets the worker's model itself, from the cost per usable result
- Adapters for other agents whose hooks allow enforcement
- A public, opt-in dataset of calibration in the wild

## License

MIT
