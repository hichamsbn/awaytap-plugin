"""What is going on around you: a meeting in your calendar, a Focus mode on (Sleep, Workout…).

Both feed "do not disturb" (quiet.py). Nothing here leaves your Mac and nothing is stored:
- Calendar: asks the Calendar app, through the system's own scripting, whether a timed event is
  happening right now. Only the time left is read, never a title, a guest or a place. macOS asks
  your permission the first time (System Settings › Privacy & Security › Automation).
- Focus: the Mac mirrors the Focus modes of your iPhone and Watch. Going to bed (Sleep Focus) or
  starting a workout (Fitness Focus) therefore reaches the Mac. Awaytap never reads heart rate,
  sleep stages or any Health data: it only sees which Focus is on. Reading that needs Full Disk
  Access for your terminal (macOS keeps it private).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

CALENDAR_TTL_S = 60
ERROR_TTL_S = 300
FOCUS_TTL_S = 20

# Seconds left of every timed event running now (all-day events don't count).
_SCRIPT = '''
set nowDate to current date
set out to ""
tell application "Calendar"
  repeat with c in calendars
    set evs to (every event of c whose start date <= nowDate and end date > nowDate and allday event is false)
    repeat with e in evs
      set out to out & (((end date of e) - nowDate) as integer) & linefeed
    end repeat
  end repeat
end tell
return out
'''

# Names for the identifiers macOS gives its built-in Focus modes. A custom one ("Awaytap", yours) is
# recognised by the name you gave it, read from the Focus settings file next to the assertions.
KNOWN = {"sleep": "Sleep", "fitness": "Workout", "workout": "Workout", "mindful": "Mindfulness",
         "driving": "Driving", "donotdisturb": "Do Not Disturb", "personal": "Personal", "work": "Work",
         "reading": "Reading", "gaming": "Gaming", "awaytap": "Awaytap"}
# What `awaytap quiet health on` follows until you choose: the two that come with your body, not your job.
DEFAULT_MODES = ("sleep", "workout")
_SYNONYMS = {"workout": ("workout", "fitness"), "dnd": ("donotdisturb",), "do not disturb": ("donotdisturb",)}

_cache: Dict[str, Tuple[float, object]] = {}
last_error: Dict[str, str] = {}


def _remember(key: str, ttl: float, now: float, compute: Callable[[], object]):
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = compute()
    _cache[key] = (now, value)
    return value


def clear_cache() -> None:
    _cache.clear()
    last_error.clear()


def run_osascript(script: str) -> str:
    """Separate so tests can replace it. Raises OSError / subprocess errors on failure."""
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=8)
    if r.returncode != 0:
        raise OSError((r.stderr or "osascript failed").strip().splitlines()[-1][:200])
    return r.stdout


def calendar_now(now: Optional[float] = None) -> Optional[dict]:
    """{"end": epoch seconds} if a timed event is running, else None (also None if unreadable)."""
    now = now or time.time()

    def compute():
        try:
            out = run_osascript(_SCRIPT)
        except (OSError, subprocess.SubprocessError) as e:
            last_error["calendar"] = str(e) or "the Calendar app did not answer"
            _cache["calendar-failed"] = (now, True)
            return None
        last_error.pop("calendar", None)
        left = [int(x) for x in out.split() if x.lstrip("-").isdigit() and int(x) > 0]
        return {"end": now + max(left)} if left else None

    failed = _cache.get("calendar-failed")
    if failed and now - failed[0] < ERROR_TTL_S:
        return None  # it failed a moment ago (no permission, Calendar not set up): don't ask again every second
    value = _remember("calendar", CALENDAR_TTL_S, now, compute)
    if value is not None and value["end"] <= now:
        return None
    return value  # type: ignore[return-value]


def _focus_dir() -> Path:
    override = os.environ.get("AWAYTAP_FOCUS_FILE")
    return Path(override).parent if override else Path.home() / "Library" / "DoNotDisturb" / "DB"


def _focus_file() -> Path:
    override = os.environ.get("AWAYTAP_FOCUS_FILE")
    return Path(override) if override else _focus_dir() / "Assertions.json"


def _norm(text: str) -> str:
    return "".join(ch for ch in str(text).lower() if ch.isalnum())


def _walk(node, key: str, out: list) -> None:
    """Every value stored under `key` anywhere in the JSON (its exact nesting changes between macOS versions)."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key and isinstance(v, str):
                out.append(v)
            _walk(v, key, out)
    elif isinstance(node, list):
        for v in node:
            _walk(v, key, out)


def _mode_names() -> Dict[str, str]:
    """{identifier: the name shown in Settings} from the Focus settings, {} if unreadable."""
    try:
        data = json.loads((_focus_dir() / "ModeConfigurations.json").read_text())
    except (OSError, ValueError):
        return {}
    names: Dict[str, str] = {}

    def visit(node):
        if isinstance(node, dict):
            ident, name = node.get("modeIdentifier"), node.get("name")
            if isinstance(ident, str) and isinstance(name, str):
                names[ident] = name
            for v in node.values():
                visit(v)
        elif isinstance(node, list):
            for v in node:
                visit(v)
    visit(data)
    return names


def _label(ident: str, name: str) -> str:
    if name:
        return name
    low = _norm(ident)
    for needle, label in KNOWN.items():
        if needle in low:
            return label
    return ident.rsplit(".", 1)[-1] or ident


def focus_modes(now: Optional[float] = None) -> Optional[list]:
    """Every Focus mode that is on right now: [{"id", "name"}]. None if macOS won't let us read it."""
    now = now or time.time()

    def compute():
        try:
            data = json.loads(_focus_file().read_text())
        except PermissionError:
            last_error["focus"] = "macOS keeps Focus private: give your terminal Full Disk Access to let Awaytap see it"
            return None
        except (OSError, ValueError):
            last_error.pop("focus", None)  # no file: no Focus is on
            return []
        last_error.pop("focus", None)
        ids: list = []
        _walk(data, "assertionDetailsModeIdentifier", ids)
        names = _mode_names()
        return [{"id": i, "name": _label(i, names.get(i, ""))} for i in dict.fromkeys(ids)]
    return _remember("focus-modes", FOCUS_TTL_S, now, compute)  # type: ignore[return-value]


def known_modes() -> list:
    """The Focus modes defined on this Mac (names), for `awaytap quiet modes`."""
    return sorted(set(_mode_names().values()))


def matches(mode: dict, follow) -> bool:
    """Does this active mode belong to what the user chose to follow? `follow` is a list of names, or "all"."""
    if follow == "all":
        return True
    hay = _norm(mode["id"]) + " " + _norm(mode["name"])
    for want in follow or DEFAULT_MODES:
        for alt in _SYNONYMS.get(want.lower(), (want,)):
            n = _norm(alt)
            if n and (n in _norm(mode["id"]) or n in _norm(mode["name"])):
                return True
    return False


def focus_mode(now: Optional[float] = None, follow=None) -> Optional[str]:
    """Name of the first followed Focus mode that is on ("Sleep", "Awaytap"…), else None."""
    for mode in focus_modes(now) or []:
        if matches(mode, follow):
            return mode["name"]
    return None
