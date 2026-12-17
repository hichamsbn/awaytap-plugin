"""`awaytap remote` : pont réseau local pour l'Apple Watch, l'iPhone et les Raccourcis.

Le bracelet parle au Mac en Bluetooth ; la Watch et les Raccourcis, eux, n'ont que le Wi-Fi.
Ce serveur expose la même liste fermée d'actions que le bracelet, sur le réseau local :

  GET  /status                    {"status": "idle"|"running"|"waiting_approval"|"no_session", "pending_prompt": "Bash"}
  POST /approve | /deny | /stop   refusé (409) si la session ne s'y prête pas
  POST /prompt  {"text": "…"}     coupé par défaut (403) ; `awaytap watch --allow-prompt` l'active

Sécurité :
- clé obligatoire (en-tête `Authorization: Bearer …`), 100 bits, comparée en temps constant,
  stockée dans ~/.awaytap/remote.json (0600) ; `awaytap remote --new-key` en génère une autre ;
- seules les adresses privées (réseau local, Tailscale, la machine elle-même) sont servies ;
- après 10 clés fausses en 10 minutes, l'adresse est bloquée 10 minutes ;
- corps limité à 8 Ko, délai de lecture court, aucun CORS.
Le trafic n'est pas chiffré (HTTP) : à utiliser sur un réseau de confiance (maison, Tailscale).
Comme quelqu'un qui écoute un Wi-Fi partagé peut lire la clé, ce pont limite ce qu'elle permet :
- /status ne donne que le nom de l'outil (« Bash »), jamais la commande ni le chemin ;
- /prompt (taper du texte dans l'agent) est coupé sauf avec --allow-prompt ;
- la clé n'est jamais écrite dans un journal (le service de fond ne l'affiche pas).
Hors de chez soi, les raccourcis « anywhere » passent par le relais chiffré de bout en bout.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import secrets
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from . import explain, inject, loops, quiet, registry
from . import state as st

DEFAULT_PORT = 7779
MAX_BODY = 8192
PROMPT_OFF = ("typing over the local network is off: it isn't encrypted. "
              "On a home network only, turn it on with `awaytap watch --allow-prompt`.")
MAX_FAILS = 10
FAIL_WINDOW_S = 600
BLOCK_S = 600
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sans I, O, 0, 1 : se recopie sans erreur
_PRIVATE = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "100.64.0.0/10",  # Tailscale / CGNAT
    "::1/128", "fc00::/7", "fe80::/10")]


# --- Clé ----------------------------------------------------------------------

def _key_path() -> Path:
    return registry.awaytap_home() / "remote.json"


def new_key() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(20))  # 20 × 5 bits = 100 bits
    return "-".join(raw[i:i + 5] for i in range(0, 20, 5))


def load_key(rotate: bool = False) -> str:
    path = _key_path()
    if not rotate:
        try:
            key = json.loads(path.read_text()).get("key")
            if key:
                return key
        except (OSError, ValueError):
            pass
    key = new_key()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"key": key, "created_at": time.time()}, f)
    os.replace(tmp, path)
    return key


def _normalize(key: str) -> str:
    return "".join(c for c in key.upper() if c in _ALPHABET)


# --- Anti-force brute -----------------------------------------------------------

class Guard:
    def __init__(self) -> None:
        self.fails: dict = {}
        self.blocked: dict = {}
        self.lock = threading.Lock()

    def is_blocked(self, ip: str) -> bool:
        with self.lock:
            until = self.blocked.get(ip, 0)
            if until and until < time.monotonic():
                self.blocked.pop(ip, None)
                return False
            return bool(until)

    def fail(self, ip: str) -> None:
        now = time.monotonic()
        with self.lock:
            hits = [t for t in self.fails.get(ip, []) if t > now - FAIL_WINDOW_S] + [now]
            self.fails[ip] = hits
            if len(hits) >= MAX_FAILS:
                self.blocked[ip] = now + BLOCK_S
                self.fails.pop(ip, None)

    def ok(self, ip: str) -> None:
        with self.lock:
            self.fails.pop(ip, None)


def is_private(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return any(addr in net for net in _PRIVATE)


# --- Sessions -------------------------------------------------------------------

def _target(action: Optional[str]) -> Optional[dict]:
    """approve/deny visent la session qui attend une permission, pas seulement la dernière tapée."""
    live = [m for m in registry.list_live() if not registry.is_outdated(m)]
    if not live:
        return None
    if action in ("approve", "deny"):
        waiting = [m for m in live if m.get("state") == st.PERMISSION]
        return waiting[0] if waiting else live[0]
    if action == "stop":
        busy = [m for m in live if m.get("state") in st.ACTIONS["stop"]]
        return busy[0] if busy else live[0]
    return live[0]


def wrist_extras() -> dict:
    """Tokens spent today (every session, every account) and your loop names, for the Watch."""
    from . import plan, tokens
    out = {"loops": loops.names() if plan.pro_active() else []}
    try:
        out["tokens_today"] = tokens.today_total()
        out["night"] = _night_line()
    except OSError:
        pass
    try:
        from . import quiet
        why = quiet.reason()
        out["quiet"] = why["text"] if why else ""
        out["focus_today"] = quiet.focus_minutes_today()
    except OSError:
        pass
    return out


def _night_line() -> str:
    """A short line for the Watch: the running shift, or the last report in the morning."""
    from . import night, plan
    if not plan.pro_active():
        return ""
    for j in night.jobs():
        if j["status"] == "running":
            return f"Night shift {j['loop']}: {j.get('sent', 0)} of {j['total']}"
    r = night.last_report()
    if r and time.time() - float(r.get("finished_at") or 0) < 12 * 3600:
        return f"Night shift {r['loop']}: {r.get('sent', 0)} of {r['total']} done"
    return ""


def status_payload() -> dict:
    meta = _target("approve")
    if meta is None:
        return {"status": "no_session", "pending_prompt": "", "project": "", **wrist_extras()}
    s = meta.get("state")
    if quiet.held_back(meta):
        s = st.WORKING  # ne pas déranger : la demande ne fait pas vibrer avant l'escalade (quiet.py)
    label = {st.PERMISSION: "waiting_approval", st.WORKING: "running", st.STARTING: "running"}.get(s, "idle")
    # Le nom de l'outil seulement : la commande peut contenir un secret et ce canal est en clair.
    tool = (meta.get("pending") or "").split(" · ", 1)[0].strip()[:40] if s == st.PERMISSION else ""
    info = (meta.get("explain") or {}) if s == st.PERMISSION else {}
    # « Explique avant d'approuver » : une catégorie et un risque, jamais la commande (explain.py).
    line = explain.wrist_line(info)
    return {**wrist_extras(), "status": label, "pending_prompt": f"{tool}: {line}" if tool and line else tool,
            "explain": info.get("text", ""), "risk": info.get("risk", ""),
            "project": os.path.basename(meta.get("cwd") or "")}


# --- HTTP -----------------------------------------------------------------------

def make_handler(key: str, guard: Guard, allow_prompt: bool = False):
    expected = _normalize(key).encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "Awaytap"
        sys_version = ""
        timeout = 10

        def log_message(self, *_):
            pass

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            ip = self.client_address[0]
            if not is_private(ip):
                self._send(HTTPStatus.FORBIDDEN, {"ok": False, "error": "local network only"})
                return False
            if guard.is_blocked(ip):
                self._send(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": "too many tries, try again in 10 minutes"})
                return False
            auth = self.headers.get("Authorization", "")
            given = auth[7:] if auth.lower().startswith("bearer ") else self.headers.get("X-Awaytap-Key", "")
            if not hmac.compare_digest(_normalize(given).encode(), expected):
                guard.fail(ip)
                self._send(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "missing or wrong key"})
                return False
            guard.ok(ip)
            return True

        def do_GET(self):
            if not self._authorized():
                return
            if self.path.split("?")[0] == "/status":
                return self._send(HTTPStatus.OK, {"ok": True, **status_payload()})
            self._send(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown"})

        def do_POST(self):
            if not self._authorized():
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "request too large"})
            raw = self.rfile.read(length) if length else b""
            path = self.path.split("?")[0].strip("/")
            try:
                if path in st.ACTIONS:
                    meta = _target(path)
                    if meta is None:
                        return self._send(HTTPStatus.CONFLICT, {"ok": False, "error": "no Awaytap session running"})
                    inject.action(path, meta["id"], via="watch")
                    return self._send(HTTPStatus.OK, {"ok": True, **status_payload()})
                if path == "prompt":
                    if not allow_prompt:
                        return self._send(HTTPStatus.FORBIDDEN, {"ok": False, "error": PROMPT_OFF})
                    try:
                        text = json.loads(raw or b"{}").get("text", "")
                    except (ValueError, AttributeError):
                        return self._send(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "expected JSON: {\"text\": …}"})
                    if not isinstance(text, str) or not text.strip():
                        return self._send(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "empty text"})
                    meta = _target(None)
                    if meta is None:
                        return self._send(HTTPStatus.CONFLICT, {"ok": False, "error": "no Awaytap session running"})
                    looped = loops.dispatch(text, meta["id"])
                    if looped:
                        return self._send(HTTPStatus.OK, {"ok": True, "message": looped})
                    inject.send(text, meta["id"])
                    return self._send(HTTPStatus.OK, {"ok": True})
            except inject.InjectError as e:
                return self._send(HTTPStatus.CONFLICT, {"ok": False, "error": str(e)})
            self._send(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown"})

    return Handler


class _DualStackServer(ThreadingHTTPServer):
    daemon_threads = True
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


def make_server(port: int, key: str, host: str = "::", allow_prompt: bool = False) -> ThreadingHTTPServer:
    handler = make_handler(key, Guard(), allow_prompt)
    if host == "::":
        try:
            return _DualStackServer((host, port), handler)
        except OSError:
            host = "0.0.0.0"
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve(port: int = DEFAULT_PORT, rotate: bool = False, show_key: Optional[bool] = None,
          allow_prompt: bool = False) -> int:
    key = load_key(rotate)
    srv = make_server(port, key, allow_prompt=allow_prompt)
    if show_key is None:
        show_key = sys.stdout.isatty()  # service de fond : stdout va dans un journal, jamais la clé
    from . import relay
    relay.start_in_background()  # même hors du Wi-Fi, si ce Mac est relié à un compte
    name = socket.gethostname().split(".")[0]
    print(f"Awaytap remote — local network, port {port}")
    print(f"  Mac: {name}.local")
    if show_key:
        print(f"  Key: {key}   (enter it once in the Watch or Shortcuts)")
    print("  Ctrl-C to stop. `awaytap remote --new-key` invalidates the old key.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
