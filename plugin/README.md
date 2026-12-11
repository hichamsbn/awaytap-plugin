# Awaytap for Claude Code

Approve, deny or stop Claude Code from your Apple Watch or iPhone when you're away from your Mac. Claude Code keeps working in your terminal. When it stops to ask for a permission, you answer from your wrist, on any network.

## What this plugin does

- **Keeps Awaytap up to date.** Each time Claude Code starts, the plugin compares its own version with the Awaytap install on your Mac (`~/.awaytap/app`).
  - If the plugin is newer, it updates that install in the background.
  - The previous version is kept: `awaytap update --rollback` brings it back.
  - It prints nothing and adds nothing to Claude's context.
- **`/awaytap:setup`** installs Awaytap or checks the install, then explains how to link your account.
- **`/awaytap:status`** shows the version, the account link, the last sync and the running sessions.
- **The `awaytap` command** is available to Claude while the plugin is enabled.

The plugin needs Awaytap installed on the Mac. Install it with `/awaytap:setup`, or in a terminal:

```bash
curl -fsSL https://awaytap.com/install.sh | sh
```

Then start Claude Code with `awaytap claude` instead of `claude`. Approvals from the wrist work in sessions started this way.

## Requirements

- macOS 13 or later
- Apple's Command Line Tools
- An Awaytap account, only for the Apple Watch and iPhone features that work on any network

## Privacy

The plugin itself sends nothing. When your Mac is linked to an account, Awaytap syncs session metadata (project name or an alias, times, model and token counts) to your account. Code, prompts and file contents never leave the Mac. Details: https://awaytap.com/privacy.html

## Support

https://awaytap.com · security reports: https://awaytap.com/.well-known/security.txt
