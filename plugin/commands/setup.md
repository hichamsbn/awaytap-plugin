---
description: Install Awaytap on this Mac, or check the install, and link it to your account
---
Help the user set up Awaytap. Awaytap lets them approve, deny or stop a coding agent from an Apple Watch or iPhone when they're away from the Mac.

1. Run `awaytap doctor`.
2. If `~/.awaytap/app` doesn't exist, Awaytap isn't installed yet:
   - show what the installer would do: `curl -fsSL https://awaytap.com/install.sh | sh -s -- --dry-run`;
   - ask the user before running the real install, `curl -fsSL https://awaytap.com/install.sh | sh`.
   It installs into `~/.awaytap` without sudo and verifies the download's checksum. From then on, this plugin keeps that install at the plugin's version each time Claude Code starts.
3. If the Mac isn't linked to an account and the user wants the anywhere features (Apple Watch and iPhone Shortcuts on any network, the dashboard), tell them to run `awaytap link` in their own terminal. It opens the browser for a one-click sign-in.
4. To use Awaytap, they start Claude Code with `awaytap claude` instead of `claude`. Approvals from the wrist only work in sessions started that way.

Never run `awaytap uninstall` or `awaytap unlink` unless the user asks.
