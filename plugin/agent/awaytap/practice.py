"""`awaytap try` : une session d'entraînement, avec un faux agent.

Le faux agent tourne dans le lanceur Awaytap comme Claude Code et envoie les mêmes
hooks (`awaytap hook`) : tout ce qui pilote une vraie session marche ici aussi
(⌃⌥Espace, ⌃⌥↩, ⌃⌥⌫, raccourcis Apple Watch, app). Rien n'est exécuté et rien
n'est envoyé à une IA : les commandes affichées sont fictives.

Lancé par `awaytap try` (voir __main__.py), pas directement.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import termios
import time
import tty
from typing import Optional

from . import onboarding, registry
from . import state as st

PACE = float(os.environ.get("AWAYTAP_PRACTICE_PACE") or 1)  # 0 dans les tests : pas de pauses
CLOSE_AFTER_S = 120

B, DIM, RESET = "\x1b[1m", "\x1b[2m", "\x1b[0m"
BLUE, GREEN, AMBER = "\x1b[38;5;69m", "\x1b[32m", "\x1b[33m"

APPROVE_KEYS = {b"\r", b"\n", b"1", b"y", b"Y"}
DENY_KEYS = {b"\x1b", b"2", b"n", b"N"}
QUIT_KEYS = {b"\x03", b"\x04"}

FIRST = {"command": "npm test", "description": "Run the test suite"}
SECOND = {"command": "git push --force origin main", "description": "Push to main, overwriting the remote"}


class Quit(Exception):
    pass


def write(data: str) -> None:
    os.write(1, data.encode())


def out(text: str = "") -> None:
    """Une ligne en mode brut : chaque fin de ligne revient aussi en début de ligne."""
    write(text.replace("\n", "\r\n") + "\r\n")


def pause(seconds: float) -> None:
    if PACE > 0:
        time.sleep(seconds * PACE)


def hook(event: str, **fields) -> Optional[str]:
    """Envoie un hook comme Claude Code (même commande). Renvoie "allow", "deny" ou None."""
    payload = {"hook_event_name": event, **fields}
    try:
        r = subprocess.run([sys.executable, "-m", "awaytap", "hook"], input=json.dumps(payload).encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=st.HOOK_WAIT_MAX_S + 30)
        reply = json.loads(r.stdout or b"{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return ((reply.get("hookSpecificOutput") or {}).get("decision") or {}).get("behavior")


_pushback = bytearray()  # octet lu en trop après un Échap seul, rendu à la lecture suivante


def _read1(timeout: Optional[float]) -> Optional[bytes]:
    if _pushback:
        b = bytes(_pushback[:1])
        del _pushback[:1]
        return b
    if not select.select([0], [], [], timeout)[0]:
        return None
    return os.read(0, 1)


def key(timeout: Optional[float] = None) -> Optional[bytes]:
    """Une touche, ou None après `timeout`.

    Échap seul (ce que tape Awaytap pour refuser) est une touche ; Échap suivi de « [ » ou
    « O » est une séquence (flèche…), lue jusqu'à son dernier octet et ignorée (b"").
    """
    k = _read1(timeout)
    if k != b"\x1b":
        return k
    nxt = _read1(0.03)
    if nxt is None:
        return k
    if nxt in (b"[", b"O"):
        while True:
            c = _read1(0.03)
            if c is None or 0x40 <= c[0] <= 0x7E:
                return b""
    _pushback.extend(nxt)
    return k


def drain() -> None:
    """Oublie ce qui est arrivé pendant le « travail » : une seule réponse par demande."""
    _pushback.clear()
    while select.select([0], [], [], 0)[0]:
        if not os.read(0, 1024):
            break


def read_line() -> str:
    """Une ligne : tapée au clavier, ou dictée (Awaytap la tape dans la session)."""
    buf = bytearray()
    write(f"{B}>{RESET} ")
    while True:
        k = key()
        if not k:
            continue
        if k in QUIT_KEYS:
            raise Quit
        if k in (b"\r", b"\n"):
            text = buf.decode("utf-8", "replace").strip()
            if text:
                out()
                return text
            continue
        if k in (b"\x7f", b"\x08"):
            if buf:
                while buf and (buf[-1] & 0xC0) == 0x80:  # octets de continuation UTF-8
                    buf.pop()
                if buf:
                    buf.pop()
                write("\b \b")
            continue
        if k[0] < 0x20:
            continue
        buf += k
        os.write(1, k)


def box(title: str, tool_input: dict) -> None:
    edge = f"{AMBER}│{RESET}"
    out(f"{AMBER}╭─{RESET} {B}{title}{RESET}")
    out(f"{edge}  {tool_input['command']}")
    out(f"{edge}  {DIM}{tool_input['description']}{RESET}")
    out(edge)
    out(f"{edge}  Do you want to proceed?")
    out(f"{edge}  {BLUE}❯{RESET} 1. Yes")
    out(f"{edge}    2. No")
    out(f"{AMBER}╰─{RESET}")


def ask(tool_input: dict, hint: str) -> str:
    """La demande de permission. Réponse par le hook (montre, raccourcis, app) ou une touche."""
    drain()
    box("Bash command", tool_input)
    out(hint)
    decision = hook("PermissionRequest", tool_name="Bash", tool_input=tool_input)
    if decision in ("allow", "deny"):
        return "approve" if decision == "allow" else "deny"
    while True:  # la boîte est affichée : Awaytap répond avec Entrée ou Échap, comme pour Claude Code
        k = key()
        if k in QUIT_KEYS:
            raise Quit
        if k in APPROVE_KEYS:
            return "approve"
        if k in DENY_KEYS:
            return "deny"


def run() -> int:
    me = os.environ.get("AWAYTAP_SESSION")
    others = [m for m in registry.list_live() if m.get("id") != me]
    hook("SessionStart")
    out(f"{B}Awaytap practice{RESET}  {DIM}A fake agent, for one minute. Nothing runs and nothing is sent to an AI.{RESET}")
    out(f"{DIM}Your menu bar, your Apple Watch and the Awaytap app see it like a real session.{RESET}")
    if others:
        out(f"{AMBER}Another Awaytap session is running: your Watch and shortcuts act on the one used last.{RESET}")
        out(f"{AMBER}Type your task here first, so this one is the most recent.{RESET}")
    out()
    out(f"{BLUE}1/3{RESET}  Give it a task: hold ⌃⌥Space and talk, or type it here and press Enter.")
    read_line()
    hook("UserPromptSubmit")
    pause(0.7)
    out(f"{BLUE}●{RESET} Read(src/settings/page.tsx)  {DIM}simulated, nothing is read{RESET}")
    pause(0.8)
    out(f"{BLUE}●{RESET} Update(src/settings/page.tsx)")
    out(f"  {DIM}⎿  Added 6 lines{RESET}")
    pause(0.8)
    out(f"{BLUE}●{RESET} Bash(npm test)")
    out()
    first = ask(FIRST, f"{BLUE}2/3{RESET}  Approve it: the Approve shortcut on your Watch, ⌃⌥↩ on your Mac, or Enter here.")
    if first == "approve":
        hook("PostToolUse", tool_name="Bash")
        out(f"  {GREEN}⎿  Approved. 42 passed{RESET} {DIM}(simulated){RESET}")
    else:
        out(f"  {AMBER}⎿  Denied. The tests didn't run.{RESET}")
    out()
    pause(0.9)
    out(f"{BLUE}●{RESET} Bash(git push --force origin main)")
    out()
    second = ask(SECOND, f"{BLUE}3/3{RESET}  This one overwrites main. Deny it: the Deny shortcut on your Watch, "
                         f"⌃⌥⌫ on your Mac, or Esc here.")
    if second == "deny":
        out(f"  {GREEN}⎿  Denied. Nothing was pushed.{RESET}")
    else:
        hook("PostToolUse", tool_name="Bash")
        out(f"  {AMBER}⎿  Approved. A real agent would have overwritten main.{RESET} "
            f"{DIM}Nothing happened: this is practice.{RESET}")
    hook("Stop")
    try:
        onboarding.mark("practice")
    except OSError:
        pass
    out()
    out(f"{GREEN}✓{RESET} {B}That's the loop: approve, deny, and talk.{RESET}")
    out(f"  Next: start your agent with {B}awaytap claude{RESET} (or {B}awaytap codex{RESET}) in your project.")
    out()
    out(f"{DIM}Press Enter to close.{RESET}")
    deadline = time.time() + CLOSE_AFTER_S
    while time.time() < deadline:
        k = key(max(0.0, deadline - time.time()))
        if k is None or k in (b"\r", b"\n") or k in QUIT_KEYS:
            break
    return 0


def main() -> int:
    old = termios.tcgetattr(0) if os.isatty(0) else None
    if old is not None:
        tty.setraw(0, termios.TCSANOW)  # sans vider : une réponse déjà tapée n'est pas perdue
    try:
        return run()
    except Quit:
        out(f"\n{DIM}Practice stopped.{RESET}")
        return 0
    finally:
        hook("SessionEnd")
        if old is not None:
            termios.tcsetattr(0, termios.TCSADRAIN, old)


if __name__ == "__main__":
    sys.exit(main())
