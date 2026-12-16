"""Tokens spent: every Claude Code and Codex session, every connected account.

Read from the same local transcripts as `awaytap history` (metadata only: token counts).
A session counts on the day it was last active. Totals include cache reads and writes, as
Claude Code's own cost view does; `awaytap tokens` also shows the split.

The Watch shows today's total (relay.watch_state), the dashboard gets it from the synced sessions.
"""
from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from . import history

KINDS = ("input", "output", "cache_read", "cache_creation")
CACHE_S = 60   # the Watch asks every few seconds: rescan at most once a minute

_cache: Dict[str, object] = {"at": 0.0, "value": None}


def total(tokens: dict) -> int:
    return sum(int((tokens or {}).get(k) or 0) for k in KINDS)


def short(n: int) -> str:
    """1234 → 1.2K, 12_400_000 → 12.4M."""
    n = int(n or 0)
    for size, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            v = n / size
            return f"{v:.0f}{unit}" if v >= 100 else f"{v:.1f}".rstrip("0").rstrip(".") + unit
    return str(n)


def _day_start(now: float, days_back: int = 0) -> float:
    d = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    return (d - timedelta(days=days_back)).timestamp()


def summary(sessions: Optional[List[dict]] = None, now: Optional[float] = None) -> dict:
    """{"today": {...}, "week": {...}, "month": {...}, "projects_today": [...], "tools_today": {...}}"""
    now = now or time.time()
    sessions = history.load_sessions() if sessions is None else sessions
    edges = {"today": _day_start(now), "week": _day_start(now, 6), "month": _day_start(now, 29)}
    out = {k: Counter() for k in edges}
    projects: Counter = Counter()
    tools: Counter = Counter()
    for s in sessions:
        last = float(s.get("ended_at") or s.get("started_at") or 0)
        for name, edge in edges.items():
            if last >= edge:
                out[name].update({k: int((s.get("tokens") or {}).get(k) or 0) for k in KINDS})
        if last >= edges["today"]:
            n = total(s.get("tokens"))
            projects[s.get("project") or "?"] += n
            tools["Codex" if s.get("source") == "codex" else "Claude Code"] += n
    res = {k: dict(v, total=total(v)) for k, v in out.items()}
    res["projects_today"] = [{"project": p, "total": n} for p, n in projects.most_common(5) if n]
    res["tools_today"] = dict(tools)
    return res


def today_total(now: Optional[float] = None) -> int:
    """For the Watch: today's total, rescanned at most once a minute."""
    now = now or time.time()
    if _cache["value"] is not None and now - float(_cache["at"]) < CACHE_S:
        return int(_cache["value"])
    try:
        value = summary(now=now)["today"]["total"]
    except Exception:  # the Watch must never lose its state over a transcript it can't read
        value = int(_cache["value"] or 0)
    _cache.update(at=now, value=value)
    return value


def describe(res: Optional[dict] = None) -> str:
    """For `awaytap tokens`."""
    res = res or summary()
    lines = []
    for key, label in (("today", "Today"), ("week", "Last 7 days"), ("month", "Last 30 days")):
        t = res[key]
        lines.append(f"{label + ':':14}{short(t['total']):>7} tokens"
                     f"   (in {short(t['input'])}, out {short(t['output'])}, "
                     f"cache {short(t['cache_read'] + t['cache_creation'])})")
    if res["projects_today"]:
        lines.append("")
        lines.append("Today by project:")
        for p in res["projects_today"]:
            lines.append(f"  {short(p['total']):>7}  {p['project']}")
    if len(res["tools_today"]) > 1:
        lines.append("Today by agent: " + ", ".join(f"{k} {short(v)}" for k, v in res["tools_today"].items()))
    return "\n".join(lines)
