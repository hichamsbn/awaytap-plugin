"""Awaytap plans: Free and Pro.

Free: the Apple Watch, the dashboard, the weekly recap.
Pro (€24.99 a month, or €19.99 a month billed yearly): Autopilot rules that
approve the requests you always approve, interruption insights, the full
history. A 14-day trial starts once per Mac, from the app or `awaytap pro trial`.

The plan is kept in ~/.awaytap/plan.json. Once billing is live the account's
plan comes from the server (see docs/ops/billing.md) and overrides this file.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .registry import awaytap_home

TRIAL_DAYS = 14
PRICE_MONTHLY = "€24.99"
PRICE_YEARLY_MONTHLY = "€19.99"
PRICE_YEARLY = "€239.88"
UPGRADE_URL = "https://awaytap.com/dashboard#/invite"  # invite a developer: a month of Pro each

PRO_FEATURES = [
    "Autopilot: rules approve the requests you always approve, the agent never stops for them",
    "Suggested rules from your own approvals, with a safety check on every request",
    "Interruption insights: how often and how long your agent waits, per project and per hour",
    "Time saved, measured every week",
    "Full history of answered requests",
    "Auto-resume: when Claude Code hits its usage limit, the session picks up again on its own once the limit resets",
    "Task queue: line up tasks, from the terminal or dictated on the Watch; each starts when the previous one is done",
    "Prompt loops: the prompts you repeat, saved once and run with one word, from the Mac or your wrist",
    "Night shift: plan a loop for tonight; it chains across usage limits and you wake up to the report",
    "Value and budget: your tokens at API prices, and a daily budget that pauses loops",
]


def _path() -> Path:
    return awaytap_home() / "plan.json"


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _server_path() -> Path:
    return awaytap_home() / "account_plan.json"


def server_cache() -> dict:
    """Ce que le compte a dit la dernière fois (cloud.refresh_plan) : {device, checked_at, pro_until}."""
    try:
        data = json.loads(_server_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_server_cache(data: dict) -> None:
    path = _server_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _account_pro_until() -> float:
    """Fin du Pro donné par le compte, si ce Mac y est connecté. 0 sinon."""
    cached = server_cache()
    try:
        from . import cloud
        creds = cloud.load_credentials()
    except (ImportError, OSError, ValueError):
        creds = None
    if not creds or not cached.get("device") or cached.get("device") != cloud.device_key(creds):
        return 0.0  # pas connecté, ou lu pour un autre appareil : ça ne compte pas
    try:
        return float(cached.get("pro_until") or 0)
    except (TypeError, ValueError):
        return 0.0


def status(now: float = 0.0) -> dict:
    now = now or time.time()
    data = _load()
    # Le Pro vient du compte (serveur), jamais d'une ligne écrite dans plan.json.
    until = _account_pro_until()
    if until > now:
        return {"plan": "pro", "active": True, "days_left": max(1, round((until - now) / 86400)),
                "trial_used": bool(data.get("trial_started")), "source": "account"}
    started = data.get("trial_started")
    if started:
        left = TRIAL_DAYS - (now - started) / 86400
        if left > 0:
            return {"plan": "trial", "active": True, "days_left": max(1, round(left)), "trial_used": True}
        return {"plan": "free", "active": False, "days_left": 0, "trial_used": True}
    return {"plan": "free", "active": False, "days_left": None, "trial_used": False}


def pro_active() -> bool:
    return status()["active"]


def start_trial() -> dict:
    data = _load()
    if data.get("trial_started"):
        raise ValueError("the free trial was already used on this Mac")
    data["trial_started"] = time.time()
    _save(data)
    return status()


def offer() -> dict:
    return {"monthly": PRICE_MONTHLY, "yearly_monthly": PRICE_YEARLY_MONTHLY, "yearly": PRICE_YEARLY,
            "trial_days": TRIAL_DAYS, "features": PRO_FEATURES, "upgrade_url": UPGRADE_URL}
