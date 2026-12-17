"""Do not disturb, with escalation.

At night or in a meeting the wrist only buzzes for what matters:
- quiet hours (e.g. 22:00 to 08:00) or a quiet period you start yourself (`awaytap quiet on --for 90m`);
- while quiet, a new permission request doesn't reach the Watch: the Mac shows the agent as
  "working" to it, so nothing buzzes. The request waits, as it would anyway;
- if it's still waiting after `escalate_min` minutes (10 by default), it is shown to the Watch
  after all (it buzzes) and, if you turned it on, an iMessage goes to your own number
  (the handle of `awaytap messages`). Escalation by iMessage also works outside quiet hours.

The dashboard always shows the real state: only what buzzes changes.
- it also turns itself on when a timed event is running in your calendar (`awaytap quiet calendar on`),
  while a Sleep or Workout Focus is on (`awaytap quiet health on`, see context.py) and during a
  focus session you start (`awaytap focus 50m`, which gives you a short summary when it ends).
Settings: ~/.awaytap/quiet.json  {"from": "22:00", "to": "08:00", "until": null,
                                  "escalate_min": 10, "imessage": false,
                                  "calendar": false, "health": false, "modes": ["sleep", "workout"],
                                  "focus_until": null}
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from . import context, registry
from . import state as st

DEFAULT_ESCALATE_MIN = 10
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _path():
    return registry.awaytap_home() / "quiet.json"


def _sent_path():
    return registry.awaytap_home() / "quiet-escalated.json"


def settings() -> dict:
    try:
        data = json.loads(_path().read_text())
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    hours_ok = bool(_HHMM.match(str(data.get("from") or ""))) and bool(_HHMM.match(str(data.get("to") or "")))
    try:
        esc = int(data.get("escalate_min", DEFAULT_ESCALATE_MIN))
    except (TypeError, ValueError):
        esc = DEFAULT_ESCALATE_MIN
    until = data.get("until")
    return {"from": data.get("from") if hours_ok else None, "to": data.get("to") if hours_ok else None,
            "until": float(until) if isinstance(until, (int, float)) else None,
            "escalate_min": max(1, min(esc, 240)), "imessage": bool(data.get("imessage")),
            "calendar": bool(data.get("calendar")), "health": bool(data.get("health")),
            "modes": "all" if data.get("modes") == "all" else
            [str(x) for x in data["modes"] if str(x).strip()][:20] if isinstance(data.get("modes"), list) and data["modes"]
            else list(context.DEFAULT_MODES),
            "focus_until": float(data["focus_until"]) if isinstance(data.get("focus_until"), (int, float)) else None,
            "focus_since": float(data["focus_since"]) if isinstance(data.get("focus_since"), (int, float)) else None,
            "focus_tokens": int(data["focus_tokens"]) if isinstance(data.get("focus_tokens"), (int, float)) else 0}


def save(**changes) -> dict:
    cur = settings()
    cur.update(changes)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=2) + "\n")
    os.replace(tmp, path)
    return settings()


def parse_hours(text: str):
    """'22:00-08:00' → ('22:00', '08:00'); None if it doesn't parse."""
    m = re.match(r"^\s*(\d{1,2}:\d{2})\s*[-–to ]+\s*(\d{1,2}:\d{2})\s*$", text or "")
    if not m or not (_HHMM.match(m.group(1)) and _HHMM.match(m.group(2))):
        return None
    return tuple(f"{int(x.split(':')[0]):02d}:{x.split(':')[1]}" for x in m.groups())


def parse_duration(text: str) -> Optional[float]:
    """'90m', '2h', '1h30' → seconds."""
    m = re.match(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m?)?\s*$", (text or "").lower())
    if not m or not any(m.groups()):
        return None
    secs = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60
    return float(secs) if 0 < secs <= 24 * 3600 else None


def _in_hours(cfg: dict, now: float) -> bool:
    if not cfg["from"]:
        return False
    t = datetime.fromtimestamp(now).strftime("%H:%M")
    a, b = cfg["from"], cfg["to"]
    return (a <= t < b) if a < b else (t >= a or t < b) if a != b else False


