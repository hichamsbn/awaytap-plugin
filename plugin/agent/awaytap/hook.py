"""`awaytap hook` : appelé par Claude Code à chaque hook, transmet l'événement au lanceur.

Règles :
- ne bloque jamais Claude (délai court, sort toujours avec le code 0) ;
- n'écrit rien sur la sortie standard (pour PermissionRequest, une sortie
  vide = « pas de décision », la boîte de dialogue normale s'affiche) ;
- ne transmet qu'un résumé : jamais le prompt, ni la réponse de Claude, ni le
  résultat des outils.
"""
from __future__ import annotations

import json
import os
import socket
import sys

from .registry import socket_path
from .state import HOOK_WAIT_MAX_S, hook_output, summarize_tool

HOOKS_FOR_CLAUDE = [
    "SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
    "PostToolUse", "Notification", "Stop", "SessionEnd",
]


# StopFailure (tour terminé sur une erreur d'API) n'existe que dans les Claude Code récents :
# on ne le déclare que si la version l'a (voir __main__.claude_argv), pour ne jamais gêner une
# version plus ancienne. Il sert au décompte « raté » (outcomes.py).
HOOK_STOP_FAILURE = "StopFailure"
STOP_FAILURE_MIN_VERSION = (2, 1, 100)


def claude_settings(hook_command: str, stop_failure: bool = False, statusline: str = "") -> dict:
    """Bloc `hooks` passé à `claude --settings` pour cette session uniquement."""
    def hooks(timeout, matcher=False):
        h = {"hooks": [{"type": "command", "command": hook_command, "timeout": timeout}]}
        return [dict(h, matcher="*") if matcher else h]

    out = {}
    for name in HOOKS_FOR_CLAUDE + ([HOOK_STOP_FAILURE] if stop_failure else []):
        if name == "PermissionRequest":
            out[name] = hooks(HOOK_WAIT_MAX_S + 10, matcher=True)  # peut attendre le bracelet
        else:
            out[name] = hooks(5, matcher="Tool" in name)
    if statusline:
        # Limit radar (usage.py): records rate_limits, then runs your own status line.
        return {"hooks": out, "statusLine": {"type": "command", "command": statusline, "padding": 0}}
    return {"hooks": out}


HOOKS_FOR_CODEX = [
    "SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
    "PostToolUse", "Stop", "Interrupt", "SessionEnd",
]


def codex_overrides(hook_command: str) -> list:
    """Arguments `-c hooks.<Événement>=[…]` pour `codex`, pour cette session seulement.

    Codex reprend le format des hooks de Claude Code (mêmes événements, mêmes champs
    sur stdin, même sortie pour PermissionRequest) — vérifié sur la v0.172. Le
    chemin de la commande est passé en chaîne TOML littérale ('…', sans échappement).
    """
    if "'" in hook_command:
        raise ValueError("incompatible hook path (apostrophe)")
    args = []
    for name in HOOKS_FOR_CODEX:
        timeout = HOOK_WAIT_MAX_S + 10 if name == "PermissionRequest" else 5
        matcher = 'matcher="*", ' if "Tool" in name or name == "PermissionRequest" else ""
        args += ["-c", f"hooks.{name}=[{{{matcher}hooks=[{{type=\"command\", "
                       f"command='{hook_command}', timeout={timeout}}}]}}]"]
    return args


def to_event(payload: dict) -> dict:
    name = payload.get("hook_event_name", "")
    event = {"type": "event", "event": name}
    if payload.get("session_id"):
        event["claude_session_id"] = payload["session_id"]
    if payload.get("transcript_path"):
        event["transcript_path"] = payload["transcript_path"]
    if name == "StopFailure":
        event["error"] = str(payload.get("error") or "")[:40]  # rate_limit, server_error… (resume.py)
    if name == "PermissionRequest":
        event["summary"] = summarize_tool(payload.get("tool_name", "?"), payload.get("tool_input"))
        # For Autopilot (rules and the local log, never synced): the tool and its target.
        tool_input = payload.get("tool_input") or {}
        event["tool"] = str(payload.get("tool_name") or "?")[:80]
        event["detail"] = str(tool_input.get("command") or tool_input.get("file_path") or tool_input.get("url")
                              or tool_input.get("pattern") or tool_input.get("path") or "")[:500]
        event["wait"] = True  # le lanceur peut garder la connexion ouverte jusqu'à la décision
    return event


def _send(session: str, event: dict) -> bytes:
    reply = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            s.connect(str(socket_path(session)))
            s.sendall(json.dumps(event).encode() + b"\n")
            if event.get("wait"):
                s.settimeout(HOOK_WAIT_MAX_S)  # attend la décision du bracelet
            while not reply.endswith(b"\n"):
                chunk = s.recv(1024)
                if not chunk:
                    break
                reply += chunk
    except OSError:
        pass  # Awaytap indisponible ou délai dépassé : Claude continue normalement
    return reply


def prompt_context(text: str) -> str:
    """Sortie de UserPromptSubmit qui ajoute `text` au contexte du prompt."""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                              "additionalContext": text}}, ensure_ascii=False)


def main(argv=None) -> int:
    """`awaytap hook` (sessions lancées par Awaytap) ou `awaytap hook --plugin` (hooks du plugin,
    pour toutes les autres sessions Claude Code)."""
    plugin_mode = "--plugin" in (argv or [])
    session = os.environ.get("AWAYTAP_SESSION")
    if plugin_mode and session:
        return 0  # session lancée par `awaytap claude` : ses propres hooks s'en chargent
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    if plugin_mode:
        from . import attach
        try:
            session = attach.ensure(payload)
        except OSError:
            session = None
    if payload.get("hook_event_name") == "UserPromptSubmit":
        from . import away
        try:
            back = away.on_prompt()
        except OSError:
            back = None
        if back:
            sys.stdout.write(prompt_context(back))
    if not session:
        return 0
    event = to_event(payload)
    if plugin_mode and event["event"] == "Stop":
        event["reply"] = True  # la file de tâches peut répondre par le prompt suivant (chain.py)
    reply = _send(session, event)
    if event.get("reply") and not event.get("wait"):
        try:
            text = json.loads(reply or b"{}").get("continue_with")
        except ValueError:
            text = None
        if text:
            sys.stdout.write(json.dumps({"decision": "block", "reason": text}, ensure_ascii=False))
        return 0
    if event.get("wait"):
        try:
            decision = json.loads(reply or b"{}").get("decision")
        except ValueError:
            decision = None
        sys.stdout.write(hook_output(decision))  # vide = la boîte normale s'affiche
    return 0
