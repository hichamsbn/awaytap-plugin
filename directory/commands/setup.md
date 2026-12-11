---
description: Set up Awaytap to approve Claude Code from your Apple Watch or iPhone
---
Help the user set up Awaytap, following the awaytap skill.

1. Ask whether Awaytap is already installed. If they're not sure, suggest they run `awaytap doctor` in their terminal and share the output.
2. If it isn't installed, send them to https://awaytap.com/install.html. Summarize what the installer does: it installs into their home folder, needs no administrator password, and verifies the download's checksum.
3. For use away from home, they link the Mac with `awaytap link` and set up the Shortcuts with `awaytap watch --shortcuts`.
4. From then on, they start Claude Code with `awaytap claude` instead of `claude`.
