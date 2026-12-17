---
description: Focus session: your wrist stays quiet for N minutes, then you get a short summary
argument-hint: 25m | 50m | 1h30 | off  (nothing shows the state)
allowed-tools: Bash(sh:*)
---
Arguments: $ARGUMENTS

Run Awaytap's focus command for this request:
- no argument: `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" focus`
- a duration such as `25m`, `50m` or `1h30`: `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" focus <duration>`
- `off`: `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" focus off`

Then tell the user in two short sentences what Awaytap answered. While a focus session runs, a permission request only buzzes the wrist after the escalation delay, and a summary (minutes, tokens spent, what waits for them) comes at the end. If they ask for more, `awaytap quiet calendar on` stays quiet during meetings and `awaytap quiet health on` during a Sleep or Workout Focus (`awaytap quiet modes add awaytap` adds any other Focus, and `awaytap quiet guide` shows how to create an "Awaytap" Focus on the iPhone). If Awaytap could not run, point to `/awaytap:setup`. Do nothing else in this turn.
