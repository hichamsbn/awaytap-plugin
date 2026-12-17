"""Agents sans hooks (Gemini CLI, Aider) : Awaytap lit leur écran pour voir les demandes de permission.

Claude Code et Codex préviennent Awaytap par leurs hooks (hook.py). Gemini CLI et Aider, eux, ne
font qu'afficher une question dans le terminal. Le lanceur tient déjà ce terminal (launcher.py) :
on regarde la sortie (codes couleur retirés) et, quand la question de confirmation apparaît, la
session passe en « permission ». Approuver ou refuser depuis le poignet tape la touche que l'outil
attend, exactement comme si tu l'avais tapée.

Textes et touches relevés dans le code source de chaque outil (décembre 2026) :
- Gemini CLI (packages/cli/src/ui/components/messages/ToolConfirmationMessage.tsx) :
  « Allow execution of [Shell]? », « Apply this change? », « Do you want to proceed? ».
  « 1 » choisit la première option (« Allow once »), Échap répond « No, suggest changes ».
- Aider (aider/io.py, confirm_ask) : « <question> (Y)es/(N)o … [Yes]: ». « y » + Entrée ou « n » + Entrée.

Ce que l'écran ne dit pas de façon fiable n'est pas deviné : la commande exacte n'est pas
extraite (l'explication sur le poignet dit alors « Runs a command · check it »).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Pattern, Tuple

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]|[\x00-\x08\x0b-\x1f\x7f]")
TAIL_MAX = 6000          # caractères gardés : assez pour une boîte de dialogue entière
COOLDOWN_S = 1.5         # après une réponse, l'écran met un instant à effacer la question


def clean(data: bytes) -> str:
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return _ANSI.sub("", text)


@dataclass
class Profile:
    name: str                       # nom de la commande : `awaytap <name>`
    label: str                      # nom affiché
    binary: str                     # programme à lancer
    install: str                    # comment l'installer, si absent
    prompts: List[Tuple[Pattern, str]]   # (question, outil) : l'outil sert à l'explication et à Autopilot
    keys: Dict[str, bytes]          # approve / deny / stop
    idle: Optional[Pattern] = None  # l'outil attend ton prompt (fin de l'écran)
    idle_after_s: float = 0.0       # sinon : plus rien n'arrive depuis ce délai → en attente
    at_end: bool = False            # la question doit être tout à la fin de l'écran (invite de saisie)


PROFILES: Dict[str, Profile] = {
    "gemini": Profile(
        name="gemini", label="Gemini CLI", binary="gemini",
        install="npm install -g @google/gemini-cli",
        prompts=[
            (re.compile(r'Allow execution of MCP tool "([^"]{1,60})" from server "([^"]{1,60})"\?'), "mcp"),
            (re.compile(r"Allow execution of \[([^\]\n]{1,40})\]\?"), "tool"),
            (re.compile(r"To run \[([^\]\n]{1,40})\], allow access to the following\?"), "tool"),
            (re.compile(r"Apply this change\?"), "Edit"),
            (re.compile(r"Do you want to proceed\?"), "WebFetch"),
        ],
        keys={"approve": b"1", "deny": b"\x1b", "stop": b"\x1b"},
        idle_after_s=4.0,
    ),
    "aider": Profile(
        name="aider", label="Aider", binary="aider",
        install="python3 -m pip install aider-install && aider-install",
        prompts=[
            (re.compile(r"([^\n]{1,200}?)\s*\(Y\)es/\(N\)o[^\n]*\[(?:Yes|No)\]:\s*$"), "question"),
        ],
        keys={"approve": b"y\r", "deny": b"n\r", "stop": b"\x03"},
        idle=re.compile(r"(?:^|\n)[\w-]{0,24}> $"),
        at_end=True,
    ),
}

SCREEN_TOOLS = tuple(PROFILES)


def profile(tool: str) -> Optional[Profile]:
    return PROFILES.get(tool)


@dataclass
class Event:
    kind: str                       # "permission", "idle" ou "working"
    tool: str = ""
    question: str = ""


@dataclass
class Watcher:
    prof: Profile
    tail: str = ""
    last_output: float = 0.0
    quiet_until: float = 0.0
    asking: bool = False
    idle: bool = False
    _seen: List[str] = field(default_factory=list)

    def _match(self) -> Optional[Event]:
        text = self.tail.rstrip(" ") if not self.prof.at_end else self.tail
        best = None  # la question la plus récente à l'écran, quel que soit son type
        for rx, kind in self.prof.prompts:
            for m in rx.finditer(text):
                if best is None or m.start() > best[0].start():
                    best = (m, kind)
        if best is not None:
            found, kind = best
            if self.prof.at_end and text[found.end():].strip():
                return None  # la question a déjà eu sa réponse : du texte est venu après
            if kind == "mcp":
                tool = f"mcp__{found.group(2)}__{found.group(1)}"
            elif kind == "tool":
                tool = found.group(1).strip()
            elif kind == "question":
                q = found.group(1).strip()
                tool = "Shell" if q.lower().startswith("run shell command") else "Aider"
                return Event("permission", tool, q[:80])
            else:
                tool = kind
            return Event("permission", tool, found.group(0).strip()[:80])
        return None

    def feed(self, data: bytes, now: float) -> Optional[Event]:
        """Nouvelle sortie de l'outil. Renvoie un changement d'état, ou None."""
        self.last_output = now
        if now < self.quiet_until:
            return None  # l'écran efface la question à laquelle on vient de répondre : on l'ignore
        self.tail = (self.tail + clean(data))[-TAIL_MAX:]
        ev = self._match()
        if ev is not None:
            if self.asking:
                return None
            self.asking, self.idle = True, False
            return ev
        if self.asking and self.prof.at_end:
            # Aider : la question n'est plus en bas de l'écran, on y a répondu au clavier.
            self.asking = False
            return Event("working")
        if self.prof.idle is not None and self.prof.idle.search(self.tail[-200:]):
            if not self.idle:
                self.idle, self.asking = True, False
                return Event("idle")
            return None
        if self.idle and not self.asking:
            self.idle = False
            return Event("working")
        return None

    def tick(self, now: float) -> Optional[Event]:
        """Rien n'arrive : pour Gemini CLI, un écran immobile veut dire « en attente de ton prompt »
        (pendant qu'il travaille, son compteur se redessine chaque seconde)."""
        if (self.prof.idle_after_s and not self.asking and not self.idle and self.last_output
                and now - self.last_output >= self.prof.idle_after_s):
            self.idle = True
            return Event("idle")
        return None

    def answered(self, now: float) -> None:
        """Une réponse vient d'être tapée : oublier la question affichée."""
        self.tail, self.asking, self.idle = "", False, False
        self.quiet_until = now + COOLDOWN_S
