"""Lanceur : exécute un outil (Claude Code, Codex…) dans un pseudo-terminal.

Pour l'utilisateur, rien ne change : le terminal se comporte comme d'habitude.
Mais le lanceur tient l'entrée clavier de la session et écoute une socket Unix
locale : un autre programme (le raccourci vocal, plus tard le bracelet) peut y
envoyer du texte, qui est « tapé » dans la session puis validé.
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import signal
import socket
import sys
import termios
import time
import tty
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import autopilot, away, onboarding, plan, registry
from . import state as st

AGENT_DIR = str(Path(__file__).resolve().parents[1])

SUBMIT_DELAY_S = 0.15   # pause entre le texte et la touche Entrée
MAX_TEXT_LEN = 4000
TOUCH_THROTTLE_S = 1.0


def sanitize(text: str) -> str:
    """Ne garde que du texte imprimable sur une ligne.

    Empêche d'injecter des séquences de contrôle (Ctrl-C, échappements
    terminal, retours à la ligne qui valideraient trop tôt).
    """
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = "".join(ch for ch in text if ch.isprintable())
    return " ".join(text.split())[:MAX_TEXT_LEN]


def _write_all(fd: int, data: bytes) -> None:
    while data:
        try:
            n = os.write(fd, data)
        except BlockingIOError:
            select.select([], [fd], [])
            continue
        data = data[n:]


def _copy_winsize(src_fd: int, dst_fd: int) -> None:
    try:
        size = fcntl.ioctl(src_fd, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(dst_fd, termios.TIOCSWINSZ, size)
    except OSError:
        pass


def new_session_id() -> str:
    return uuid.uuid4().hex[:8]


def run(argv: List[str], tool: str = "custom", session_id: Optional[str] = None) -> int:
    tool_name = tool
    practice = tool == "practice"  # `awaytap try` : hors Autopilot (ni règles, ni statistiques)
    session_id = session_id or new_session_id()
    if tool in ("claude", "codex"):
        try:
            onboarding.mark("agent")  # premiers pas de l'app : l'agent passe bien par Awaytap
        except OSError:
            pass
    sock_path = str(registry.socket_path(session_id))

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    os.chmod(sock_path, 0o600)
    server.listen(4)
    server.setblocking(False)

    child_pid, master = pty.fork()
    if child_pid == 0:  # processus enfant : devient l'outil lancé
        # Les hooks lancés par l'outil retrouvent leur session grâce à ces variables.
        os.environ["AWAYTAP_SESSION"] = session_id
        os.environ["AWAYTAP_HOME"] = str(registry.awaytap_home())
        os.environ["PYTHONPATH"] = AGENT_DIR + (os.pathsep + os.environ["PYTHONPATH"]
                                                if os.environ.get("PYTHONPATH") else "")
        try:
            os.execvp(argv[0], argv)
        except OSError as e:
            os.write(2, f"awaytap: cannot start {argv[0]}: {e}\n".encode())
        os._exit(127)

    stdin_fd, stdout_fd = sys.stdin.fileno(), sys.stdout.fileno()
    interactive = os.isatty(stdin_fd)
    old_attrs = None
    if interactive:
        old_attrs = termios.tcgetattr(stdin_fd)
        tty.setraw(stdin_fd)
        _copy_winsize(stdin_fd, master)
        signal.signal(signal.SIGWINCH, lambda *_: _copy_winsize(stdin_fd, master))

    meta = {
        "id": session_id,
        "protocol": registry.PROTOCOL_VERSION,
        "pid": os.getpid(),
        "child_pid": child_pid,
        "tool": tool,
        "cmd": argv,
        "cwd": os.getcwd(),
        "socket": sock_path,
        "started_at": time.time(),
        "last_active": time.time(),
        "state": st.STARTING,
        "state_since": time.time(),
        "pending": None,             # résumé de l'action à valider, si state == permission
        "decision_via": None,        # "hook" (le hook attend le bracelet) ou "keys" (boîte affichée)
        "claude_session_id": None,   # relie la session à son fichier ~/.claude/projects/…jsonl
        "transcript_path": None,
    }
    registry.write(meta)

    clients: Dict[socket.socket, bytes] = {}
    pending: List[Tuple[float, bytes]] = []  # (heure d'envoi, octets à taper)
    stdin_open = True
    last_touch = 0.0
    last_keyboard = 0.0                     # dernière frappe réelle (pas une injection)
    held: Optional[socket.socket] = None    # hook PermissionRequest en attente d'une décision
    project = os.path.basename(os.getcwd().rstrip("/"))
    open_request: Optional[dict] = None     # demande de permission en cours (journal Autopilot)

    def log_request(outcome: str, via: str) -> None:
        """Note la demande en cours comme répondue (Autopilot : interruptions et temps d'attente)."""
        nonlocal open_request
        if open_request is None:
            return
        req, open_request = open_request, None
        try:
            autopilot.record({**req, "outcome": outcome, "via": via,
                              "wait_s": round(time.time() - req["ts"], 1)})
        except OSError:
            pass

    def release_held(decision: Optional[str]) -> None:
        """Répond au hook en attente : "allow", "deny", ou None (rend la main à la boîte)."""
        nonlocal held
        if held is None:
            return
        try:
            held.sendall(json.dumps({"ok": True, "decision": decision}).encode() + b"\n")
        except OSError:
            pass
        held.close()
        held = None
        meta["decision_via"] = None if decision else "keys"
        registry.write(meta)

    def mark_active() -> None:
        nonlocal last_touch
        now = time.time()
        if now - last_touch > TOUCH_THROTTLE_S:
            registry.touch(meta)
            last_touch = now

    def set_state(new_state: str, pending_action: Optional[str] = None) -> None:
        if new_state != meta["state"] or pending_action != meta["pending"]:
            meta["state"], meta["pending"] = new_state, pending_action
            meta["state_since"] = time.time()
            registry.write(meta)

    def handle_inject(req: dict) -> dict:
        text = sanitize(str(req.get("text", "")))
        if not text:
            raise ValueError("empty text")
        err = st.check_inject(meta["state"])
        if err:
            raise ValueError(err)
        now = time.monotonic()
        pending.append((now, text.encode()))
        if req.get("submit", True):
            pending.append((now + SUBMIT_DELAY_S, b"\r"))
        registry.touch(meta)
        return {"ok": True, "session": session_id, "text": text}

    def handle_action(req: dict) -> dict:
        action = str(req.get("action", ""))
        err = st.check_action(action, meta["state"])
        if err:
            raise ValueError(err)
        acted_on = meta["pending"]
        if meta["state"] == st.PERMISSION:
            log_request(action, str(req.get("via") or "awaytap"))
        if held is not None and action in st.HOOK_DECISIONS:
            # Voie officielle : la décision passe par le hook de Claude Code.
            via = "hook"
            release_held(st.HOOK_DECISIONS[action])
        else:
            # Secours : la boîte est affichée, on tape la touche correspondante.
            via = "keys"
            pending.append((time.monotonic(), st.ACTION_KEYS[action]))
        set_state(st.ACTION_NEXT[action])
        registry.touch(meta)
        return {"ok": True, "session": session_id, "action": action, "target": acted_on, "via": via}

    def handle_event(req: dict) -> Optional[dict]:
        nonlocal open_request
        for key in ("claude_session_id", "transcript_path"):
            if req.get(key) and meta.get(key) != req[key]:
                meta[key] = req[key]
                registry.write(meta)
        release_held(None)  # un nouvel événement rend caduque une attente précédente
        name = req.get("event")
        if open_request is not None and name != "PermissionRequest":
            # Répondue dans le terminal : l'outil a tourné (oui) ou le tour s'est arrêté (non).
            log_request("approve" if name in ("PreToolUse", "PostToolUse") else "deny", "terminal")
        if name == "PermissionRequest" and not practice:
            tool, detail = str(req.get("tool") or ""), str(req.get("detail") or "")
            rule = None
            if tool and plan.pro_active():
                try:
                    rule = autopilot.find_rule(tool, detail, project)
                except OSError:
                    rule = None
            if rule is not None:
                # Autopilot : règle acceptée par l'utilisateur, demande sûre : approuvée tout de suite.
                try:
                    autopilot.record({"ts": time.time(), "project": project, "tool": tool, "detail": detail,
                                      "outcome": "auto", "via": "autopilot", "wait_s": 0, "rule": rule.get("id"),
                                      "agent": tool_name})
                except OSError:
                    pass
                set_state(st.WORKING)
                return {"ok": True, "decision": "allow"}
            open_request = {"ts": time.time(), "project": project, "tool": tool or "?",
                            "detail": autopilot.normalize(detail or req.get("summary") or ""), "agent": tool_name}
        new_state, pending_action = st.apply_event(meta["state"], req)
        set_state(new_state, pending_action)
        if (req.get("event") == "PermissionRequest" and req.get("wait")
                and st.hook_decisions_enabled()
                and (away.active() or time.time() - last_keyboard > st.keyboard_idle_s())):
            # Tu n'es pas au clavier : le hook attend la décision du bracelet.
            meta["decision_via"] = "hook"
            registry.write(meta)
            return None
        return {"ok": True, "decision": None}

    handlers = {"inject": handle_inject, "action": handle_action, "event": handle_event,
                "status": lambda req: {"ok": True, **meta}}

    def handle_request(conn: socket.socket, line: bytes) -> bool:
        """Traite une requête ; renvoie False si la connexion est gardée ouverte (hook en attente)."""
        nonlocal held
        try:
            req = json.loads(line)
            handler = handlers.get(req.get("type"))
            if handler is None:
                raise ValueError("unknown request type")
            reply = handler(req)
        except ValueError as e:
            reply = {"ok": False, "error": str(e)}
        if reply is None:
            held = conn
            return False
        try:
            conn.sendall(json.dumps(reply).encode() + b"\n")
        except OSError:
            pass
        return True

    try:
        while True:
            timeout = None
            if pending:
                timeout = max(0.0, min(t for t, _ in pending) - time.monotonic())
            watched = [master, server, *clients]
            if stdin_open:
                watched.append(stdin_fd)
            readable, _, _ = select.select(watched, [], [], timeout)

            if master in readable:
                try:
                    data = os.read(master, 65536)
                except OSError:  # EIO : l'outil s'est terminé
                    break
                if not data:
                    break
                _write_all(stdout_fd, data)

            if stdin_open and stdin_fd in readable:
                data = os.read(stdin_fd, 65536)
                if data:
                    last_keyboard = time.time()
                    mark_active()
                    if held is not None:
                        # Tu reviens au clavier pendant que le hook attend : on lui
                        # rend la main pour que la boîte s'affiche. Cette frappe est
                        # absorbée (elle ne doit pas répondre à une boîte pas encore visible).
                        release_held(None)
                        set_state(st.WORKING)
                        continue
                    _write_all(master, data)
                    if meta["state"] == st.PERMISSION:
                        log_request("approve" if data[:1] in (b"\r", b"1", b"2") else "deny", "terminal")
                        # Tu réponds toi-même au clavier : le bracelet ne doit plus
                        # pouvoir envoyer une touche dans une boîte peut-être fermée.
                        set_state(st.WORKING)
                else:
                    stdin_open = False

            if server in readable:
                conn, _ = server.accept()
                conn.setblocking(False)
                clients[conn] = b""

            for conn in [c for c in list(clients) if c in readable]:
                try:
                    chunk = conn.recv(8192)
                except OSError:
                    chunk = b""
                buf = clients[conn] + chunk
                if b"\n" in buf or not chunk or len(buf) > 64 * 1024:
                    del clients[conn]
                    if handle_request(conn, buf.split(b"\n", 1)[0]):
                        conn.close()
                else:
                    clients[conn] = buf

            now = time.monotonic()
            due = [p for p in pending if p[0] <= now]
            for item in due:
                pending.remove(item)
                _write_all(master, item[1])
    finally:
        if old_attrs is not None:
            termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, old_attrs)
        release_held(None)
        for conn in clients:
            conn.close()
        server.close()
        registry.remove(session_id)

    _, status = os.waitpid(child_pid, 0)
    return os.waitstatus_to_exitcode(status)
