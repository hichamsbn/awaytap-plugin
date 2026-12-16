---
description: Plan a loop for tonight (Pro): it runs while you sleep and you wake up to the report
argument-hint: add <loop name> --at 02:00 [--every-night]  (or: list, rm <id>)
allowed-tools: Bash(sh:*)
---
Arguments: $ARGUMENTS

Run `sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" night $ARGUMENTS` (no argument shows what is planned and the last report).

Then tell the user in two or three short sentences what Awaytap answered. When a shift was planned, add that:
- Claude Code has to stay open in this project and the Mac plugged in (Awaytap keeps it awake);
- in a session like this one, the loop begins at the end of the first turn after the planned time, so a last prompt before bed starts it; to have it start by itself at that time, Claude Code has to be started through Awaytap, which `awaytap alias on` does for good (run it once in a terminal, then open a new tab and type `claude` as usual);
- if a usage limit is reached, `awaytap claude` sessions carry on by themselves when it resets;
- the report arrives as a notification in the morning.
If it says Night shift is part of Awaytap Pro, mention `awaytap pro trial`. If Awaytap could not run, point to `/awaytap:setup`. Do nothing else in this turn.
