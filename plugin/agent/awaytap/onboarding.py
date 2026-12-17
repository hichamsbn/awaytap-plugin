"""Premiers pas : ce qui est déjà prêt sur ce Mac, et la session d'entraînement.

Tout est lu en local (aucun appel réseau) et rien n'est envoyé. Les étapes
franchies sont notées dans ~/.awaytap/setup.json (date de la première fois).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import registry

PRACTICE_FOLDER = "awaytap-practice"   # nom du « projet » affiché pendant l'entraînement
AGENT_DIR = str(Path(__file__).resolve().parents[1])
WATCH_GUIDE = "https://awaytap.com/shortcuts.html"


def _marks_path() -> Path:
    return registry.awaytap_home() / "setup.json"


def marks() -> dict:
    try:
        data = json.loads(_marks_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mark(step: str) -> None:
    """Note une étape comme faite, la première fois seulement."""
    data = marks()
    if step in data:
        return
    data[step] = round(time.time())
    home = registry.awaytap_home()
    home.mkdir(parents=True, exist_ok=True)
    tmp = _marks_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, _marks_path())


def practice_dir() -> Path:
    folder = registry.awaytap_home() / PRACTICE_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _watch_connected() -> bool:
    """Une Watch (ou les raccourcis iPhone) est appairée, ou le pont Wi-Fi tourne au démarrage."""
    from . import relay
    if relay.load_allowed():
        return True
    return (Path.home() / "Library" / "LaunchAgents" / "com.awaytap.remote.plist").exists()


def _dictation_ready() -> bool:
    from . import transcribe
    s = transcribe.status()
    return bool(s.get("whisper") and s.get("model"))


def _account_linked() -> bool:
    from . import cloud
    return cloud.load_credentials() is not None


def checklist() -> List[dict]:
    """Les étapes, dans l'ordre conseillé. `optional` : utile, mais Awaytap marche sans."""
    done = marks()
    live = registry.list_live()
    agent_running = any(m.get("tool") in ("claude", "codex", "gemini", "aider") for m in live)
    return [
        {"id": "practice", "title": "Practice once, without an agent",
         "detail": "One minute with a fake agent: give it a task, approve one request, deny another. "
                   "Nothing runs and nothing is sent to an AI.",
         "command": "awaytap try", "done": "practice" in done, "optional": False},
        {"id": "agent", "title": "Start your agent through Awaytap",
         "detail": "Use awaytap claude (or awaytap codex) instead of claude, in the folder of your project.",
         "command": "awaytap claude", "done": "agent" in done or agent_running, "optional": False},
        {"id": "watch", "title": "Connect your Apple Watch",
         "detail": "Approve, deny and check your agent from your wrist, on Wi-Fi or mobile data.",
         "command": "awaytap watch --shortcuts", "link": WATCH_GUIDE,
         "done": _watch_connected(), "optional": False},
        {"id": "dictation", "title": "Talk to your agent",
         "detail": "Hold ⌃⌥Space and speak. Transcription runs on this Mac; awaytap doctor shows what is missing.",
         "command": "awaytap doctor", "done": _dictation_ready(), "optional": True},
        {"id": "account", "title": "See it on your phone",
         "detail": "Link this Mac to your account to follow your sessions from the dashboard. Metadata only.",
         "command": "awaytap link", "done": _account_linked(), "optional": True},
    ]


def _open(path: Path) -> None:
    subprocess.run(["open", str(path)], check=True, capture_output=True, timeout=10)


def open_practice(opener: Optional[Callable[[Path], None]] = None) -> Path:
    """Ouvre la session d'entraînement dans un nouveau Terminal (bouton de l'app).

    Un fichier .command s'ouvre dans Terminal sans autorisation d'automatisation ;
    la commande est fixe (aucune donnée venue de la page n'y entre).
    """
    script = practice_dir() / "Awaytap practice.command"
    script.write_text(
        "#!/bin/sh\n"
        "# Awaytap: practice run with a fake agent. Nothing runs and nothing is sent to an AI.\n"
        f"AWAYTAP_HOME={shlex.quote(str(registry.awaytap_home()))} PYTHONPATH={shlex.quote(AGENT_DIR)} "
        f"exec {shlex.quote(sys.executable)} -m awaytap try\n"
    )
    os.chmod(script, 0o700)
    (opener or _open)(script)
    return script
