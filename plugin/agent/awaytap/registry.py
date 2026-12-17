"""Registre local des sessions lancées via Awaytap.

Chaque session lancée par `awaytap claude` (ou `awaytap run`) écrit un petit
fichier JSON dans ~/.awaytap/run/ et ouvre une socket Unix à côté. Le dossier
est en 0700 : seul l'utilisateur courant peut lire le registre ou injecter du
texte dans ses sessions.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import List, Optional


# Version du protocole entre une session (lanceur) et ses clients (send, actions, app, hooks).
# À incrémenter à chaque changement incompatible des requêtes sur la socket.
PROTOCOL_VERSION = 2
OUTDATED_MESSAGE = ("this session was started with an older version of Awaytap: "
                    "quit it and start it again (awaytap claude --continue)")


def is_outdated(meta: dict) -> bool:
    return meta.get("protocol") != PROTOCOL_VERSION


def awaytap_home() -> Path:
    return Path(os.environ.get("AWAYTAP_HOME", Path.home() / ".awaytap"))


def run_dir() -> Path:
    d = awaytap_home() / "run"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(awaytap_home(), 0o700)
    os.chmod(d, 0o700)
    return d


def socket_path(session_id: str) -> Path:
    return run_dir() / f"{session_id}.sock"


def bind_private(server, path: str) -> None:
    """Crée la socket Unix déjà réservée au propriétaire (0600) : pas un instant ouverte aux autres.

    Le masque est posé avant bind() (qui crée le fichier), puis remis tel quel. Le chmod qui suit
    ne sert que de filet si un système ignorait le masque pour les sockets.
    """
    old = os.umask(0o177)
    try:
        server.bind(path)
    finally:
        os.umask(old)
    os.chmod(path, 0o600)


def _meta_path(session_id: str) -> Path:
    return run_dir() / f"{session_id}.json"


def write(meta: dict) -> None:
    """Écrit les métadonnées de façon atomique (fichier temporaire + rename)."""
    path = _meta_path(meta["id"])
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def touch(meta: dict) -> None:
    meta["last_active"] = time.time()
    write(meta)


def remove(session_id: str) -> None:
    for p in (_meta_path(session_id), socket_path(session_id)):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def list_live() -> List[dict]:
    """Sessions dont le lanceur tourne encore. Nettoie les entrées orphelines."""
    sessions = []
    for p in run_dir().glob("*.json"):
        try:
            meta = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if _alive(meta.get("pid", -1)):
            sessions.append(meta)
        else:
            remove(meta.get("id", p.stem))
    return sorted(sessions, key=lambda m: m.get("last_active", 0), reverse=True)


def current() -> Optional[dict]:
    """La session « courante » = celle où l'on a tapé (ou injecté) le plus récemment."""
    live = list_live()
    return live[0] if live else None


def find(session_id: str) -> Optional[dict]:
    for meta in list_live():
        if meta["id"] == session_id or meta["id"].startswith(session_id):
            return meta
    return None
