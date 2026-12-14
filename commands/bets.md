---
description: List delfi bets, or show one in detail (e.g. /delfi:bets 12, /delfi:bets --disagree)
argument-hint: "[id] [--kind task|command|behavior] [--status won|lost|void] [--disagree] [--sample N]"
allowed-tools: Bash
---

Run `"${CLAUDE_PLUGIN_ROOT}/bin/delfi" bets $ARGUMENTS` with the Bash tool (not PowerShell) and show its output to the user verbatim, in a code block. Do not add commentary unless the output reports an error.
