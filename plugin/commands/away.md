---
description: You're leaving the Mac. Claude Code's permission requests wait for your Apple Watch or iPhone until you're back
allowed-tools: Bash(sh:*)
---
!`sh "${CLAUDE_PLUGIN_ROOT}/bin/awaytap" away`

Above is what Awaytap answered. Tell the user in two or three short sentences:
- that away mode is on, and which sessions Awaytap is watching, if it lists any;
- that permission requests will now wait for their Apple Watch or iPhone instead of the screen;
- that typing their next prompt ends away mode, and that you'll then sum up what happened meanwhile.

If Awaytap could not run (command not found, or an error), say so plainly and point to `/awaytap:setup`. Do nothing else in this turn.
