"""Prompt loops (Pro): the prompts you type again and again, saved once and run on their own.

    awaytap loop new polish "Make the design better" "Make it more minimalist" "Improve the onboarding"
    awaytap loop run polish --rounds 3      # 9 prompts, each sent when the previous one is done
    awaytap loop stop

A loop runs through the session's task queue (launcher.py), so each prompt waits for the agent
to finish the one before. From the wrist: dictate "loop polish" (or tap it on the Watch),
or text "@a loop polish" with `awaytap messages`.

Saved in ~/.awaytap/loops.json. Nothing leaves the Mac.
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Optional

from .registry import awaytap_home

last_waits_for_turn_end = False
MAX_PROMPTS = 10
MAX_ROUNDS = 10
MAX_SENT = 40          # prompts queued by one run: a loop never runs away
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")

# Shown the first time, and saved if you run it: a starting point, yours to change.
STARTER = {"polish": {"prompts": ["Make the design better.",
                                  "Make it more minimalist: remove what isn't needed.",
                                  "Make the onboarding better."],
                      "rounds": 1}}


class LoopError(ValueError):
    pass


def _path():
    return awaytap_home() / "loops.json"


def load() -> Dict[str, dict]:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for name, loop in data.items():
        if NAME.match(str(name)) and isinstance(loop, dict) and isinstance(loop.get("prompts"), list):
            prompts = [str(p) for p in loop["prompts"] if str(p).strip()][:MAX_PROMPTS]
            if prompts:
                out[name] = {"prompts": prompts, "rounds": _rounds(loop.get("rounds", 1))}
    return out


def available() -> Dict[str, dict]:
    """Your loops, or the starter one while you have none."""
    return load() or dict(STARTER)


def _rounds(value) -> int:
    try:
        return max(1, min(int(value), MAX_ROUNDS))
    except (TypeError, ValueError):
        return 1


def _write(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def clean_name(name: str) -> str:
    n = re.sub(r"[^a-z0-9-]+", "-", (name or "").strip().lower()).strip("-")
    if not NAME.match(n):
        raise LoopError("a loop name is a short word: letters, digits and dashes (e.g. polish)")
    return n


def save(name: str, prompts: List[str], rounds: int = 1) -> dict:
    name = clean_name(name)
    prompts = [" ".join(p.split()) for p in prompts if p and p.strip()]
    if not prompts:
        raise LoopError("give at least one prompt")
    if len(prompts) > MAX_PROMPTS:
        raise LoopError(f"at most {MAX_PROMPTS} prompts in a loop")
    data = load()
    data[name] = {"prompts": prompts, "rounds": _rounds(rounds)}
    _write(data)
    return data[name]


def remove(name: str) -> bool:
    data = load()
    if clean_name(name) not in data:
        return False
    del data[clean_name(name)]
    _write(data)
    return True


def get(name: str) -> dict:
    loops = available()
    n = clean_name(name)
    if n not in loops:
        names = ", ".join(sorted(loops)) or "none yet"
        raise LoopError(f"no loop named {n} (yours: {names})")
    return loops[n]


def plan(name: str, rounds: Optional[int] = None) -> List[str]:
    """The prompts to queue, in order."""
    loop = get(name)
    n = _rounds(rounds if rounds is not None else loop["rounds"])
    out = loop["prompts"] * n
    if len(out) > MAX_SENT:
        raise LoopError(f"that's {len(out)} prompts: at most {MAX_SENT} in one run")
    return out


def start(name: str, session_id: Optional[str] = None, rounds: Optional[int] = None) -> int:
    """Queues the loop in a session (the current one by default). Returns the number of prompts.
    `last_waits_for_turn_end` says if the session can only start it when its turn ends (no terminal)."""
    from . import inject
    prompts = plan(name, rounds)
    if clean_name(name) not in load() and clean_name(name) in STARTER:
        save(clean_name(name), STARTER[clean_name(name)]["prompts"], STARTER[clean_name(name)]["rounds"])
    res = inject.queue("add_many", "\n".join(prompts), session_id)
    global last_waits_for_turn_end
    last_waits_for_turn_end = bool(res.get("waits_for_turn_end"))
    return len(prompts) if res.get("ok") else 0


_SPOKEN = re.compile(r"^\s*(?:run\s+|start\s+|lance\s+(?:la\s+)?)?(?:loop|boucle)\s+([\w-]+)\s*[.!]?\s*$", re.I)


def from_text(text: str) -> Optional[str]:
    """'loop polish', 'Boucle polish.', 'run loop polish' → 'polish' if that loop exists."""
    m = _SPOKEN.match(text or "")
    if not m:
        return None
    try:
        name = clean_name(m.group(1))
    except LoopError:
        return None
    return name if name in available() else None


def names() -> List[str]:
    return sorted(available())[:8]


def dispatch(text: str, session_id: str) -> Optional[str]:
    """Dictated or texted 'loop polish': queues the loop and returns a short reply.
    None if the text isn't a loop command (it is then typed as usual)."""
    name = from_text(text)
    if name is None:
        return None
    try:
        n = start(name, session_id)
    except LoopError as e:
        return f"Loop not started: {e}"
    if last_waits_for_turn_end:
        return f"Loop {name} queued: {n} prompts, they start when the current turn ends."
    return f"Loop {name} started: {n} prompts, one after the other."
