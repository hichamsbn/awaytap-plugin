"""Client : parle à une session lancée via Awaytap (texte, actions, état)."""
from __future__ import annotations

import json
import socket
from typing import Optional

from . import registry


class InjectError(Exception):
    pass


def _target(session_id: Optional[str]) -> dict:
    meta = registry.find(session_id) if session_id else registry.current()
    if meta is None:
        raise InjectError(
            f"Session not found: {session_id}" if session_id
            else "No Awaytap session running. Start one first with `awaytap claude` in a terminal."
        )
    return meta


def request(payload: dict, session_id: Optional[str] = None) -> dict:
    meta = _target(session_id)
    if registry.is_outdated(meta):
        raise InjectError(registry.OUTDATED_MESSAGE)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(3)
        try:
            s.connect(meta["socket"])
            s.sendall(json.dumps(payload).encode() + b"\n")
            reply = s.makefile().readline()
        except OSError as e:
            raise InjectError(f"Session {meta['id']} injoignable : {e}") from e
    result = json.loads(reply or '{"ok": false, "error": "no reply"}')
    if not result.get("ok"):
        raise InjectError(result.get("error", "refused"))
    return result


def send(text: str, session_id: Optional[str] = None, submit: bool = True) -> dict:
    return request({"type": "inject", "text": text, "submit": submit}, session_id)


def action(name: str, session_id: Optional[str] = None, via: str = "awaytap") -> dict:
    """approve / deny / stop — refusé par la session si son état ne le permet pas.
    `via` : d'où vient la réponse (watch, relay, imessage…), pour compter celles données loin du clavier."""
    return request({"type": "action", "action": name, "via": via}, session_id)


def status(session_id: Optional[str] = None) -> dict:
    return request({"type": "status"}, session_id)


def queue(op: str = "list", text: str = "", session_id: Optional[str] = None) -> dict:
    """Task queue (Pro): add a task sent when the current one is done, list, or clear."""
    return request({"type": "queue", "op": op, "text": text}, session_id)
