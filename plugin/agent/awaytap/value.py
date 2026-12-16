"""What your subscription is worth: your tokens, priced as if you had paid the API.

A Claude Pro/Max plan costs the same however much you use it. This turns the tokens in your
local transcripts into the dollars the same usage would cost on the pay-as-you-go API.
It's an estimate: list prices of Anthropic's API (USD per million tokens, checked December 2026),
tokens split between models by their share of the session's messages, short-context rates.
Only Claude Code sessions are priced (Codex bills differently).

Budget: `awaytap budget 25` pauses a loop or a night shift when today's API-equivalent usage
reaches $25, and tells you. It never touches a prompt you type yourself.
"""
from __future__ import annotations

import json
import os
import time
from typing import Dict, List, Optional

from . import history, tokens
from .registry import awaytap_home

# USD per million tokens: input, output, cache read, cache write (5 min).
PRICES = {
    "opus": (4.0, 20.0, 0.20, 5.0),      # Claude Opus 5.5
    "sonnet": (2.0, 10.0, 0.10, 2.5),    # Claude Sonnet 5.5
    "haiku": (0.10, 0.50, 0.01, 0.125),  # Claude Haiku 5.5, prompts up to 100K tokens
}
PRICE_AS_OF = "2026-12"
CACHE_S = 60
_cache: Dict[str, object] = {"at": 0.0, "value": None}


def family(model: str) -> Optional[str]:
    m = (model or "").lower()
    for name in PRICES:
        if name in m:
            return name
    return None  # fable, gpt-*, unknown: not priced


def session_cost(s: dict) -> float:
    """API-equivalent dollars of one Claude Code session."""
    if s.get("source") == "codex":
        return 0.0
    models = {m: n for m, n in (s.get("models") or {}).items() if family(m)}
    if not models:
        return 0.0
    total = sum(models.values())
    t = s.get("tokens") or {}
    cost = 0.0
    for model, n in models.items():
        p, share = PRICES[family(model)], n / total
        cost += share * (int(t.get("input") or 0) * p[0] + int(t.get("output") or 0) * p[1]
                         + int(t.get("cache_read") or 0) * p[2] + int(t.get("cache_creation") or 0) * p[3]) / 1e6
    return cost


def summary(sessions: Optional[List[dict]] = None, now: Optional[float] = None) -> dict:
    now = now or time.time()
    sessions = history.load_sessions() if sessions is None else sessions
    edges = {"today": tokens._day_start(now), "week": tokens._day_start(now, 6), "month": tokens._day_start(now, 29)}
    out = {k: 0.0 for k in edges}
    for s in sessions:
        last = float(s.get("ended_at") or s.get("started_at") or 0)
        c = session_cost(s)
        for k, edge in edges.items():
            if last >= edge:
                out[k] += c
    return {k: round(v, 2) for k, v in out.items()}


def today_cost(now: Optional[float] = None) -> float:
    now = now or time.time()
    if _cache["value"] is not None and now - float(_cache["at"]) < CACHE_S:
        return float(_cache["value"])
    try:
        v = summary(now=now)["today"]
    except Exception:
        v = float(_cache["value"] or 0)
    _cache.update(at=now, value=v)
    return v


def money(v: float) -> str:
    return f"${v:,.0f}" if v >= 100 else f"${v:,.2f}"


# --- budget ------------------------------------------------------------------------------

def _path():
    return awaytap_home() / "budget.json"


def budget() -> Optional[float]:
    try:
        v = float(json.loads(_path().read_text()).get("daily_usd"))
        return v if v > 0 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def set_budget(daily_usd: Optional[float]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"daily_usd": daily_usd}))
    os.replace(tmp, path)


def over_budget(now: Optional[float] = None) -> Optional[float]:
    """The budget if today's usage has reached it, else None."""
    b = budget()
    return b if b and today_cost(now) >= b else None


def describe() -> str:
    s = summary()
    b = budget()
    lines = [f"Today:        {money(s['today']):>9}   at API prices",
             f"Last 7 days:  {money(s['week']):>9}",
             f"Last 30 days: {money(s['month']):>9}",
             "",
             f"Estimate from Anthropic's API list prices ({PRICE_AS_OF}); Claude Code sessions only.",
             "Your plan costs the same however much you use it: the difference is what it gives you."]
    lines.append(f"Daily budget: {money(b)} (loops and night shifts pause when it is reached)" if b
                 else "Daily budget: none. Set one: awaytap budget 25")
    return "\n".join(lines)
