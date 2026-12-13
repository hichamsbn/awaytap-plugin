# Awaytap for Claude Code

Approve, deny or stop Claude Code from your Apple Watch or iPhone when you're away from your Mac. Claude Code keeps working in your terminal. When it stops to ask for a permission, you answer from your wrist, on any network.

## What this plugin does

- **Every Claude Code session reaches your wrist.** You no longer need `awaytap claude`: a session started in a terminal, in VS Code or in the Claude desktop app shows up in Awaytap, with its project and state, as soon as it does something.
  - When it asks for a permission and you haven't touched the Mac for 30 seconds, the request waits for your Apple Watch or iPhone. Touch the Mac and the question appears on screen as usual.
  - From the wrist you can approve or deny that request. Dictating text and stopping a session that is working still need a session started with `awaytap claude`.
  - Sessions started with `awaytap claude` keep working exactly as before.
- **`/awaytap:away`** tells Awaytap you're leaving. Until you type your next prompt, every permission request waits for your wrist, even if the Mac is touched. When you're back, that first prompt gets a one-line summary of what happened meanwhile: what you approved or denied from the wrist, and what Autopilot rules approved. The summary is built on the Mac from the local log.
- **Keeps Awaytap up to date.** Each time Claude Code starts, the plugin compares its own version with the Awaytap install on your Mac (`~/.awaytap/app`). If the plugin is newer, it updates that install in the background. The previous version is kept: `awaytap update --rollback` brings it back.
- **`/awaytap:setup`** installs Awaytap or checks the install, then explains how to link your account.
- **`/awaytap:status`** shows the version, the account link, the last sync and the running sessions.

The plugin needs Awaytap installed on the Mac. Install it with `/awaytap:setup`, or in a terminal:

```bash
curl -fsSL https://awaytap.com/install.sh | sh
```

## Requirements

- macOS 13 or later
- Apple's Command Line Tools
- An Awaytap account, only for the Apple Watch and iPhone features that work on any network

## Privacy

The plugin itself sends nothing. When your Mac is linked to an account, Awaytap syncs session metadata (project name or an alias, times, model and token counts) to your account. Code, prompts and file contents never leave the Mac. Details: https://awaytap.com/privacy.html

## Support

https://awaytap.com · security reports: https://awaytap.com/.well-known/security.txt
