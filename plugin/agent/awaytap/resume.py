"""Auto-resume after a usage limit (Awaytap Pro).

When Claude Code hits a usage limit ("You've hit your 5-hour limit · resets 3:30pm"), the turn
ends with the StopFailure hook and the session waits for you, often for hours. Claude Code writes
the exact reset time in the session transcript (measured on 2.1.308 to 2.1.345):

    {"type": "assistant", "error": "rate_limit", "apiError": "usage_limit_reached",
     "quotaLimits": {"rateLimitType": "five_hour" | "seven_day", "resetsAt": <epoch s>, …}, …}

Awaytap reads that line (and nothing else of the transcript), tells you on the Mac and in the
dashboard, and, in a session started with `awaytap claude`, types the resume prompt itself once
the limit has reset. If you come back and type first, it doesn't.

Settings: ~/.awaytap/resume.json  {"enabled": true, "text": "continue"}
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .registry import awaytap_home

DEFAULT_TEXT = "continue"
MARGIN_S = 90                 # resume a little after the reset, never before
TAIL_BYTES = 256 * 1024       # the limit line is among the last lines of the transcript
RECENT_S = 15 * 60            # a limit line older than this is a past limit, not this turn's
MAX_AHEAD_S = 8 * 24 * 3600   # weekly limits reset within 7 days
MAX_RESUMES = 5               # per session and per 6 hours: never a loop of retries
WINDOW_S = 6 * 3600
# StopFailure errors that are surely not a usage limit: no need to read the transcript.
OTHER_ERRORS = ("server_error", "authentication_failed", "billing_error", "invalid_request", "max_output_tokens")
LIMIT_NAMES = {"five_hour": "5-hour", "seven_day": "weekly"}


def _path() -> Path:
    return awaytap_home() / "resume.json"


def settings() -> dict:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        data = {}
    text = str(data.get("text") or DEFAULT_TEXT).strip()[:200] or DEFAULT_TEXT
    return {"enabled": data.get("enabled", True) is not False, "text": text}


def save(enabled: Optional[bool] = None, text: Optional[str] = None) -> dict:
    cur = settings()
    if enabled is not None:
        cur["enabled"] = bool(enabled)
    if text is not None:
        cur["text"] = text.strip()[:200] or DEFAULT_TEXT
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=2) + "\n")
    os.replace(tmp, path)
    return cur


def _ts(value) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_limit(transcript_path: Optional[str], now: Optional[float] = None) -> Optional[dict]:
    """The usage limit that just ended the turn: {"kind", "resets_at", "label"}, or None."""
    if not transcript_path:
        return None
    now = now or time.time()
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            tail = f.read().decode("utf-8", "ignore")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if '"usage_limit_reached"' not in line and '"rate_limit"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("apiError") != "usage_limit_reached":
            continue
        at = _ts(entry.get("timestamp"))
        if at is not None and now - at > RECENT_S:
            return None  # the latest limit line is old: this turn failed for another reason
        quota = entry.get("quotaLimits") or ((entry.get("apiErrorParams") or {}).get("rate_limit_info")) or {}
        try:
            resets_at = float(quota.get("resetsAt"))
        except (TypeError, ValueError):
            return None
        if not (now - 3600 < resets_at < now + MAX_AHEAD_S):
            return None
        kind = str(quota.get("rateLimitType") or "")
        return {"kind": kind, "resets_at": resets_at, "label": LIMIT_NAMES.get(kind, "usage")}
    return None


def clock(ts: float) -> str:
    """15:30, or 'Fri 20:00' when it isn't today."""
    d = datetime.fromtimestamp(ts)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%a %H:%M")


_NOTIFY = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run'


def notify(title: str, text: str) -> None:
    """macOS notification, best effort. The text is an argument, never part of the script."""
    if os.environ.get("AWAYTAP_NO_NOTIFY"):
        return
    try:
        subprocess.Popen(["osascript", "-e", _NOTIFY, title, text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def limit_message(limit: dict, project: str, resume_at: Optional[float], pro: bool, enabled: bool) -> str:
    base = f"{project}: {limit['label']} limit reached, it resets at {clock(limit['resets_at'])}."
    if resume_at:
        return base + f" Awaytap will type \"{settings()['text']}\" at {clock(resume_at)}."
    if not pro:
        return base + " Auto-resume is part of Awaytap Pro (awaytap pro trial)."
    if not enabled:
        return base + " Auto-resume is off (awaytap resume on)."
    return base


def _min_wait() -> float:
    """Never type sooner than a minute after the limit (tests shorten it)."""
    try:
        return max(0.0, float(os.environ.get("AWAYTAP_RESUME_MIN_WAIT_S", 60)))
    except ValueError:
        return 60.0


class Planner:
    """When to type the resume prompt in one session. Pure logic, the launcher does the typing."""

    def __init__(self):
        self.due: Optional[float] = None
        self.limit: Optional[dict] = None
        self.history: list = []

    def on_limit(self, limit: dict, allowed: bool, now: Optional[float] = None) -> Optional[float]:
        now = now or time.time()
        self.limit = limit
        self.history = [t for t in self.history if now - t < WINDOW_S]
        if not allowed or len(self.history) >= MAX_RESUMES:
            self.due = None
        else:
            self.due = max(limit["resets_at"] + MARGIN_S, now + _min_wait())
        return self.due

    def cancel(self) -> None:
        """You typed, or a new turn started: the session is yours again."""
        self.due, self.limit = None, None

    def seconds_left(self, now: Optional[float] = None) -> Optional[float]:
        if self.due is None:
            return None
        return max(0.0, self.due - (now or time.time()))

    def take(self, now: Optional[float] = None) -> bool:
        """True once, when it's time to resume."""
        now = now or time.time()
        if self.due is None or now < self.due:
            return False
        self.due, self.limit = None, None
        self.history.append(now)
        return True
