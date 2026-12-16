"""Night shift (Pro): plan a loop for tonight, wake up to the work done.

    awaytap night add polish --at 02:00 [--every-night]
    awaytap night            # planned shifts and the last report

A planned loop starts by itself in your open `awaytap claude` session at the chosen time. It
chains across usage windows: at the limit, auto-resume types "continue" when it resets and
the loop goes on. When it ends you get the report: a Mac notification, an iMessage if you
turned that on (`awaytap quiet imessage on`), and `awaytap night`.

Awaytap keeps the Mac awake while a shift is planned (caffeinate). Plug it in, leave the
session open, close the lid only if it is set to stay awake. A shift missed by more than
12 hours (Mac off) is dropped, not run late.
Saved in ~/.awaytap/night.json.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import List, Optional

from . import loops
from .registry import awaytap_home

MISSED_AFTER_S = 12 * 3600
KEEP_AWAKE_WITHIN_S = 16 * 3600
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _path():
    return awaytap_home() / "night.json"


@contextmanager
def _locked():
    awaytap_home().mkdir(parents=True, exist_ok=True)
    with open(awaytap_home() / "night.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"jobs": [], "last": None}


def _save(data: dict) -> None:
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, _path())


def next_occurrence(hhmm: str, now: float) -> float:
    m = _HHMM.match(hhmm or "")
    if not m:
        raise loops.LoopError("time like 02:00")
    d = datetime.fromtimestamp(now).replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    if d.timestamp() <= now:
        d += timedelta(days=1)
    return d.timestamp()


def add(loop: str, at: str, repeat: bool = False, now: Optional[float] = None) -> dict:
    now = now or time.time()
    if at == "now" and repeat:
        raise loops.LoopError("every night needs a time, e.g. --at 02:00")
    name = loops.clean_name(loop)
    n = len(loops.plan(name))  # raises if the loop doesn't exist or is too long
    run_at = now if at == "now" else next_occurrence(at, now)
    job = {"id": uuid.uuid4().hex[:6], "loop": name, "at": at, "repeat": bool(repeat), "run_at": run_at,
           "status": "pending", "total": n, "sent": 0, "limits": 0, "resumed": 0}
    with _locked():
        data = _load()
        data["jobs"] = [j for j in data["jobs"] if j["status"] in ("pending", "running")] + [job]
        _save(data)
    return job


def remove(job_id: str) -> bool:
    with _locked():
        data = _load()
        keep = [j for j in data["jobs"] if j["id"] != job_id]
        changed = len(keep) != len(data["jobs"])
        data["jobs"] = keep
        _save(data)
    return changed


def jobs() -> List[dict]:
    return _load()["jobs"]


def last_report() -> Optional[dict]:
    return _load().get("last")


def next_due(now: Optional[float] = None) -> Optional[float]:
    """Epoch of the next planned start (for the launcher's wait), None if nothing is planned."""
    runs = [j["run_at"] for j in jobs() if j["status"] == "pending"]
    return min(runs) if runs else None


def planned_soon(now: Optional[float] = None) -> bool:
    now = now or time.time()
    return any(j["status"] in ("pending", "running") and j["run_at"] - now < KEEP_AWAKE_WITHIN_S for j in jobs())


def claim_due(session_id: str, now: Optional[float] = None) -> Optional[dict]:
    """The first due shift, claimed by this session (one session per shift)."""
    now = now or time.time()
    with _locked():
        data = _load()
        got = None
        for j in data["jobs"]:
            if j["status"] != "pending" or j["run_at"] > now:
                continue
            if now - j["run_at"] > MISSED_AFTER_S:
                j["status"] = "missed"
                continue
            if got is None:
                j.update(status="running", started_at=now, session=session_id)
                got = dict(j)
        _save(data)
    return got


def defer(job_id: str, seconds: float, now: Optional[float] = None) -> None:
    """The claiming session couldn't start it just now: back to pending, tried again later."""
    now = now or time.time()
    with _locked():
        data = _load()
        for j in data["jobs"]:
            if j["id"] == job_id and j["status"] == "running":
                j.update(status="pending", run_at=now + seconds)
        _save(data)


def note(job_id: Optional[str], key: str) -> None:
    """key: sent | limits | resumed"""
    if not job_id:
        return
    with _locked():
        data = _load()
        for j in data["jobs"]:
            if j["id"] == job_id:
                j[key] = int(j.get(key) or 0) + 1
        _save(data)


def finish(job_id: Optional[str], now: Optional[float] = None, stopped: bool = False,
           reason: str = "") -> Optional[dict]:
    """Closes the shift, builds its report (tokens and API value from the sessions since it started)."""
    if not job_id:
        return None
    now = now or time.time()
    with _locked():
        data = _load()
        job = next((j for j in data["jobs"] if j["id"] == job_id and j["status"] == "running"), None)
        if job is None:
            return None
        job.update(status="stopped" if stopped else "done", finished_at=now, reason=reason)
        if job.get("repeat"):
            data["jobs"].append({**{k: job[k] for k in ("loop", "at", "repeat", "total")},
                                 "id": uuid.uuid4().hex[:6], "run_at": next_occurrence(job["at"], now),
                                 "status": "pending", "sent": 0, "limits": 0, "resumed": 0})
        report = dict(job)
        _save(data)
    report.update(_spent_since(job.get("started_at") or now, now))
    with _locked():
        data = _load()
        data["last"] = report
        _save(data)
    return report


def _spent_since(start: float, now: float) -> dict:
    from . import history, tokens, value
    try:
        sessions = [s for s in history.load_sessions() if float(s.get("ended_at") or 0) >= start]
    except Exception:
        return {}
    return {"tokens": sum(tokens.total(s.get("tokens")) for s in sessions),
            "api_usd": round(sum(value.session_cost(s) for s in sessions), 2)}


def waiting_requests() -> int:
    from . import registry, state as st
    return sum(1 for m in registry.list_live() if m.get("state") == st.PERMISSION)


def report_line(r: dict) -> str:
    from . import tokens, value
    done = f"{r.get('sent', 0)} of {r.get('total', 0)} prompts"
    bits = [f"Night shift {r['loop']} {'stopped' if r.get('status') == 'stopped' else 'done'}: {done}"]
    if r.get("reason"):
        bits.append(r["reason"])
    if r.get("tokens"):
        bits.append(f"{tokens.short(r['tokens'])} tokens (≈ {value.money(r.get('api_usd', 0))} at API prices)")
    if r.get("limits"):
        bits.append(f"{r['limits']} usage limit{'s' if r['limits'] > 1 else ''}, resumed on its own")
    w = waiting_requests()
    if w:
        bits.append(f"{w} request{'s' if w > 1 else ''} waiting for you")
    return ". ".join(bits) + "."


def describe() -> str:
    lines = []
    for j in jobs():
        if j["status"] in ("pending", "running"):
            when = "running now" if j["status"] == "running" else \
                datetime.fromtimestamp(j["run_at"]).strftime("%a %H:%M")
            lines.append(f"  {j['id']}  {j['loop']}  {when}  ({j['total']} prompts"
                         f"{', every night' if j['repeat'] else ''})")
    out = ["Planned:"] + lines if lines else ["Nothing planned. awaytap night add <loop> --at 02:00"]
    r = last_report()
    if r:
        out += ["", "Last shift:", "  " + report_line(r)]
    return "\n".join(out)
