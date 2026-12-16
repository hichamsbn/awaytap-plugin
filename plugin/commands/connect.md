---
description: Connect Claude Code to Awaytap, and choose which Claude and Codex accounts on this Mac it follows
---
Connect this Mac's Claude Code to the user's Awaytap account.

1. Run `"${CLAUDE_PLUGIN_ROOT}/bin/awaytap" connect --client claude_code` with a 10-minute timeout (600000 ms). Do not run it in the background: it waits for the user's answer.
2. While it waits, tell the user in one or two lines:
   - their browser is open on Awaytap, which asks "Connect Claude Code to Awaytap?";
   - they sign in if asked, check that the code on the page matches the one shown here, tick the Claude and Codex accounts to connect, then click "Yes, connect".
   If the command says it couldn't open the browser, give them the link it printed.
3. When it finishes, report which accounts are connected, as the command printed them. If it says the connection was declined or the code expired, say so; nothing changed.

If `awaytap` isn't installed (`${CLAUDE_PLUGIN_ROOT}/bin/awaytap` fails because `~/.awaytap/app` is missing), follow /awaytap:setup first.
Never run `awaytap unlink` or `awaytap uninstall` unless the user asks.
