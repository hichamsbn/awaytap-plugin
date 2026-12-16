"""Task queue, loops and Night shift for sessions without a terminal (the plugin, the desktop app, VS Code).

Those sessions can't be typed into, but Claude Code lets a Stop hook decide what happens when
a turn ends: answer {"decision": "block", "reason": "<text>"} and Claude carries on with that
text as its next instruction. So the next queued prompt goes out through the hook, as the turn
ends. What this can't do: start from idle. Nothing ends a turn while you aren't working, so a
loop or a night shift begins at the end of the turn you are in (or the next one you start).

The queue lives in the session's tracker (attach.py). A prompt sent this way shows in the
conversation as "Stop hook feedback: <text>".
"""
from __future__ import annotations

import time
from typing import Optional

from . import loops, night, plan, value
from . import state as st

QUEUE_MAX = 40
MAX_TEXT_LEN = 4000


def clean(text: str) -> str:
    text = "".join(ch for ch in str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ") if ch.isprintable())
    return " ".join(text.split())[:MAX_TEXT_LEN]


def handle_queue(meta: dict, req: dict) -> dict:
    """The `queue` request: list, clear, add, add_many (same contract as the launcher's)."""
    op = str(req.get("op") or "list")
    queue = meta.setdefault("queue", [])
    if op == "clear":
        meta["queue"] = queue = []
    elif op in ("add", "add_many"):
        raw = str(req.get("text", ""))
        texts = [clean(t) for t in (raw.split("\n") if op == "add_many" else [raw])]
        texts = [t for t in texts if t]
        if not texts:
            raise ValueError("empty text")
        if not plan.pro_active():
            raise ValueError("the task queue is part of Awaytap Pro (awaytap pro trial)")
        if len(queue) + len(texts) > QUEUE_MAX:
            raise ValueError(f"the queue is full ({QUEUE_MAX} tasks)")
        queue.extend(texts)
    elif op != "list":
        raise ValueError("unknown queue operation")
    return {"ok": True, "queue": list(queue), "waits_for_turn_end": True}


def next_prompt(meta: dict, notify=None) -> Optional[str]:
    """At a Stop event: the next prompt to send, or None. Handles the budget and Night shift progress."""
    queue = meta.get("queue") or []
    if not queue:
        return None
    if not plan.pro_active():
        meta["queue"] = []
        return None
    cap = value.over_budget()
    if cap:
        meta["queue"] = []
        if notify:
            notify("Awaytap: budget reached", f"Daily budget of {value.money(cap)} reached: the queue and loops are paused.")
        return None
    text = queue.pop(0)
    if meta.get("night"):
        night.note(meta["night"], "sent")
        meta["night_sent"] = meta.get("night_sent", 0) + 1
    return text


def start_due_night(meta: dict, session_id: str) -> bool:
    """A planned shift whose time has come is taken by this session; its prompts join the queue."""
    if meta.get("night") or meta.get("state") == st.ENDED:
        return False
    job = night.claim_due(session_id)
    if job is None:
        return False
    try:
        if not plan.pro_active():
            raise ValueError("Night shift is part of Awaytap Pro")
        prompts = loops.plan(job["loop"])
        if len(meta.setdefault("queue", [])) + len(prompts) > QUEUE_MAX:
            raise ValueError("the queue is full")
    except ValueError as e:
        if "Pro" in str(e):
            night.finish(job["id"], stopped=True, reason=str(e))
        else:
            night.defer(job["id"], 900)
        return False
    meta["night"], meta["night_sent"] = job["id"], 0
    meta["queue"].extend(clean(p) for p in prompts)
    return True
