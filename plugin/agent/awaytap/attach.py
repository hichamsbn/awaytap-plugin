"""Sessions rattachées : Claude Code lancé sans `awaytap claude` (VS Code, app de bureau, un
terminal ordinaire), vu grâce aux hooks du plugin Awaytap.

Le premier hook d'une telle session démarre un petit processus de suivi, détaché, qui tient la
même socket et la même entrée de registre qu'un lanceur : l'app, la montre et l'iPhone voient
la session comme les autres. Différences avec `awaytap claude` : pas de pseudo-terminal, donc
ni texte dicté ni touche tapée. Le poignet répond par le hook PermissionRequest seulement, qui
attend la décision quand tu n'es pas au Mac (Mac inactif depuis KEYBOARD_IDLE_S, ou mode absent
activé par /awaytap:away). Dès que tu touches le Mac, la question s'affiche à l'écran.

Le suivi s'arrête avec la session (SessionEnd), quand le processus Claude Code disparaît, ou
après IDLE_EXIT_S sans aucun événement.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Optional

from . import autopilot, away, chain, night, plan, registry, resume
from . import state as st

AGENT_DIR = str(Path(__file__).resolve().parents[1])
IDLE_EXIT_S = 12 * 3600
BACK_AT_MAC_S = 2.0          # le Mac a été touché il y a moins de 2 s : tu es revenu
START_WAIT_S = 1.5           # délai pour que le suivi ouvre sa socket au premier hook
SHELLS = {"sh", "bash", "zsh", "dash", "fish"}
NOT_TYPED = ("this Claude Code session wasn't started with `awaytap claude`: answer it at the Mac, "
             "or type /awaytap:away before you leave so its questions wait for your wrist")


def session_id_for(claude_session_id: str) -> str:
    """Identifiant Awaytap stable pour une session Claude Code (8 caractères, préfixe « p »)."""
    return "p" + hashlib.sha1(claude_session_id.encode()).hexdigest()[:7]


def mac_idle_s() -> float:
    """Secondes depuis la dernière frappe ou le dernier mouvement de souris sur ce Mac."""
    forced = os.environ.get("AWAYTAP_MAC_IDLE_S")
    if forced is not None:
        try:
            return float(forced)
        except ValueError:
            return 0.0
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True,
                             text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return 0.0
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
    return int(m.group(1)) / 1e9 if m else 0.0


def _ps(pid: int):
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=2).stdout.strip()
        ppid, comm = out.split(None, 1)
        return int(ppid), os.path.basename(comm.strip()).lstrip("-")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, ""


def agent_pid() -> int:
    """Le processus Claude Code qui a lancé ce hook (en sautant le shell intermédiaire)."""
    pid = os.getppid()
    ppid, comm = _ps(pid)
    if comm in SHELLS and ppid:
        return ppid
    return pid


def _reachable(sock_path: Path) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(str(sock_path))
        return True
    except OSError:
        return False


def ensure(payload: dict) -> Optional[str]:
    """Renvoie l'identifiant de la session rattachée, en démarrant son suivi si besoin."""
    claude_sid = payload.get("session_id")
    if not claude_sid:
        return None
    session_id = session_id_for(str(claude_sid))
    sock_path = registry.socket_path(session_id)
    if _reachable(sock_path):
        return session_id
    if payload.get("hook_event_name") == "SessionEnd":
        return None  # rien à suivre
    env = dict(os.environ)
    env["PYTHONPATH"] = AGENT_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["AWAYTAP_HOME"] = str(registry.awaytap_home())
    try:
        subprocess.Popen(
            [sys.executable, "-m", "awaytap", "attach-serve", session_id, str(claude_sid),
             str(agent_pid()), str(payload.get("cwd") or os.getcwd())],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True)
    except OSError:
        return None
    deadline = time.monotonic() + START_WAIT_S
    while time.monotonic() < deadline:
        if _reachable(sock_path):
            return session_id
        time.sleep(0.03)
    return None


