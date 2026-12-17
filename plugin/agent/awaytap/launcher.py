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
import threading
import subprocess
import time
import tty
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import autopilot, away, explain, loops, screen, night, onboarding, outcomes, plan, quiet, registry, resume, value
from . import state as st

AGENT_DIR = str(Path(__file__).resolve().parents[1])

SUBMIT_DELAY_S = 0.15   # pause entre le texte et la touche Entrée
MAX_TEXT_LEN = 4000
QUEUE_MAX = 40
NIGHT_POLL_S = float(os.environ.get("AWAYTAP_NIGHT_POLL_S", "30"))   # relire les shifts planifiés
QUEUE_DELAY_S = 1.5     # pause entre la fin d'un tour et la tâche suivante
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
    if tool in ("claude", "codex", "gemini", "aider"):
        try:
            onboarding.mark("agent")  # premiers pas de l'app : l'agent passe bien par Awaytap
        except OSError:
            pass
    sock_path = str(registry.socket_path(session_id))

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    registry.bind_private(server, sock_path)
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
    if tool == "claude":
        try:
            from . import usage
            meta["account"] = usage.account_key()  # radar de limite : le compte de cette session
        except (OSError, ValueError):
            pass
    registry.write(meta)

    prof = screen.profile(tool)
    watcher = screen.Watcher(prof) if prof else None  # Gemini CLI, Aider : leur écran, pas de hooks

    clients: Dict[socket.socket, bytes] = {}
    pending: List[Tuple[float, bytes]] = []  # (heure d'envoi, octets à taper)
    stdin_open = True
    last_touch = 0.0
    last_keyboard = 0.0                     # dernière frappe réelle (pas une injection)
    held: Optional[socket.socket] = None    # hook PermissionRequest en attente d'une décision
    project = os.path.basename(os.getcwd().rstrip("/"))
    open_request: Optional[dict] = None     # demande de permission en cours (journal Autopilot)
    turn_open = False                       # un prompt est parti, le tour n'est pas fini (journal des résultats)
    planner = resume.Planner()              # reprise après une limite d'usage (resume.py)
    recheck: List[float] = []               # relire le transcript un peu après un StopFailure
    queue_due: List[float] = []             # file de tâches : envoyer la suivante à cet instant (monotonic)
    meta["queue"] = []                      # file de tâches (Pro) : envoyées une à une, à la fin de chaque tour

    def send_next() -> None:
        """File de tâches : tape la suivante si l'agent attend un prompt."""
        if not meta["queue"] or meta["state"] != st.IDLE:
            return
        cap = value.over_budget()
        if cap:  # budget du jour atteint : la file et la boucle s'arrêtent, sans toucher à ce que tu tapes
            meta["queue"] = []
            registry.write(meta)
            reason = f"daily budget of {value.money(cap)} reached"
            resume.notify("Awaytap: budget reached", f"{project}: {reason}. The queue and loops are paused.")
            end_night(stopped=True, reason=reason)
            return
        nonlocal turn_open
        text = meta["queue"].pop(0)
        if watcher is not None:
            turn_open, watcher.idle = True, False
        if meta.get("night"):
            night.note(meta["night"], "sent")
            meta["night_sent"] = meta.get("night_sent", 0) + 1
        t0 = time.monotonic()
        pending.append((t0, text.encode()))
        pending.append((t0 + SUBMIT_DELAY_S, b"\r"))
        count("sent")
        set_state(st.WORKING)
        registry.write(meta)

    def handle_queue(req: dict) -> dict:
        op = str(req.get("op") or "list")
        if op == "clear":
            meta["queue"] = []
        elif op in ("add", "add_many"):
            # add_many : une boucle de prompts (loops.py), une ligne par prompt.
            raw = str(req.get("text", ""))
            texts = [sanitize(t) for t in (raw.split("\n") if op == "add_many" else [raw])]
            texts = [t for t in texts if t]
            if not texts:
                raise ValueError("empty text")
            if not plan.pro_active():
                raise ValueError("the task queue is part of Awaytap Pro (awaytap pro trial)")
            if len(meta["queue"]) + len(texts) > QUEUE_MAX:
                raise ValueError(f"the queue is full ({QUEUE_MAX} tasks)")
            if meta["state"] in (st.ENDED,):
                raise ValueError("the session has ended")
            meta["queue"].extend(texts)
            if meta["state"] == st.IDLE:
                queue_due[:] = [time.monotonic() + 0.2]  # rien ne tourne : on l'envoie tout de suite
        elif op != "list":
            raise ValueError("unknown queue operation")
        registry.write(meta)
        return {"ok": True, "session": session_id, "queue": list(meta["queue"])}

    def on_limit(limit: dict) -> None:
        """Limite d'usage : la session attend sa réouverture, puis reprend seule (Pro, réglable)."""
        pro, enabled = plan.pro_active(), resume.settings()["enabled"]
        due = planner.on_limit(limit, allowed=pro and enabled and not practice)
        meta["limit"] = {"kind": limit["kind"], "resets_at": limit["resets_at"], "resume_at": due}
        set_state(st.LIMITED)
        night.note(meta.get("night"), "limits")
        resume.notify("Awaytap: usage limit", resume.limit_message(limit, project, due, pro, enabled))

    def clear_limit() -> None:
        planner.cancel()
        if meta.pop("limit", None) is not None:
            registry.write(meta)

    def end_night(stopped: bool = False, reason: str = "", wait: bool = False) -> None:
        """Night shift terminé : rapport par notification (et iMessage si activé).
        Le rapport relit l'historique (quelques secondes) : dans un fil, sans bloquer la session."""
        job_id = meta.pop("night", None)
        meta.pop("night_sent", None)
        if not job_id:
            return

        def report_it() -> None:
            report = night.finish(job_id, stopped=stopped, reason=reason)
            if report:
                line = night.report_line(report)
                resume.notify("Awaytap: night shift", line)
                try:
                    if quiet.settings()["imessage"] and (send := quiet.imessage_sender()):
                        send(line)
                except OSError:
                    pass
        worker = threading.Thread(target=report_it, daemon=not wait)
        worker.start()
        if wait:
            worker.join(20)
        registry.write(meta)

    awake: List[subprocess.Popen] = []

    def keep_awake() -> None:
        """Mac réveillé tant qu'un night shift est prévu : caffeinate suit ce processus."""
        if awake or os.environ.get("AWAYTAP_NO_NOTIFY") or sys.platform != "darwin":
            return
        try:
            awake.append(subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        except OSError:
            pass

    def start_night() -> None:
        """Heure d'un night shift arrivée : cette session prend la boucle, si elle le peut."""
        if practice or meta["state"] == st.ENDED or meta.get("night"):
            return
        job = night.claim_due(session_id)
        if job is None:
            return
        try:
            if not plan.pro_active():
                raise ValueError("Night shift is part of Awaytap Pro")
            prompts = loops.plan(job["loop"])
            if len(meta["queue"]) + len(prompts) > QUEUE_MAX:
                raise ValueError("the queue is full")
        except ValueError as e:
            if "Pro" in str(e):
                night.finish(job["id"], stopped=True, reason=str(e))
                resume.notify("Awaytap: night shift", f"{project}: {e}. Try it free: awaytap pro trial")
            else:
                night.defer(job["id"], 900)  # file pleine ou boucle introuvable : on réessaie dans 15 min
            return
        meta["night"], meta["night_sent"] = job["id"], 0
        meta["queue"].extend(sanitize(t) for t in prompts)
        resume.notify("Awaytap: night shift", f"{project}: {job['loop']} is starting ({len(prompts)} prompts).")
        if meta["state"] == st.IDLE:
            queue_due[:] = [time.monotonic() + 0.2]
        registry.write(meta)

    def count(kind: str) -> None:
        """Compte un résultat (done, failed, stopped, sent, refused) ; jamais pour `awaytap try`."""
        if not practice:
            outcomes.record(kind, project, tool_name)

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
        if new_state != st.PERMISSION:
            meta.pop("explain", None)  # « Explique avant d'approuver » : seulement pendant la demande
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
            count("refused")
            raise ValueError(err)
        count("sent")
        if watcher is not None and req.get("submit", True):
            nonlocal turn_open
            turn_open = True
            watcher.idle = False
            set_state(st.WORKING)
        now = time.monotonic()
        pending.append((now, text.encode()))
        if req.get("submit", True):
            pending.append((now + SUBMIT_DELAY_S, b"\r"))
        registry.touch(meta)
        return {"ok": True, "session": session_id, "text": text}

    def handle_action(req: dict) -> dict:
        nonlocal turn_open
        action = str(req.get("action", ""))
        err = st.check_action(action, meta["state"])
        if err:
            if action in st.ACTIONS:  # une action inconnue n'est pas un résultat
                count("refused")
            raise ValueError(err)
        if action == "stop":
            turn_open = False
            count("stopped")
            if meta["queue"] or meta.get("night"):
                meta["queue"] = []  # « stop » arrête aussi la file et la boucle en cours
                queue_due.clear()
                end_night(stopped=True, reason="stopped by you")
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
            keys = prof.keys[action] if prof else st.ACTION_KEYS[action]
            pending.append((time.monotonic(), keys))
            if watcher is not None:
                watcher.answered(time.monotonic())
        set_state(st.ACTION_NEXT[action])
        registry.touch(meta)
        return {"ok": True, "session": session_id, "action": action, "target": acted_on, "via": via}

    def handle_event(req: dict) -> Optional[dict]:
        nonlocal open_request, turn_open
        for key in ("claude_session_id", "transcript_path"):
            if req.get(key) and meta.get(key) != req[key]:
                meta[key] = req[key]
                registry.write(meta)
        release_held(None)  # un nouvel événement rend caduque une attente précédente
        name = req.get("event")
        if name == "UserPromptSubmit":
            turn_open = True
        elif name in ("Stop", "StopFailure", "Interrupt") and turn_open:
            turn_open = False
            count({"Stop": "done", "StopFailure": "failed", "Interrupt": "stopped"}[name])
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
            meta["explain"] = explain.explain(tool, detail)  # une ligne et un risque, pour le poignet
            open_request = {"ts": time.time(), "project": project, "tool": tool or "?",
                            "detail": autopilot.normalize(detail or req.get("summary") or ""), "agent": tool_name}
        new_state, pending_action = st.apply_event(meta["state"], req)
        set_state(new_state, pending_action)
        if name == "StopFailure" and tool_name == "claude" and req.get("error") not in resume.OTHER_ERRORS:
            limit = resume.read_limit(meta.get("transcript_path"))
            if limit:
                on_limit(limit)
                return {"ok": True, "decision": None}
            recheck.append(time.monotonic() + 3.0)  # la ligne n'est peut-être pas encore écrite
        elif name in ("UserPromptSubmit", "SessionStart", "SessionEnd"):
            clear_limit()
            recheck.clear()
        if name == "Stop" and meta["queue"] and meta["state"] == st.IDLE:
            queue_due[:] = [time.monotonic() + QUEUE_DELAY_S]
        elif name == "Stop" and meta.get("night") and not meta["queue"] and meta["state"] == st.IDLE:
            end_night()  # le dernier prompt de la boucle est terminé
        if (req.get("event") == "PermissionRequest" and req.get("wait")
                and st.hook_decisions_enabled()
                and (away.active() or time.time() - last_keyboard > st.keyboard_idle_s())):
            # Tu n'es pas au clavier : le hook attend la décision du bracelet.
            meta["decision_via"] = "hook"
            registry.write(meta)
            return None
        return {"ok": True, "decision": None}

    def on_screen(ev: screen.Event) -> None:
        """Ce que l'écran de Gemini CLI ou d'Aider vient de montrer (screen.py)."""
        nonlocal open_request, turn_open
        if ev.kind == "permission":
            if practice:
                return
            rule = None
            if plan.pro_active():
                try:
                    rule = autopilot.find_rule(ev.tool, "", project)
                except OSError:
                    rule = None
            if rule is not None:
                try:
                    autopilot.record({"ts": time.time(), "project": project, "tool": ev.tool, "detail": "",
                                      "outcome": "auto", "via": "autopilot", "wait_s": 0, "rule": rule.get("id"),
                                      "agent": tool_name})
                except OSError:
                    pass
                pending.append((time.monotonic(), prof.keys["approve"]))
                watcher.answered(time.monotonic())
                set_state(st.WORKING)
                return
            meta["explain"] = explain.explain(ev.tool, "")
            open_request = {"ts": time.time(), "project": project, "tool": ev.tool, "detail": "", "agent": tool_name}
            set_state(st.PERMISSION, f"{ev.tool} · {ev.question}")
        elif ev.kind == "idle":
            if meta["state"] == st.PERMISSION:
                return
            if turn_open:
                turn_open = False
                count("done")
            set_state(st.IDLE)
            if meta["queue"]:
                queue_due[:] = [time.monotonic() + QUEUE_DELAY_S]
            elif meta.get("night") and not meta["queue"]:
                end_night()
        elif ev.kind == "working":
            if open_request is not None:
                log_request("approve", "terminal")
            set_state(st.WORKING)

    handlers = {"inject": handle_inject, "action": handle_action, "event": handle_event, "queue": handle_queue,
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
            if queue_due:
                wait = max(0.0, queue_due[0] - time.monotonic())
                timeout = wait if timeout is None else min(timeout, wait)
            if recheck:
                wait = max(0.0, recheck[0] - time.monotonic())
                timeout = wait if timeout is None else min(timeout, wait)
            # Night shift : un shift peut être planifié à tout moment depuis un autre terminal, on relit
            # le fichier au plus toutes les NIGHT_POLL_S secondes (un petit fichier JSON).
            due_at = night.next_due()
            wait = NIGHT_POLL_S
            if due_at is not None:
                if night.planned_soon():
                    keep_awake()
                wait = min(wait, max(0.5, due_at - time.time()))
            timeout = wait if timeout is None else min(timeout, wait)
            left = planner.seconds_left()
            if left is not None:
                timeout = left if timeout is None else min(timeout, left)
            if watcher is not None and meta["state"] in (st.WORKING, st.STARTING):
                timeout = 1.0 if timeout is None else min(timeout, 1.0)  # Gemini CLI : écran immobile = en attente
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
                if watcher is not None and (ev := watcher.feed(data, time.monotonic())) is not None:
                    on_screen(ev)

            if stdin_open and stdin_fd in readable:
                data = os.read(stdin_fd, 65536)
                if data:
                    last_keyboard = time.time()
                    mark_active()
                    if meta["state"] == st.LIMITED:
                        clear_limit()  # tu es revenu : la session est à toi, pas de reprise auto
                        set_state(st.IDLE)
                    if held is not None:
                        # Tu reviens au clavier pendant que le hook attend : on lui
                        # rend la main pour que la boîte s'affiche. Cette frappe est
                        # absorbée (elle ne doit pas répondre à une boîte pas encore visible).
                        release_held(None)
                        set_state(st.WORKING)
                        continue
                    _write_all(master, data)
                    if watcher is not None:
                        if meta["state"] == st.PERMISSION:
                            watcher.answered(time.monotonic())
                        elif b"\r" in data and meta["state"] == st.IDLE:
                            turn_open = True  # tu viens d'envoyer un prompt : l'agent travaille
                            set_state(st.WORKING)
                            watcher.idle = False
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

            if watcher is not None and (ev := watcher.tick(time.monotonic())) is not None:
                on_screen(ev)
            if queue_due and time.monotonic() >= queue_due[0]:
                queue_due.clear()
                send_next()
            if (nd := night.next_due()) is not None and nd <= time.time():
                start_night()
            if not practice:
                quiet.tick()  # une session de concentration finie : bilan en notification
            if recheck and time.monotonic() >= recheck[0]:
                recheck.clear()
                if meta["state"] == st.IDLE:
                    limit = resume.read_limit(meta.get("transcript_path"))
                    if limit:
                        on_limit(limit)
            if planner.take():
                if meta["state"] == st.LIMITED:
                    text = sanitize(resume.settings()["text"])
                    t0 = time.monotonic()
                    pending.append((t0, text.encode()))
                    pending.append((t0 + SUBMIT_DELAY_S, b"\r"))
                    meta.pop("limit", None)
                    set_state(st.WORKING)
                    night.note(meta.get("night"), "resumed")
                    resume.notify("Awaytap: resumed", f"{project}: the limit has reset, your agent is working again.")
            now = time.monotonic()
            due = [p for p in pending if p[0] <= now]
            for item in due:
                pending.remove(item)
                _write_all(master, item[1])
    finally:
        end_night(stopped=True, reason="the session ended", wait=True)
        for p in awake:
            p.terminate()
        if old_attrs is not None:
            termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, old_attrs)
        release_held(None)
        for conn in clients:
            conn.close()
        server.close()
        registry.remove(session_id)

    _, status = os.waitpid(child_pid, 0)
    return os.waitstatus_to_exitcode(status)
