---
description: Run a saved prompt loop (Pro): the prompts you repeat, sent one after the other as each turn ends
argument-hint: <loop name> [--rounds N]  (or: new <name> "prompt 1" "prompt 2", list)
allowed-tools: Bash(sh:*)
---
Arguments: $ARGUMENTS

Run Awaytap's loop command for this request:
- no argument, or `list`: `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" loop`
- a loop name (optionally with `--rounds N`): `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" loop run <name> [--rounds N]`
- `new <name> "prompt 1" "prompt 2" …`: `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" loop new <name> …` (quote each prompt)
- `stop`: `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" loop stop`

This works from any Claude Code session, including this one: the loop starts right after this turn.

Then tell the user in two short sentences what Awaytap answered. If a loop was queued, say that its prompts go out one by one as each turn ends, starting when the current turn finishes. If it says loops are part of Awaytap Pro, say so and mention `awaytap pro trial`. If Awaytap could not run, point to `/awaytap:setup`. Do nothing else in this turn.
