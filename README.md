# Awaytap plugin for Claude Code

Approve, deny or stop Claude Code from your Apple Watch or iPhone when you're away from your Mac.

```
/plugin install awaytap --marketplace hichamsbn/awaytap-plugin
```

Or from a terminal:

```bash
claude plugin marketplace add hichamsbn/awaytap-plugin
claude plugin install awaytap@awaytap
```

With the plugin, every Claude Code session reaches your wrist, even one you didn't start with `awaytap claude`: a terminal, VS Code or the desktop app. `/awaytap:away` tells Awaytap you're leaving, and your next prompt gets a short summary of what happened meanwhile. The plugin also keeps the Awaytap install on your Mac up to date, and adds `/awaytap:setup` and `/awaytap:status`. See [plugin/README.md](plugin/README.md) for details, and https://awaytap.com for the product.

To get updates automatically, turn on auto-update for this marketplace in `/plugin` › Marketplaces › awaytap. Claude Code leaves it off for third-party marketplaces.

This repository is generated from the Awaytap source on every release. Please don't open pull requests here. Report security issues as described at https://awaytap.com/.well-known/security.txt.

License: see [LICENSE](LICENSE). The source is published for review; it is not open source.
