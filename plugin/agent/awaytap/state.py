"""État d'une session, déduit des hooks de Claude Code.

États :
  starting    lancée, Claude pas encore prêt
  idle        Claude attend ton prompt
  working     Claude travaille
  permission  Claude attend que tu valides une action (outil + commande dans `pending`)
  limited     limite d'usage atteinte : attend sa réouverture (resume.py), puis reprend seul (Pro)
  ended       session terminée

Les hooks sont envoyés par `awaytap hook` (voir hook.py), configurés pour la
session seulement via `claude --settings` : la configuration globale de
l'utilisateur n'est jamais modifiée.
"""
from __future__ import annotations

import json
import os
from typing import Optional, Tuple

STARTING, IDLE, WORKING, PERMISSION, ENDED = "starting", "idle", "working", "permission", "ended"
LIMITED = "limited"

# Actions autorisées et état requis. Rien d'autre n'est accepté.
ACTIONS = {
    "approve": (PERMISSION,),
    "deny": (PERMISSION,),
    "stop": (WORKING, PERMISSION),
}
# Touches envoyées à Claude Code pour chaque action (mesuré sur la v2.1.33x :
# la boîte de permission a « 1. Yes » sélectionné par défaut ; Échap = refuser
# ou interrompre).
ACTION_KEYS = {"approve": b"\r", "deny": b"\x1b", "stop": b"\x1b"}
# État après l'action, en attendant le prochain hook.
ACTION_NEXT = {"approve": WORKING, "deny": IDLE, "stop": IDLE}

# Voie officielle : quand le hook PermissionRequest attend, la décision lui est
# renvoyée (format mesuré sur Claude Code 2.1.33x) au lieu de taper une touche.
HOOK_DECISIONS = {"approve": "allow", "deny": "deny", "stop": "deny"}
DENY_MESSAGE = "Denied from Awaytap."

# Le hook n'attend le bracelet que si tu n'as pas tapé au clavier depuis ce délai :
# sinon la boîte de dialogue s'affiche tout de suite (Claude ne l'affiche pas
# tant que le hook tourne).
KEYBOARD_IDLE_S = 30.0
# Durée max d'attente du bracelet (le hook a un timeout de 600 s dans --settings).
HOOK_WAIT_MAX_S = 590


def keyboard_idle_s() -> float:
    try:
        return float(os.environ.get("AWAYTAP_KEYBOARD_IDLE_S", KEYBOARD_IDLE_S))
    except ValueError:
        return KEYBOARD_IDLE_S


def hook_decisions_enabled() -> bool:
    return os.environ.get("AWAYTAP_HOOK_DECISIONS", "1") != "0"


def hook_output(decision: Optional[str]) -> str:
    """Sortie standard du hook PermissionRequest ; vide = pas de décision (boîte normale)."""
    if decision == "allow":
        body = {"behavior": "allow"}
    elif decision == "deny":
        body = {"behavior": "deny", "message": DENY_MESSAGE}
    else:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": body}},
                      ensure_ascii=False)

MAX_SUMMARY = 200


def summarize_tool(tool_name: str, tool_input: Optional[dict]) -> str:
    """Résumé court et lisible de ce que Claude veut faire (pour le bandeau / le bracelet)."""
    tool_input = tool_input or {}
    detail = (tool_input.get("command") or tool_input.get("file_path") or tool_input.get("url")
              or tool_input.get("pattern") or tool_input.get("description") or "")
    text = f"{tool_name} · {detail}" if detail else tool_name
    text = " ".join(str(text).split())
    return text[:MAX_SUMMARY]


def apply_event(state: str, event: dict) -> Tuple[str, Optional[str]]:
    """Nouvel état (et action en attente éventuelle) après un hook."""
    name = event.get("event")
    if name == "SessionStart":
        return IDLE, None
    if name == "UserPromptSubmit":
        return WORKING, None
    if name in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "SubagentStop"):
        return WORKING, None
    if name == "PermissionRequest":
        return PERMISSION, event.get("summary") or "action"
    if name in ("Stop", "StopFailure", "Interrupt"):  # Interrupt : propre à Codex (Échap pendant un tour)
        return IDLE, None
    if name == "SessionEnd":
        return ENDED, None
    if name == "Notification":
        # « Claude is waiting for your input » après un long silence : ne change
        # rien si une permission est en attente.
        return (state, None) if state == PERMISSION else (IDLE, None)
    return state, None


def check_action(action: str, state: str) -> Optional[str]:
    """None si l'action est permise dans cet état, sinon le message d'erreur."""
    if action not in ACTIONS:
        return f"unknown action: {action} (allowed: {', '.join(ACTIONS)})"
    if state not in ACTIONS[action]:
        labels = {IDLE: "is waiting for your prompt", WORKING: "is working", PERMISSION: "is waiting for a permission",
                  STARTING: "is starting", ENDED: "has ended", LIMITED: "is at its usage limit"}
        return f"can't {action}: the session {labels.get(state, state)}"
    return None


def check_inject(state: str) -> Optional[str]:
    if state == PERMISSION:
        return "the agent is waiting for a permission: approve or deny it first"
    if state == ENDED:
        return "the session has ended"
    return None
