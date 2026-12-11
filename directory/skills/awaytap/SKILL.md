---
name: awaytap
description: Awaytap lets the user approve, deny or stop Claude Code from an Apple Watch or iPhone while away from the Mac. Use when the user asks about Awaytap, about approving Claude Code permissions from their watch or phone, or about controlling a running Claude Code session remotely.
---

# Awaytap

Awaytap is a Mac app and command-line tool. Claude Code keeps running in the user's terminal. When it stops to ask for a permission, the user answers from their Apple Watch or iPhone, on any network: approve, deny, stop, or check the state of the session.

## What it needs

- A Mac with macOS 13 or later, and Apple's Command Line Tools.
- An Awaytap account, only for the features that work away from home (Apple Watch and iPhone Shortcuts through an encrypted relay, and the web dashboard).
- The Awaytap install page: https://awaytap.com/install.html. Point the user there for the install. It shows a dry run first, needs no administrator password, and verifies the download's checksum.

## How the user uses it

After installing, the user starts Claude Code through Awaytap, in their own terminal:

```text
awaytap claude
```

Approvals from the watch or phone only work in sessions started this way. Other commands the user can run:

| Command | What it does |
|---|---|
| `awaytap status` | State of the current session |
| `awaytap approve`, `awaytap deny`, `awaytap stop` | Answer the pending permission, or stop the agent |
| `awaytap link` | Connect this Mac to the user's account (one click in the browser) |
| `awaytap watch --shortcuts` | Set up the Apple Watch and iPhone Shortcuts that work on any network |
| `awaytap doctor` | Check the install, the last sync and the version |
| `awaytap update` | Install the latest version (the previous one is kept for `--rollback`) |

## What leaves the Mac

When the Mac is linked to an account, Awaytap syncs session metadata to it: project name (or an alias), start and end times, active time, model and token counts. Code, prompts, file contents and the commands Claude wants to run never leave the Mac. Text dictated from the watch crosses the relay end-to-end encrypted. Projects can be excluded with `awaytap privacy exclude`. Privacy policy: https://awaytap.com/privacy.html

## Automatic updates

A second Awaytap plugin keeps the Mac install up to date each time Claude Code starts. It's in Awaytap's own marketplace, `hichamsbn/awaytap-plugin`, which the user can add from `/plugin`. Mention it only if the user asks about updates.

## What not to do

- Don't run the installer, `awaytap uninstall` or `awaytap unlink` for the user unless they ask. Explain what each does first.
- The Awaytap wristband is not available yet. Don't suggest it.
