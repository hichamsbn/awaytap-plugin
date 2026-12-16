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

# Focus mode identifiers macOS uses, matched loosely so a renamed or localized one still counts.
FOCUS_LABELS = (("sleep", "Sleep"), ("fitness", "Workout"), ("workout", "Workout"),
                ("mindful", "Mindfulness"), ("driving", "Driving"))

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


def _focus_file() -> Path:
    override = os.environ.get("AWAYTAP_FOCUS_FILE")
    return Path(override) if override else Path.home() / "Library" / "DoNotDisturb" / "DB" / "Assertions.json"


def focus_mode(now: Optional[float] = None) -> Optional[str]:
    """"Sleep", "Workout"… if one of those Focus modes is on right now, else None."""
    now = now or time.time()

    def compute():
        try:
            data = json.loads(_focus_file().read_text())
        except PermissionError:
            last_error["focus"] = "macOS keeps Focus private: give your terminal Full Disk Access to let Awaytap see it"
            return None
        except (OSError, ValueError):
            last_error.pop("focus", None)  # no file: no Focus is on
            return None
        last_error.pop("focus", None)
        for block in (data.get("data") or []) if isinstance(data, dict) else []:
            for rec in (block.get("storeAssertionRecords") or []):
                mode = str(((rec or {}).get("assertionDetails") or {}).get("assertionDetailsModeIdentifier") or "").lower()
                for needle, label in FOCUS_LABELS:
                    if needle in mode:
                        return label
        return None
    return _remember("focus", FOCUS_TTL_S, now, compute)  # type: ignore[return-value]
