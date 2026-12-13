"""Mode absent : « je pars », dit depuis Claude Code (/awaytap:away) ou le terminal (`awaytap away`).

Tant qu'il est actif, les demandes de permission de toutes les sessions suivies par Awaytap
attendent la réponse du poignet (montre, iPhone), même si le Mac vient d'être touché.
Il s'arrête tout seul au premier prompt tapé dans une session (tu es revenu), et ce prompt
reçoit alors un court bilan de ce qui s'est passé pendant ton absence, tiré du journal
Autopilot local. Rien de tout cela ne quitte le Mac.

Fichier : ~/.awaytap/away.json  {"since": horodatage}
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import List, Optional

from . import autopilot, registry

# Le prompt qui lance /awaytap:away passe lui-même par UserPromptSubmit : un prompt tapé dans
# ce délai ne compte pas comme un retour.
GRACE_S = 20.0


def _path() -> Path:
    return registry.awaytap_home() / "away.json"


def since() -> Optional[float]:
    try:
        value = json.loads(_path().read_text()).get("since")
        return float(value) if value else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def active() -> bool:
    return since() is not None


def turn_on(now: Optional[float] = None) -> float:
    """Active le mode absent (garde l'heure de départ s'il l'était déjà)."""
    start = since() or (now if now is not None else time.time())
    registry.run_dir()  # crée ~/.awaytap en 0700
    path = _path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"since": start}))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return start


def turn_off() -> Optional[float]:
    """Désactive le mode absent ; renvoie l'heure de départ s'il était actif."""
    start = since()
    try:
        _path().unlink()
    except FileNotFoundError:
        pass
    return start


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def summary(start: float, end: float, entries: List[dict]) -> str:
    """Bilan en une phrase des demandes de permission entre `start` et `end`."""
    approved = denied = stopped = auto = at_mac = 0
    for e in entries:
        outcome, via = e.get("outcome"), e.get("via")
        if outcome == "auto":
            auto += 1
        elif via == "terminal":
            at_mac += 1
        elif outcome == "approve":
            approved += 1
        elif outcome == "deny":
            denied += 1
        elif outcome == "stop":
            stopped += 1
    parts = []
    if approved:
        parts.append(f"{_plural(approved, 'request')} approved from the wrist")
    if denied:
        parts.append(f"{denied} denied from the wrist")
    if stopped:
        parts.append(f"{stopped} stopped from the wrist")
    if auto:
        parts.append(f"{auto} approved by Autopilot rules")
    if at_mac:
        parts.append(f"{at_mac} answered at the Mac")
    head = (f"Awaytap: the user was away from the Mac for {_duration(end - start)} "
            f"(since {time.strftime('%H:%M', time.localtime(start))}).")
    if not parts:
        body = " No Claude Code session asked for a permission meanwhile."
    else:
        body = " Meanwhile: " + ", ".join(parts) + "."
    return head + body + " Mention this in one short line before answering, then answer the prompt as usual."


def on_prompt(now: Optional[float] = None) -> Optional[str]:
    """Appelé à chaque UserPromptSubmit : si l'absence est finie, l'arrête et renvoie le bilan."""
    now = time.time() if now is None else now
    start = since()
    if start is None or now - start < GRACE_S:
        return None
    turn_off()
    try:
        entries = [e for e in autopilot.load_log(since=start) if e.get("ts", 0) <= now]
    except OSError:
        entries = []
    return summary(start, now, entries)
