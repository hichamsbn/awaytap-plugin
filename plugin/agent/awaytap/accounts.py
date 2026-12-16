"""Claude Code and Codex accounts on this Mac, and which ones are connected to Awaytap.

Someone with several Claude or Codex accounts keeps one config folder per account:
- Claude Code: ~/.claude (default), or any folder set with CLAUDE_CONFIG_DIR, often ~/.claude-work;
- Codex: ~/.codex (default), or any folder set with CODEX_HOME, often ~/.codex-work.

Each folder is one account. Its email is read from the folder's own config, on this Mac:
- Claude Code: `oauthAccount.emailAddress` in <folder>/.claude.json (~/.claude.json for ~/.claude);
- Codex: the `email` claim of the ID token in <folder>/auth.json (read, never verified or sent).

`awaytap connect` lists them on the consent page; the ones the user ticks are saved in
~/.awaytap/accounts.json and are the only ones synced. Without that file (Macs linked before
0.5), only the default folders are synced, as before.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import List, Optional

from .registry import awaytap_home

APPS = {"claude": "Claude Code", "codex": "Codex"}
MAX_ACCOUNTS = 20


def _home() -> Path:
    return Path.home()


def _key(app: str, folder: Path) -> str:
    """Stable id of an account on this Mac: the app and its folder, written from ~."""
    try:
        rel = "~/" + str(folder.resolve().relative_to(_home().resolve()))
    except ValueError:
        rel = str(folder)
    return f"{app}:{rel}"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _clean_email(value) -> Optional[str]:
    if isinstance(value, str) and "@" in value and len(value) <= 254 and not any(c.isspace() for c in value):
        return value
    return None


def claude_email(folder: Path) -> Optional[str]:
    home = _home()
    config = home / ".claude.json" if folder.resolve() == (home / ".claude").resolve() else folder / ".claude.json"
    return _clean_email((_read_json(config).get("oauthAccount") or {}).get("emailAddress"))


def codex_email(folder: Path) -> Optional[str]:
    token = ((_read_json(folder / "auth.json").get("tokens") or {}).get("id_token")) or ""
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError):
        return None
    return _clean_email(claims.get("email")) if isinstance(claims, dict) else None


def _candidates(app: str) -> List[Path]:
    home = _home()
    default = home / (".claude" if app == "claude" else ".codex")
    env = os.environ.get("CLAUDE_CONFIG_DIR" if app == "claude" else "CODEX_HOME")
    found = [default]
    if env:
        found.append(Path(env).expanduser())
    base = ".claude" if app == "claude" else ".codex"
    try:
        found += sorted(p for p in home.iterdir()
                        if p.is_dir() and (p.name.startswith(base + "-") or p.name.startswith(base + "_")))
    except OSError:
        pass
    out, seen = [], set()
    for p in found:
        try:
            r = p.resolve()
        except OSError:
            continue
        if r not in seen:
            seen.add(r)
            out.append(p)
    return out


def _is_account(app: str, folder: Path) -> bool:
    if app == "claude":
        return (folder / "projects").is_dir() or (folder / ".claude.json").is_file() or (
            folder.resolve() == (_home() / ".claude").resolve() and (_home() / ".claude.json").is_file())
    return (folder / "sessions").is_dir() or (folder / "auth.json").is_file()


def discover() -> List[dict]:
    """Every Claude Code and Codex account folder on this Mac, default ones first."""
    out = []
    for app in APPS:
        for folder in _candidates(app):
            if folder.is_dir() and _is_account(app, folder):
                email = claude_email(folder) if app == "claude" else codex_email(folder)
                out.append({"key": _key(app, folder), "app": app, "email": email, "path": str(folder),
                            "default": folder.resolve() == (_home() / (".claude" if app == "claude" else ".codex")).resolve()})
    return out[:MAX_ACCOUNTS]


def public(account: dict) -> dict:
    """What leaves the Mac for the consent page: the app, the email and the folder name."""
    return {"key": account["key"][:200], "app": account["app"], "email": account.get("email")}


def _path() -> Path:
    return awaytap_home() / "accounts.json"


def connected_keys() -> Optional[List[str]]:
    data = _read_json(_path())
    keys = data.get("connected")
    return [str(k) for k in keys] if isinstance(keys, list) else None


def save_connected(keys: List[str]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"connected": sorted(set(keys))}, indent=2) + "\n")
    os.replace(tmp, path)


def connected() -> List[dict]:
    """The accounts to sync: the ones ticked on the consent page, or the default folders."""
    keys = connected_keys()
    found = discover()
    if keys is None:
        return [a for a in found if a["default"]]
    return [a for a in found if a["key"] in keys]


def label(account: dict) -> str:
    """What the dashboard shows for a session: the account email, or the folder name."""
    return (account.get("email") or account["key"].split(":", 1)[1])[:254]
