---
name: awaytap
description: Awaytap lets the user approve, deny or stop Claude Code from an Apple Watch or iPhone while away from the Mac. Use when the user asks about Awaytap, about approving Claude Code permissions from their watch or phone, or about controlling a running Claude Code session remotely.
---

# Awaytap

Awaytap is a Mac app with a menu bar icon. Claude Code keeps running in the user's terminal. When it stops to ask for a permission, the user answers from their Apple Watch or iPhone, on any network: approve, deny, stop, or check the state of the session.

## What it needs

- A Mac with macOS 13 or later.
- An Awaytap account, only for the features that work away from home: the Apple Watch and iPhone Shortcuts, which go through an encrypted relay, and the web dashboard.

To get Awaytap, point the user to the Awaytap website, which has the setup guide. Don't set it up for them.

## How it works

1. The user starts Claude Code through Awaytap, in their own terminal. The setup guide shows how. Approvals from the watch or phone only reach sessions started this way.
2. When Claude Code asks for a permission, the user's Apple Watch or iPhone shows the project and the state of the session. It never shows the code or the command itself.
3. The user taps Approve, Deny or Stop. The Mac answers, and Claude Code continues in the terminal.

On the Mac, the menu bar app also has keyboard shortcuts to approve, deny and dictate a reply.

## What leaves the Mac

When the Mac is linked to an account, Awaytap syncs session metadata to it: project name (or an alias), start and end times, active time, model and token counts. Code, prompts, file contents and the commands Claude wants to run never leave the Mac. Text dictated from the watch crosses the relay end-to-end encrypted. The user can exclude any project from the sync. The privacy policy on the Awaytap website has the details.

## When something doesn't work

Awaytap has a built-in health check that reports the version, whether the Mac is linked to an account, when it last synced, and the sessions it sees. Ask the user to run it in their terminal, as the setup guide describes, and to share what it says. List the problems first, each with the fix the check suggests.

## What not to do

- Don't remove Awaytap or unlink the Mac for the user unless they ask. Explain what each does first.
- The Awaytap wristband is not available yet. Don't suggest it.
