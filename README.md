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

The judge is a separate model call with every hook disabled, so the agent never judges its
own bet. A keyword label is stored next to every verdict, so the error rate of the naive
method can be measured.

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

## Commands

For people:

| Command | What it does |
|---|---|
| `/delfi:report` | Calibration report for this project |
| `/delfi:profile [--full]` | What delfi has learned about Claude here. `--full` shows exactly what Claude receives at session start |
| `/delfi:status` | Whether delfi is on, its phase, and bet counts |
| `/delfi:bets [id]` | List bets, or one in detail with the request, the reply and the judge's reason. `--disagree` shows where the judge overruled the keywords, and `--sample 20` gives a random audit sample |
| `/delfi:void [id]` | Void a bet that was judged wrongly (default: the last one) |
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

- Adapters for other agents whose hooks allow enforcement
- A public, opt-in dataset of calibration in the wild

## License

MIT