def _alive(pid: int) -> bool:
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def serve(session_id: str, claude_sid: str, watch_pid: int, cwd: str, tool: str = "claude") -> int:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # arrêt propre : nettoie le registre
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))
    run = registry.run_dir()
    lock = open(run / f"{session_id}.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # un autre suivi tient déjà cette session
    sock_path = registry.socket_path(session_id)
    try:
        sock_path.unlink()  # socket d'un suivi précédent disparu
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    server.listen(8)
    server.setblocking(False)

    now = time.time()
    meta = {
        "id": session_id,
        "protocol": registry.PROTOCOL_VERSION,
        "pid": os.getpid(),
        "child_pid": watch_pid,
        "tool": tool,
        "cmd": [tool],
        "cwd": cwd,
        "socket": str(sock_path),
        "started_at": now,
        "last_active": now,
        "state": st.STARTING,
        "state_since": now,
        "pending": None,
        "decision_via": None,
        "claude_session_id": claude_sid,
        "transcript_path": None,
        "attached": True,            # suivie par le plugin : pas de pseudo-terminal
        "queue": [],                 # file de tâches / boucles : envoyées par le hook Stop (chain.py)
    }
    registry.write(meta)

    project = os.path.basename(cwd.rstrip("/")) or cwd
    clients: Dict[socket.socket, bytes] = {}
    held: Optional[socket.socket] = None
    held_since = 0.0
    open_request: Optional[dict] = None
    last_event = time.time()
    ended = False

    def set_state(new_state: str, pending_action: Optional[str] = None) -> None:
        if new_state != meta["state"] or pending_action != meta["pending"]:
            meta["state"], meta["pending"] = new_state, pending_action
            meta["state_since"] = time.time()
            registry.write(meta)

    def log_request(outcome: str, via: str) -> None:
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
        nonlocal held
        if held is None:
            return
        try:
            held.sendall(json.dumps({"ok": True, "decision": decision}).encode() + b"\n")
        except OSError:
            pass
        held.close()
        held = None
        meta["decision_via"] = None if decision else "mac"
        registry.write(meta)

    def handle_action(req: dict) -> dict:
        action = str(req.get("action", ""))
        if action == "stop" and (meta["queue"] or meta.get("night")):
            meta["queue"] = []  # « stop » vide la file et arrête la boucle, même sans terminal
            finish_night(stopped=True, reason="stopped by you")
            registry.write(meta)
        err = st.check_action(action, meta["state"])
        if err:
            raise ValueError(err)
        if held is None or action not in st.HOOK_DECISIONS:
            raise ValueError(NOT_TYPED)
        acted_on = meta["pending"]
        log_request(action, str(req.get("via") or "awaytap"))
        release_held(st.HOOK_DECISIONS[action])
        set_state(st.ACTION_NEXT[action])
        registry.touch(meta)
        return {"ok": True, "session": session_id, "action": action, "target": acted_on, "via": "hook"}

    def handle_event(req: dict) -> Optional[dict]:
        nonlocal open_request, last_event, ended, held_since
        last_event = time.time()
        if req.get("transcript_path") and meta.get("transcript_path") != req["transcript_path"]:
            meta["transcript_path"] = req["transcript_path"]
        release_held(None)
        name = req.get("event")
        if open_request is not None and name != "PermissionRequest":
            log_request("approve" if name in ("PreToolUse", "PostToolUse") else "deny", "terminal")
        if name == "PermissionRequest":
            tool, detail = str(req.get("tool") or ""), str(req.get("detail") or "")
            rule = None
            if tool and plan.pro_active():
                try:
                    rule = autopilot.find_rule(tool, detail, project)
                except OSError:
                    rule = None
            if rule is not None:
                try:
                    autopilot.record({"ts": time.time(), "project": project, "tool": tool, "detail": detail,
                                      "outcome": "auto", "via": "autopilot", "wait_s": 0,
                                      "rule": rule.get("id"), "agent": tool})
                except OSError:
                    pass
                set_state(st.WORKING)
                return {"ok": True, "decision": "allow"}
            open_request = {"ts": time.time(), "project": project, "tool": tool or "?",
                            "detail": autopilot.normalize(detail or req.get("summary") or ""), "agent": "claude"}
        new_state, pending_action = st.apply_event(meta["state"], req)
        set_state(new_state, pending_action)
        registry.touch(meta)
        if name == "SessionEnd":
            ended = True
        if (name == "PermissionRequest" and req.get("wait") and st.hook_decisions_enabled()
                and (away.active() or mac_idle_s() > st.keyboard_idle_s())):
            # Tu n'es pas au Mac : le hook attend la réponse du poignet.
            meta["decision_via"] = "hook"
            registry.write(meta)
            held_since = time.time()
            return None
        if name == "PermissionRequest":
            meta["decision_via"] = "mac"
            registry.write(meta)
        if name == "Stop":
            if not meta["queue"]:
                chain.start_due_night(meta, session_id)
            text = chain.next_prompt(meta, notify=resume.notify)
            if text is not None:
                set_state(st.WORKING)  # le hook renvoie ce prompt à Claude Code : le tour continue
                registry.write(meta)
                return {"ok": True, "decision": None, "continue_with": text}
            if meta.get("night"):
                finish_night()
        elif name == "StopFailure" and req.get("error") not in resume.OTHER_ERRORS:
            limit = resume.read_limit(meta.get("transcript_path"))
            if limit:
                night.note(meta.get("night"), "limits")
                resume.notify("Awaytap: usage limit", resume.limit_message(
                    limit, project, None, plan.pro_active(), False))
        return {"ok": True, "decision": None}

    def finish_night(stopped: bool = False, reason: str = "") -> None:
        job_id = meta.pop("night", None)
        meta.pop("night_sent", None)
        if not job_id:
            return
        import threading

        def report_it() -> None:
            report = night.finish(job_id, stopped=stopped, reason=reason)
            if report:
                resume.notify("Awaytap: night shift", night.report_line(report))
        threading.Thread(target=report_it, daemon=True).start()

    def handle_inject(req: dict) -> dict:
        raise ValueError(NOT_TYPED)

    def handle_queue(req: dict) -> dict:
        res = chain.handle_queue(meta, req)
        registry.write(meta)
        return {**res, "session": session_id}

    handlers = {"inject": handle_inject, "queue": handle_queue, "action": handle_action, "event": handle_event,
                "status": lambda req: {"ok": True, **meta}}

    def handle_request(conn: socket.socket, line: bytes) -> bool:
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
        while not ended:
            readable, _, _ = select.select([server, *clients], [], [], 1.0)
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
            if held is not None:
                if time.time() - held_since > st.HOOK_WAIT_MAX_S - 5:
                    release_held(None)  # le hook va abandonner : la question s'affiche au Mac
                elif not away.active() and mac_idle_s() < BACK_AT_MAC_S:
                    release_held(None)  # tu es revenu au Mac : la question s'y affiche
            if not _alive(watch_pid) or time.time() - last_event > IDLE_EXIT_S:
                break
    finally:
        release_held(None)
        for conn in clients:
            conn.close()
        server.close()
        registry.remove(session_id)
        try:
            (run / f"{session_id}.lock").unlink()
        except FileNotFoundError:
            pass
        lock.close()
    return 0
