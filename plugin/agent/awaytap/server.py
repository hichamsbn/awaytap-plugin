"""`awaytap app` : l'app Awaytap, servie en local sur http://127.0.0.1:47800.

Lecture seule pour les sessions (l'app ne pilote rien, c'est le rôle du
bracelet). Écritures : la description de chaque projet, les règles Autopilot
et l'essai Pro. Le bouton « Start practice » ouvre `awaytap try` dans Terminal.

Sécurité locale :
- écoute uniquement sur 127.0.0.1 ;
- en-tête Host vérifié (bloque le « DNS rebinding » depuis un site malveillant) ;
- écritures : en-tête X-Awaytap obligatoire + JSON (une page web tierce ne peut
  pas l'envoyer sans CORS, que le serveur n'accorde jamais).
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

from . import autopilot, history, onboarding, plan, recap, registry

DEFAULT_PORT = 47800
WEB_DIR = Path(__file__).resolve().parents[1] / "web"
HISTORY_TTL_S = 20
MAX_DESCRIPTION = 20000


# --- Descriptions des projets (~/.awaytap/projects.json) ----------------------

def _projects_path() -> Path:
    return registry.awaytap_home() / "projects.json"


def load_projects() -> dict:
    try:
        return json.loads(_projects_path().read_text())
    except (OSError, ValueError):
        return {}


def save_description(name: str, description: str) -> dict:
    projects = load_projects()
    entry = {"description": description[:MAX_DESCRIPTION], "updated_at": time.time()}
    projects[name] = entry
    path = _projects_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(projects, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return entry


# --- Données ------------------------------------------------------------------

class Data:
    """Historique mis en cache quelques secondes (le parsing complet prend ~1-2 s)."""

    def __init__(self, projects_dir: Optional[Path] = None):
        self.projects_dir = projects_dir
        self._sessions = None
        self._loaded_at = 0.0
        self._lock = threading.Lock()

    def sessions(self) -> list:
        with self._lock:
            if self._sessions is None or time.time() - self._loaded_at > HISTORY_TTL_S:
                self._sessions = history.load_sessions(self.projects_dir)
                self._loaded_at = time.time()
            return self._sessions


def live_sessions() -> list:
    keep = ("id", "tool", "cwd", "state", "pending", "state_since", "last_active", "started_at",
            "claude_session_id")
    out = []
    for m in registry.list_live():
        item = {k: m.get(k) for k in keep}
        item["project"] = os.path.basename((m.get("cwd") or "").rstrip("/"))
        if registry.is_outdated(m):
            item["state"] = "outdated"
        out.append(item)
    return out


UNMANAGED_WINDOW_S = 120


def unmanaged_sessions(projects_dir: Optional[Path] = None, live: Optional[list] = None) -> list:
    """Sessions Claude Code actives (fichier écrit il y a < 2 min) mais pas lancées via Awaytap :
    le bracelet ne peut pas les piloter. Sert à inviter à les relancer avec `awaytap claude`."""
    root = projects_dir or history.claude_projects_dir()
    managed = {s.get("claude_session_id") for s in (live if live is not None else live_sessions())}
    now = time.time()
    out = []
    for path in root.glob("*/*.jsonl") if root.exists() else []:
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if age > UNMANAGED_WINDOW_S or path.stem in managed:
            continue
        cwd = None
        try:  # le dossier de travail est dans les premières lignes ; inutile de tout lire
            with open(path, encoding="utf-8", errors="replace") as f:
                for _, line in zip(range(50), f):
                    if '"cwd"' in line:
                        cwd = json.loads(line).get("cwd")
                        if cwd:
                            break
        except (OSError, ValueError):
            pass
        out.append({"id": path.stem, "project": os.path.basename((cwd or path.parent.name).rstrip("/")),
                    "seconds_ago": round(age)})
    return sorted(out, key=lambda s: s["seconds_ago"])


def overview(data: Data) -> dict:
    sessions = data.sessions()
    summary = history.summarize(sessions)
    descriptions = load_projects()
    for p in summary["projects"]:
        p["description"] = descriptions.get(p["project"], {}).get("description", "")
    live = live_sessions()
    if live:  # la session en cours prime pour le « projet courant »
        summary["current_project"] = live[0]["project"]
    return {"summary": summary, "live": live, "unmanaged": unmanaged_sessions(data.projects_dir, live)}


def project_detail(data: Data, name: str) -> Optional[dict]:
    sessions = [s for s in data.sessions() if s["project"] == name]
    live = [s for s in live_sessions() if s["project"] == name]
    if not sessions and not live:
        return None
    summary = history.summarize(sessions)
    days: dict = {}
    for s in sessions:
        day = time.strftime("%Y-%m-%d", time.localtime(s["started_at"]))
        days[day] = days.get(day, 0) + s["active_s"]
    keep = ("id", "source", "title", "started_at", "ended_at", "duration_s", "active_s", "prompts", "models", "tokens")
    return {
        "project": name,
        "description": load_projects().get(name, {}).get("description", ""),
        "summary": {k: summary[k] for k in ("sessions", "active_s", "prompts", "favorite_models", "tokens")},
        "active_by_day": [{"day": d, "active_s": v} for d, v in sorted(days.items())],
        "sessions": [{k: s.get(k) for k in keep} for s in sessions],
        "live": live,
    }


# --- HTTP ---------------------------------------------------------------------

def make_handler(data: Data, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "Awaytap"

        def log_message(self, *args):  # silencieux
            pass

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in allowed_hosts

        def _send(self, status, body: bytes, ctype="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status=HTTPStatus.OK):
            self._send(status, json.dumps(obj, ensure_ascii=False).encode())

        def _error(self, status, message):
            self._json({"error": message}, status)

        def do_GET(self):
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "host refused")
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._static("index.html", "text/html; charset=utf-8")
            if path in ("/app.js", "/pro.js", "/style.css"):
                ctype = "text/javascript" if path.endswith(".js") else "text/css"
                return self._static(path[1:], ctype + "; charset=utf-8")
            if path == "/api/overview":
                return self._json(overview(data))
            if path == "/api/live":
                return self._json({"live": live_sessions()})
            if path == "/api/setup":
                return self._json({"steps": onboarding.checklist()})
            if path.startswith("/api/projects/"):
                detail = project_detail(data, unquote(path[len("/api/projects/"):]))
                return self._json(detail) if detail else self._error(HTTPStatus.NOT_FOUND, "unknown project")
            if path == "/api/events":
                return self._events()
            if path == "/mark.svg":
                return self._static("mark.svg", "image/svg+xml")
            if path == "/api/autopilot":
                return self._json({"plan": plan.status(), "offer": plan.offer(), **autopilot.report(7)})
            if path == "/api/recap":
                return self._json(recap.build(data.sessions()))
            if path == "/recap.svg":
                return self._send(HTTPStatus.OK, recap.svg(recap.build(data.sessions())).encode(),
                                  "image/svg+xml; charset=utf-8")
            self._error(HTTPStatus.NOT_FOUND, "not found")

        def _write_ok(self) -> bool:
            if not self._host_ok():
                self._error(HTTPStatus.FORBIDDEN, "host refused")
                return False
            if self.headers.get("X-Awaytap") != "1" or "json" not in self.headers.get("Content-Type", ""):
                self._error(HTTPStatus.FORBIDDEN, "request refused")
                return False
            return True

        def _body(self) -> dict:
            length = min(int(self.headers.get("Content-Length", 0) or 0), 64 * 1024)
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

        def do_POST(self):
            if not self._write_ok():
                return
            path = urlparse(self.path).path
            try:
                body = self._body()
                if path == "/api/pro/trial":
                    return self._json({"plan": plan.start_trial()})
                if path == "/api/practice":
                    try:
                        onboarding.open_practice()
                    except (OSError, subprocess.SubprocessError):
                        return self._error(HTTPStatus.INTERNAL_SERVER_ERROR,
                                           "couldn't open Terminal: run awaytap try in a terminal")
                    return self._json({"ok": True})
                if path == "/api/rules":
                    if not plan.pro_active():
                        return self._error(HTTPStatus.PAYMENT_REQUIRED, "Autopilot rules are part of Awaytap Pro")
                    rule = autopilot.add_rule(body.get("tool", ""), body.get("kind", ""),
                                              body.get("value", ""), body.get("project"))
                    return self._json({"rule": dict(rule, label=autopilot.describe(rule))})
                if path.startswith("/api/rules/") and path.endswith("/pause"):
                    rule = autopilot.set_paused(path.split("/")[3], bool(body.get("paused", True)))
                    return self._json({"rule": rule}) if rule else self._error(HTTPStatus.NOT_FOUND, "unknown rule")
            except ValueError as e:
                return self._error(HTTPStatus.BAD_REQUEST, str(e))
            self._error(HTTPStatus.NOT_FOUND, "not found")

        def do_DELETE(self):
            if not self._write_ok():
                return
            path = urlparse(self.path).path
            if path.startswith("/api/rules/"):
                if autopilot.remove_rule(path.split("/")[3]):
                    return self._json({"ok": True})
                return self._error(HTTPStatus.NOT_FOUND, "unknown rule")
            self._error(HTTPStatus.NOT_FOUND, "not found")

        def do_PUT(self):
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "host refused")
            if self.headers.get("X-Awaytap") != "1" or "json" not in self.headers.get("Content-Type", ""):
                return self._error(HTTPStatus.FORBIDDEN, "request refused")
            path = urlparse(self.path).path
            if not (path.startswith("/api/projects/") and path.endswith("/description")):
                return self._error(HTTPStatus.NOT_FOUND, "not found")
            name = unquote(path[len("/api/projects/"):-len("/description")])
            try:
                length = min(int(self.headers.get("Content-Length", 0)), 4 * MAX_DESCRIPTION)
                body = json.loads(self.rfile.read(length) or b"{}")
                description = str(body["description"])
            except (ValueError, KeyError):
                return self._error(HTTPStatus.BAD_REQUEST, "expected JSON {\"description\": …}")
            if not name or "/" in name:
                return self._error(HTTPStatus.BAD_REQUEST, "invalid project name")
            self._json({"project": name, **save_description(name, description)})

        def _static(self, name, ctype):
            try:
                self._send(HTTPStatus.OK, (WEB_DIR / name).read_bytes(), ctype)
            except OSError:
                self._error(HTTPStatus.NOT_FOUND, "missing file")

        def _events(self):
            """Server-Sent Events : pousse l'état des sessions en direct dès qu'il change."""
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = None
            try:
                deadline = time.time() + 300  # le navigateur se reconnecte tout seul
                while time.time() < deadline:
                    live = live_sessions()
                    payload = json.dumps(live, ensure_ascii=False)
                    if payload != last:
                        last = payload
                        self.wfile.write(f"event: live\ndata: {payload}\n\n".encode())
                        self.wfile.flush()
                    else:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    time.sleep(0.5)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def make_server(port: int = DEFAULT_PORT, projects_dir: Optional[Path] = None) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Data(projects_dir), port))
    httpd.daemon_threads = True
    return httpd


def serve(port: int = DEFAULT_PORT, open_browser: bool = True) -> int:
    try:
        httpd = make_server(port)
    except OSError:
        url = f"http://127.0.0.1:{port}"
        print(f"The app is already running: {url}")
        if open_browser:
            os.system(f"open '{url}'")
        return 0
    url = f"http://127.0.0.1:{port}"
    print(f"Awaytap app: {url}  (Ctrl-C to stop)")
    if open_browser:
        threading.Timer(0.3, lambda: os.system(f"open '{url}'")).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
