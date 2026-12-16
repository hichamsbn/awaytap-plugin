"""Limit radar: how much of your Claude usage windows is used, per account.

Claude Code gives status line scripts the real numbers (`rate_limits`, Claude Code changelog:
"5-hour and 7-day windows with used_percentage and resets_at"). A session started with
`awaytap claude` uses `awaytap statusline` as its status line: it records those numbers for the
session's account (its config folder), then runs your own status line, if you have one, with
the same input, and prints what it prints. Your status line looks the same as before.

From the numbers, Awaytap:
- warns you once per window at 80 % and at 95 % (Mac notification);
- shows them in `awaytap usage`, the local app and the dashboard (live sessions).

Nothing but the percentages and reset times is kept: ~/.awaytap/usage.json.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .registry import awaytap_home

WINDOWS = {"five_hour": "5-hour", "seven_day": "weekly"}
THRESHOLDS = (80, 95)
FRESH_S = 30 * 60      # older numbers aren't shown as current
OWN_STATUSLINE_TIMEOUT_S = 3


def _path() -> Path:
    return awaytap_home() / "usage.json"


def config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".claude"


def account_key(folder: Optional[Path] = None) -> str:
    from . import accounts
    return accounts._key("claude", folder or config_dir())


def _epoch(value) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e11 else 1)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse(rate_limits) -> dict:
    """{"five_hour": {"pct": 72.0, "resets_at": 1797…}, …} from the status line input."""
    out = {}
    if not isinstance(rate_limits, dict):
        return out
    for window in WINDOWS:
        w = rate_limits.get(window)
        if not isinstance(w, dict):
            continue
        try:
            pct = float(w.get("used_percentage"))
        except (TypeError, ValueError):
            continue
        out[window] = {"pct": round(max(0.0, min(pct, 100.0)), 1), "resets_at": _epoch(w.get("resets_at"))}
    return out


def load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def record(key: str, windows: dict, now: Optional[float] = None, notify=None) -> list:
    """Saves the numbers of one account; returns the warnings to show (and shows them)."""
    if not windows:
        return []
    now = now or time.time()
    data = load()
    prev = data.get(key) or {}
    warned = prev.get("warned") or {}
    out = []
    for window, w in windows.items():
        tag = f"{window}:{int(w['resets_at'] or 0)}"
        for t in THRESHOLDS:
            mark = f"{tag}:{t}"
            if w["pct"] >= t and mark not in warned:
                warned[mark] = now
                when = f", resets at {_clock(w['resets_at'])}" if w.get("resets_at") else ""
                out.append(f"{WINDOWS[window]} limit {int(w['pct'])} % used{when}.")
    warned = {k: v for k, v in warned.items() if now - v < 8 * 86400}
    data[key] = {**windows, "at": now, "warned": warned}
    _save(data)
    if out:
        from . import resume
        send = notify or resume.notify
        name = key.split(":", 1)[1] if ":" in key else key
        for line in out:
            send("Awaytap: usage", f"Claude ({name}): {line}")
    return out


def _clock(ts: Optional[float]) -> str:
    if not ts:
        return "?"
    d = datetime.fromtimestamp(ts)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%a %H:%M")


def current(key: str, now: Optional[float] = None) -> dict:
    """Fresh numbers of one account, without reset windows that have passed."""
    now = now or time.time()
    entry = load().get(key) or {}
    if now - float(entry.get("at") or 0) > FRESH_S:
        return {}
    return {w: v for w, v in entry.items() if w in WINDOWS and isinstance(v, dict)
            and not (v.get("resets_at") and v["resets_at"] < now)}


def short(key: str) -> dict:
    """For live payloads: {"5h": 72, "7d": 30} (whole percents)."""
    cur = current(key)
    return {("5h" if w == "five_hour" else "7d"): int(v["pct"]) for w, v in cur.items()}


# --- the status line ------------------------------------------------------------------

def _own_statusline(cwd: Optional[str]) -> Optional[str]:
    """Your own status line command: project local, project, then user settings."""
    places = []
    if cwd:
        places += [Path(cwd) / ".claude" / "settings.local.json", Path(cwd) / ".claude" / "settings.json"]
    places.append(config_dir() / "settings.json")
    for p in places:
        try:
            sl = json.loads(p.read_text()).get("statusLine")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(sl, dict) and sl.get("type", "command") == "command" and sl.get("command"):
            cmd = str(sl["command"])
            return None if "awaytap statusline" in cmd or "awaytap.statusline" in cmd else cmd
    return None


def statusline_main(stdin_text: str) -> str:
    """`awaytap statusline`: record, then hand the same input to your own status line."""
    try:
        payload = json.loads(stdin_text or "{}")
    except ValueError:
        payload = {}
    if isinstance(payload, dict):
        try:
            record(account_key(), parse(payload.get("rate_limits")))
        except OSError:
            pass
    cwd = (payload.get("workspace") or {}).get("current_dir") if isinstance(payload, dict) else None
    cmd = _own_statusline(cwd or (payload.get("cwd") if isinstance(payload, dict) else None))
    if not cmd:
        return ""
    try:
        r = subprocess.run(["/bin/sh", "-c", cmd], input=stdin_text, capture_output=True, text=True,
                           timeout=OWN_STATUSLINE_TIMEOUT_S, cwd=cwd if cwd and os.path.isdir(cwd) else None)
        return r.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def describe() -> str:
    """For `awaytap usage`."""
    data = load()
    if not data:
        return ("No numbers yet. They come from Claude Code sessions started with `awaytap claude`\n"
                "(Claude.ai subscriptions only; API keys have no 5-hour or weekly window).")
    lines = []
    now = time.time()
    for key, entry in sorted(data.items()):
        name = key.split(":", 1)[1] if ":" in key else key
        age = now - float(entry.get("at") or 0)
        parts = []
        for w, label in WINDOWS.items():
            v = entry.get(w)
            if isinstance(v, dict):
                reset = v.get("resets_at")
                if reset and reset < now:
                    parts.append(f"{label}: reset since")
                else:
                    parts.append(f"{label}: {int(v['pct'])} %" + (f" (resets {_clock(reset)})" if reset else ""))
        stale = "" if age < FRESH_S else f"  · seen {int(age // 60)} min ago"
        lines.append(f"Claude Code {name}: " + (", ".join(parts) or "no data") + stale)
    return "\n".join(lines)


if __name__ == "__main__":
    sys.stdout.write(statusline_main(sys.stdin.read()))
