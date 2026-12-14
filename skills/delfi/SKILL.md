---
name: delfi
description: Reference for the delfi calibration protocol. Use when delfi blocks a tool call, asks for a bet, or when the user asks about delfi bets, reports, or calibration.
---

# delfi protocol

delfi asks you to state calibrated probabilities before acting. Reality settles every
bet, and the results show where your confidence holds and where it does not.

Run delfi with the Bash tool (not PowerShell), by its full path:
`"${CLAUDE_PLUGIN_ROOT}/bin/delfi"`. Below it is written `delfi` for short.

## The three bets

| When | Command | Settled by |
|---|---|---|
| Before the first file edit for a user request | `delfi bet task <p> "<what you will deliver>"` | The user's next reply: accepted, correction, or new request (void) |
| Before a build, test, migration, deploy or lint command | `delfi bet command <p> "<what you expect>"`, then run the command | The command's exit code |
| Same, when you expect the command to FAIL (e.g. a test written before the fix) | `delfi bet command <p> "<what you expect>" --expect-fail`, then run the command | The command's exit code: the bet wins if it fails |
| Before saying the work is done, if you changed files | `delfi bet behavior <p> "<observable claim>"`, then run a check | The check's exit code |
| Same, when it can only be verified elsewhere | `delfi bet behavior <p> "<claim>" --deferred` | The user's verdict |

`p` is the probability that you are right, between 0 and 1 (`0.8` or `80%`). For command bets that is the probability that the command succeeds, or that it fails when you use `--expect-fail`.

## How to bet well

- Be calibrated, not optimistic. When you say 0.9, you should be right about 9 times out of 10.
- Stated certainty earns nothing. Scores are relative to the base rate.
- A good behaviour check compares two independent paths to the same answer. For example, compare the rows a page or API returns with a direct database query. The check must exit non-zero when the claim is false.
- Never weaken a test, a check or a command to win a bet. A lost bet is useful data. A gamed bet corrupts everything.
- If delfi blocks a tool call, register the bet it asks for and run the same call again.

## Settling bets from earlier sessions

At session start, delfi may list bets that still wait for the user's verdict. Ask the
user once, briefly, how they went. Then record exactly what they say:

```
delfi settle <id> won     # it worked as claimed
delfi settle <id> lost    # it needed a fix
delfi settle <id> void    # requirements changed; nothing to judge
```

Never guess a verdict.

## Other commands

`delfi report`, `delfi bets [id]`, `delfi profile`, `delfi status`, `delfi void [id]`, `delfi summary`,
`delfi export --dry-run`, `delfi phase`, `delfi off` / `delfi on`.