def reason(now: Optional[float] = None, cfg: Optional[dict] = None) -> Optional[dict]:
    """Why the wrist is quiet right now: {"kind", "text", "end"} or None. First match wins."""
    now = now or time.time()
    cfg = cfg or settings()
    if cfg["focus_until"] and cfg["focus_until"] > now:
        left = max(1, int((cfg["focus_until"] - now + 59) // 60))
        return {"kind": "focus", "text": f"Focus, {left} min left", "end": cfg["focus_until"]}
    if cfg["until"] and cfg["until"] > now:
        return {"kind": "manual", "text": "Do not disturb", "end": cfg["until"]}
    if _in_hours(cfg, now):
        h, m = map(int, cfg["to"].split(":"))
        end = datetime.fromtimestamp(now).replace(hour=h, minute=m, second=0, microsecond=0)
        if end.timestamp() <= now:
            end += timedelta(days=1)
        return {"kind": "hours", "text": "Quiet hours", "end": end.timestamp()}
    if cfg["calendar"]:
        event = context.calendar_now(now)
        if event:
            return {"kind": "meeting", "text": "In a meeting", "end": event["end"]}
    if cfg["health"]:
        mode = context.focus_mode(now, cfg["modes"])
        if mode:
            return {"kind": "health", "text": f"{mode} Focus", "end": None}
    return None


def active(now: Optional[float] = None, cfg: Optional[dict] = None) -> bool:
    return reason(now, cfg) is not None


def ends_at(now: Optional[float] = None, cfg: Optional[dict] = None) -> Optional[float]:
    """When the current quiet period ends (for `awaytap quiet`); None if it ends with a Focus mode."""
    r = reason(now, cfg)
    return r["end"] if r else None


def held_back(meta: dict, now: Optional[float] = None, cfg: Optional[dict] = None) -> bool:
    """True if this session's permission request must not buzz yet (quiet, not escalated)."""
    if not meta or meta.get("state") != st.PERMISSION:
        return False
    now = now or time.time()
    cfg = cfg or settings()
    if not active(now, cfg):
        return False
    return now - float(meta.get("state_since") or now) < cfg["escalate_min"] * 60


def escalate(send: Callable[[str], None], now: Optional[float] = None, cfg: Optional[dict] = None) -> int:
    """iMessage for each request waiting longer than escalate_min, once per request. Returns the count."""
    now = now or time.time()
    cfg = cfg or settings()
    if not cfg["imessage"]:
        return 0
    try:
        done = json.loads(_sent_path().read_text())
    except (OSError, ValueError):
        done = {}
    sent = 0
    live = {}
    for m in registry.list_live():
        if m.get("state") != st.PERMISSION or registry.is_outdated(m):
            continue
        key = f"{m['id']}:{float(m.get('state_since') or 0):.3f}"
        live[key] = done.get(key, 0)
        waited = now - float(m.get("state_since") or now)
        if key in done or waited < cfg["escalate_min"] * 60:
            continue
        project = os.path.basename((m.get("cwd") or "").rstrip("/")) or "your agent"
        tool = str(m.get("pending") or "an action").split(" ")[0][:30]
        send(f"{project} has been waiting {int(waited // 60)} min for your approval ({tool}). "
             "Answer it from the Watch or at the Mac.")
        live[key] = now
        sent += 1
    try:
        _sent_path().write_text(json.dumps(live))
    except OSError:
        pass
    return sent


def imessage_sender() -> Optional[Callable[[str], None]]:
    """Sends to your own number (the first handle of `awaytap messages`), or None if there is none."""
    from . import messages
    handles = messages.load_config().get("handles") or []
    if not handles:
        return None

    def send(text: str) -> None:
        try:
            messages.send_imessage(handles[0], f"{messages.REPLY_MARK}: {text}")
        except messages.MessagesError:
            pass
    return send


# --- Focus session -----------------------------------------------------------------------------

def _focus_log_path():
    return registry.awaytap_home() / "focus-log.json"


def _focus_log() -> dict:
    try:
        data = json.loads(_focus_log_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def start_focus(minutes: int, now: Optional[float] = None) -> dict:
    """A block of deep work: quiet for `minutes`, then a short summary."""
    from . import tokens
    now = now or time.time()
    try:
        spent = tokens.today_total()
    except OSError:
        spent = 0
    return save(focus_until=now + minutes * 60, focus_since=now, focus_tokens=spent)


def focus_minutes_today(now: Optional[float] = None) -> int:
    day = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d")
    try:
        return int(_focus_log().get(day, 0))
    except (TypeError, ValueError):
        return 0


def end_focus(now: Optional[float] = None, early: bool = False) -> Optional[dict]:
    """Closes the session, counts its minutes and returns what happened meanwhile."""
    from . import tokens
    now = now or time.time()
    cfg = settings()
    if not cfg["focus_since"]:
        return None
    done = min(now, cfg["focus_until"] or now)
    minutes = max(0, int((done - cfg["focus_since"]) // 60))
    try:
        spent = max(0, tokens.today_total() - cfg["focus_tokens"])
    except OSError:
        spent = 0
    waiting = [os.path.basename((m.get("cwd") or "").rstrip("/")) or "a project"
               for m in registry.list_live() if m.get("state") == st.PERMISSION and not registry.is_outdated(m)]
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    log = {k: v for k, v in _focus_log().items() if k >= (datetime.fromtimestamp(now) - timedelta(days=30)).strftime("%Y-%m-%d")}
    log[day] = int(log.get(day, 0)) + minutes
    try:
        _focus_log_path().parent.mkdir(parents=True, exist_ok=True)
        _focus_log_path().write_text(json.dumps(log))
    except OSError:
        pass
    save(focus_until=None, focus_since=None, focus_tokens=0)
    return {"minutes": minutes, "tokens": spent, "waiting": waiting, "early": early, "today": log[day]}


def focus_summary(r: dict) -> str:
    from . import tokens
    parts = [f"{r['minutes']} min of focus" + (" (stopped early)" if r["early"] else "") + f", {r['today']} today"]
    if r["tokens"]:
        parts.append(f"your agents used {tokens.short(r['tokens'])} tokens")
    if r["waiting"]:
        parts.append(f"{len(r['waiting'])} waiting for you: " + ", ".join(r["waiting"][:3]))
    else:
        parts.append("nothing is waiting for you")
    return ". ".join(x[0].upper() + x[1:] for x in parts) + "."


def tick() -> int:
    """Called by the background loops: close a finished focus session, escalate what waited too long."""
    cfg = settings()
    if cfg["focus_since"] and not (cfg["focus_until"] and cfg["focus_until"] > time.time()):
        r = end_focus()
        if r:
            from . import resume
            resume.notify("Awaytap: focus over", focus_summary(r))
    if not cfg["imessage"]:
        return 0
    send = imessage_sender()
    return escalate(send, cfg=cfg) if send else 0
