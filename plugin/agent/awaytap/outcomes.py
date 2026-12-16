"""Outcomes: what worked and what didn't, as counts only.

Every turn and every answer sent from the wrist or the Mac is counted on this Mac
(~/.awaytap/outcomes.jsonl, plus the permission log of autopilot.py). Awaytap shows
the totals per day, never the text of a prompt, a command or a path:

  done      the agent finished the turn
  failed    the turn ended on an error (rate limit, API error…)
  stopped   you stopped the agent from the wrist, the phone or the keyboard
  sent      a prompt typed into a session through Awaytap (voice, shortcut)
  refused   an approve / deny / prompt Awaytap refused (nothing was waiting)
  approved, denied, auto   answers to permission requests (autopilot.py's log)
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from . import autopilot
from .registry import awaytap_home

KINDS = ("done", "failed", "stopped", "sent", "refused", "approved", "denied", "auto")
LOCAL_KINDS = ("done", "failed", "stopped", "sent", "refused")
PERMISSION_KINDS = {"approve": "approved", "deny": "denied", "stop": "denied", "auto": "auto"}
MAX_LOG_LINES = 50000
KEEP_DAYS = 35


def _log_path() -> Path:
    return awaytap_home() / "outcomes.jsonl"


def source_of(tool: Optional[str]) -> str:
    return "codex" if str(tool or "").startswith("codex") else "claude_code"


def record(kind: str, project: str, tool: Optional[str], ts: Optional[float] = None) -> None:
    """Adds one outcome. Never raises: counting must never get in the agent's way."""
    if kind not in LOCAL_KINDS:
        return
    try:
        path = _log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        line = json.dumps({"ts": round(ts or time.time(), 1), "project": project, "source": source_of(tool),
                           "kind": kind}, ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if new:
            os.chmod(path, 0o600)
        if path.stat().st_size > MAX_LOG_LINES * 150:
            lines = path.read_text(encoding="utf-8").splitlines()[-MAX_LOG_LINES:]
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
    except OSError:
        pass


def _entries(since: float) -> Iterable[dict]:
    try:
        with open(_log_path(), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("kind") in LOCAL_KINDS and (e.get("ts") or 0) >= since:
                    yield e
    except OSError:
        return


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def daily_counts(days: int = KEEP_DAYS, now: Optional[float] = None,
                 excluded: Optional[Callable[[str], bool]] = None) -> List[dict]:
    """[{day, source, kind, n}] for the last `days` days, from both logs. Excluded projects are left out."""
    now = now or time.time()
    since = now - days * 86400
    counts: Counter = Counter()
    for e in _entries(since):
        if excluded and excluded(e.get("project") or ""):
            continue
        counts[(_day(e["ts"]), e.get("source") or "claude_code", e["kind"])] += 1
    for e in autopilot.load_log(since):
        kind = PERMISSION_KINDS.get(str(e.get("outcome")))
        if kind is None or (excluded and excluded(e.get("project") or "")):
            continue
        counts[(_day(e.get("ts") or 0), source_of(e.get("agent")), kind)] += 1
    return [{"day": d, "source": s, "kind": k, "n": n} for (d, s, k), n in sorted(counts.items())]


def summarize(rows: Iterable[dict]) -> Dict[str, int]:
    total: Counter = Counter()
    for r in rows:
        total[r["kind"]] += int(r["n"])
    return {k: total.get(k, 0) for k in KINDS}
