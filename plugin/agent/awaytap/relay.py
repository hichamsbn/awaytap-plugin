"""Relais en ligne : la Watch pilote le Mac de n'importe où (4G, autre Wi-Fi), sans réglage réseau.

    Watch ──relay_send──► Supabase ◄──relay_take── ce Mac (connexion sortante seulement)

- Le Mac n'ouvre aucun port : il attend ses commandes par une requête sortante (longue attente
  de 2 s), comme un navigateur. Pas besoin du même Wi-Fi, ni de box à configurer.
- Ce qui passe en clair par le serveur : approve / deny / stop, et l'état en métadonnées
  (projet, outil, état), comme la synchro du dashboard.
- Ce qui est chiffré de bout en bout (voir e2e.py) : le texte dicté, et la commande en attente
  (`Bash · npm test`) que la Watch affiche avant que tu valides. Le serveur ne peut pas les lire.
- Mêmes règles que le bracelet : `inject.action` refuse `approve` si l'agent n'attend pas
  vraiment une permission ; en plus la Watch renvoie l'instant de la demande qu'elle a vue, et
  le Mac refuse si une autre demande l'a remplacée entre-temps.
- Une seule boucle par Mac (verrou ~/.awaytap/relay.lock), même si l'app et le LaunchAgent tournent.
- Le Mac n'obéit qu'aux appareils qu'il a appairés lui-même (`awaytap watch CODE`, `--shortcuts`) :
  le serveur le dit par `mine`. Tout autre appareil du compte (un autre Mac l'a appairé, un numéro
  SMS…) attend un `awaytap devices allow` tapé sur ce Mac ; d'ici là ses commandes sont refusées
  et il ne reçoit pas l'état chiffré. Voir la revue de sécurité du 10 décembre 2026 (HIGH-1).
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional

from . import cloud, e2e, inject, loops, messages, plan, quiet, registry, remote, tokens
from . import state as st

TAKE_WAIT_S = 2
PEERS_EVERY_S = 60
PUBLISH_EVERY_S = 20
COMMAND_MAX_AGE_S = 60
# Sans session Awaytap ouverte, aucune commande ne peut rien faire : on interroge le serveur toutes
# les 10 s au lieu d'enchaîner les attentes de 2 s (le Mac reste « en ligne », seuil 30 s côté
# serveur). Dès qu'une session tourne, ou dans les 2 min qui suivent une commande, retour au rythme
# rapide : les raccourcis lisent la réponse 3 s après l'envoi.
IDLE_EVERY_S = 10
HOT_AFTER_COMMAND_S = 120
STATS_EVERY_S = 60


# --- Clé de chiffrement du Mac ----------------------------------------------------------

def _key_path():
    return registry.awaytap_home() / "relay_key.json"


def load_private_key() -> bytes:
    path = _key_path()
    try:
        return base64.b64decode(json.loads(path.read_text())["private"])
    except (OSError, ValueError, KeyError):
        pass
    priv = e2e.new_private_key()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"private": base64.b64encode(priv).decode(), "created_at": time.time()}, f)
    os.replace(tmp, path)
    return priv


def public_key_b64(priv: bytes) -> str:
    return base64.b64encode(e2e.public_key(priv)).decode()


# --- Appareils autorisés à la main sur ce Mac --------------------------------------------------

def _allowed_path():
    return registry.awaytap_home() / "allowed_devices.json"


def load_allowed() -> set:
    try:
        return set(json.loads(_allowed_path().read_text()).get("ids") or [])
    except (OSError, ValueError, AttributeError):
        return set()


def save_allowed(ids: set) -> None:
    path = _allowed_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"ids": sorted(ids)}, f)
    os.replace(tmp, path)


_NOTIFY_SCRIPT = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run'


def notify(title: str, text: str) -> None:
    """Notification macOS, au mieux. Le texte passe en argument, jamais dans le script."""
    try:
        subprocess.run(["osascript", "-e", _NOTIFY_SCRIPT, title, text], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def untrusted_message(info: dict) -> str:
    return (f"New device \"{info.get('name') or 'unknown'}\" isn't allowed on this Mac. "
            "If it's yours, run: awaytap devices allow")


# --- État vu par la Watch -----------------------------------------------------------------

def watch_state() -> dict:
    """Ce que la Watch affiche, chiffré pour elle : même forme que `awaytap remote` /status,
    plus `since` (l'instant de la demande de permission, renvoyé avec approve / deny)."""
    meta = remote._target("approve")
    extra = remote.wrist_extras()
    if meta is None:
        return {"status": "no_session", "pending_prompt": "", "project": "", "since": 0, **extra}
    s = meta.get("state")
    if quiet.held_back(meta):
        s = st.WORKING  # ne pas déranger : la Watch ne vibre qu'après l'escalade (quiet.py)
    label = {st.PERMISSION: "waiting_approval", st.WORKING: "running", st.STARTING: "running"}.get(s, "idle")
    info = (meta.get("explain") or {}) if s == st.PERMISSION else {}
    return {"status": label,
            "pending_prompt": (meta.get("pending") or "") if s == st.PERMISSION else "",
            "explain": info.get("text", ""), "risk": info.get("risk", ""),
            "project": os.path.basename((meta.get("cwd") or "").rstrip("/")),
            "since": meta.get("state_since", 0) if s == st.PERMISSION else 0, **extra}



# --- Boucle ---------------------------------------------------------------------------------

class Relay:
    def __init__(self, creds: dict, rpc: Callable = cloud.rpc, log: Callable[[str], None] = print,
                 notify: Callable[[str, str], None] = notify) -> None:
        self.creds = creds
        self.rpc = rpc
        self.log = log
        self.notify = notify
        self.priv = load_private_key()
        self.peers: Dict[str, bytes] = {}        # appareil autorisé, avec clé → clé partagée
        self.known: Dict[str, dict] = {}         # tout appareil du compte (hors Macs) → nom, type, mine
        self.trusted: set = set()                # ceux auxquels ce Mac obéit
        self.warned: set = set()                 # appareils inconnus déjà signalés
        self.peers_at = 0.0
        self.published: Optional[str] = None
        self.published_at = 0.0
        self.hello_done = False

    def _call(self, name: str, **params):
        return self.rpc(name, {"p_token": self.creds["device_token"], **params})

    def hello(self) -> None:
        self._call("relay_hello", p_pubkey=public_key_b64(self.priv))
        self.hello_done = True

    def refresh_peers(self, force: bool = False) -> None:
        if not force and time.time() - self.peers_at < PEERS_EVERY_S:
            return
        allowed = load_allowed()
        known, trusted, peers = {}, set(), {}
        for p in self._call("relay_peers") or []:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            known[p["id"]] = {"name": p.get("name"), "platform": p.get("platform"), "mine": p.get("mine") is True}
            if p.get("mine") is not True and p["id"] not in allowed:
                continue  # pas appairé par ce Mac, pas autorisé ici : ni commandes, ni état chiffré
            trusted.add(p["id"])
            if p.get("pubkey"):
                try:
                    peers[p["id"]] = e2e.shared_key(self.priv, base64.b64decode(p["pubkey"]))
                except (ValueError, TypeError, e2e.E2EError):
                    continue
        if set(peers) != set(self.peers):
            self.published = None  # nouvelle Watch : republier pour elle
        self.known, self.trusted, self.peers, self.peers_at = known, trusted, peers, time.time()

    def publish(self, force: bool = False) -> None:
        state = watch_state()
        live = cloud.live_payload(self.creds)
        plain = json.dumps([state, live], sort_keys=True)
        if not force and plain == self.published and time.time() - self.published_at < PUBLISH_EVERY_S:
            return
        sealed = {pid: e2e.seal_text(key, json.dumps(state), "state") for pid, key in self.peers.items()}
        self._call("relay_publish", p_live=live, p_sealed=sealed)
        self.published, self.published_at = plain, time.time()

    def approval_code(self, meta: dict) -> str:
        """Code à 4 chiffres d'UNE demande de permission, donné seulement dans la réponse SMS à
        `status` : un SMS au numéro usurpé ne peut pas valider sans l'avoir reçu."""
        raw = f"{meta.get('id')}:{float(meta.get('state_since') or 0):.3f}".encode()
        n = int.from_bytes(hmac.new(self.priv, raw, hashlib.sha256).digest()[:4], "big")
        return f"{n % 10000:04d}"

    def sms_status(self) -> str:
        """Une ligne pour le SMS : projet, état, outil. Jamais la commande ni un chemin (le SMS passe en clair)."""
        meta = remote._target("approve")
        if meta is not None and meta.get("state") == st.PERMISSION:
            return (f"{_project(meta)} needs approval for {messages.asks_for(meta)}. "
                    f"Reply \"approve {self.approval_code(meta)}\" or \"deny\".")
        return messages.status_line()

    def handle(self, cmd: dict) -> tuple:
        """(ok, message court) : jamais le texte dicté ni la commande dans la réponse."""
        kind = cmd.get("kind")
        sms = cmd.get("from_platform") == "sms"
        try:
            if kind == "status":
                return True, self.sms_status()
            if kind == "prompt" and sms:
                # SMS : pas chiffrable de bout en bout ; accepté en clair seulement d'un appareil « sms »,
                # dont le type est fixé par le serveur (une Watch chiffre toujours).
                text = (cmd.get("payload") or "").strip()
                meta = remote._target(None)
                if meta is None:
                    return False, "No session running. Start one on your Mac with awaytap claude."
                looped = loops.dispatch(text, meta["id"])
                if looped:
                    return True, looped
                inject.send(text, meta["id"])
                return True, f"Sent to {_project(meta)}."
            if kind == "prompt":
                key = self.peers.get(cmd.get("from_id"))  # jamais la clé envoyée avec la commande
                if key is None:
                    return False, "unknown watch: open the Watch app again"
                text = e2e.open_text(key, cmd.get("payload") or "", "prompt")
                meta = remote._target(None)
                if meta is None:
                    return False, "no session running"
                looped = loops.dispatch(text, meta["id"])  # « loop polish » dicté ou touché sur la Watch
                if looped:
                    return True, looped
                if meta.get("state") in (st.WORKING, st.PERMISSION) and plan.pro_active():
                    # File de tâches (Pro) : dicté pendant qu'il travaille = la tâche suivante.
                    n = len(inject.queue("add", text, meta["id"]).get("queue") or [])
                    return True, f"Queued for {_project(meta)} ({n} in line)"
                inject.send(text, meta["id"])
                return True, f"Sent to {_project(meta)}"
            if kind in ("approve", "deny", "stop"):
                meta = remote._target(kind)
                if meta is None:
                    return False, "no session running"
                seen = (cmd.get("payload") or "").strip()
                if kind == "approve" and sms:
                    if meta.get("state") != st.PERMISSION:
                        return False, f"Nothing to approve: {_project(meta)} isn't waiting for a permission."
                    if not seen.startswith("code:") or not hmac.compare_digest(seen[5:], self.approval_code(meta)):
                        return False, "Wrong or old code. Text \"status\" for the current one."
                    seen = ""
                if kind in ("approve", "deny") and seen and not sms:
                    if meta.get("state") != st.PERMISSION or f"{meta.get('state_since', 0):.3f}" != f"{float(seen):.3f}":
                        return False, "that request changed: look at the Watch again"
                inject.action(kind, meta["id"], via="relay")
                done = {"approve": "Approved", "deny": "Denied", "stop": "Stopped"}[kind]
                return True, f"{done} ({_project(meta)})"
            return False, "unknown command"
        except (inject.InjectError, e2e.E2EError) as e:
            return False, str(e)[:200]
        except ValueError:
            return False, "invalid command"

    def step(self) -> int:
        """Un tour : clé, Watch connues, état publié, commandes exécutées. Renvoie le nombre de commandes."""
        if not self.hello_done:
            self.hello()
        self.refresh_peers()
        self.publish()
        try:
            quiet.tick()  # escalade par iMessage des demandes qui attendent trop longtemps
        except OSError:
            pass
        cmds = self._call("relay_take", p_wait_s=TAKE_WAIT_S) or []
        for cmd in cmds:
            if cmd.get("from_id") not in self.trusted:
                self.refresh_peers(force=True)
            if cmd.get("from_id") not in self.trusted:
                info = self.known.get(cmd.get("from_id")) or {"name": "unknown"}
                ok, msg = False, untrusted_message(info)
                if cmd.get("from_id") not in self.warned:
                    self.warned.add(cmd.get("from_id"))
                    self.notify("Awaytap: new device", f"\"{info.get('name')}\" wants to control this Mac. "
                                "If it's yours, run awaytap devices allow in Terminal.")
            else:
                ok, msg = self.handle(cmd)
            self.log(f"relay: {cmd.get('kind')} → {'ok' if ok else 'refused'}: {msg}")
            self._call("relay_done", p_id=cmd["id"], p_ok=ok, p_message=msg)
        if cmds:
            self.publish(force=True)  # la Watch voit tout de suite le nouvel état
        return len(cmds)


def _project(meta: dict) -> str:
    return os.path.basename((meta.get("cwd") or "").rstrip("/")) or "session"


def _acquire_lock():
    path = registry.awaytap_home() / "relay.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def idle_wait(commands: int, hot_until: float, now: float, sessions: Optional[List[dict]] = None) -> tuple:
    """(pause avant le prochain relay_take, nouvelle fin du mode rapide)."""
    if commands:
        hot_until = now + HOT_AFTER_COMMAND_S
    if sessions is None:
        sessions = registry.list_live()
    if sessions or now < hot_until:
        return 0.0, hot_until
    return float(IDLE_EVERY_S), hot_until


def _stats_path():
    return registry.awaytap_home() / "relay-stats.json"


def _write_stats(stats: dict) -> None:
    """Compteurs locaux, sans contenu : nombre d'appels, de commandes, d'erreurs, de pauses."""
    try:
        path = _stats_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(stats, written_at=time.time())))
        os.replace(tmp, path)
    except OSError:
        pass


def run_forever(log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep) -> None:
    """Boucle de fond. Attend que le Mac soit relié ; une seule boucle active par Mac."""
    lock, failures, relay = None, 0, None
    hot_until, stats_at = 0.0, time.time()
    stats = {"since": time.time(), "takes": 0, "commands": 0, "errors": 0, "idle_waits": 0}
    while True:
        if lock is None:
            lock = _acquire_lock()
            if lock is None:
                sleep(30)  # une autre boucle tourne déjà (l'app ou le LaunchAgent)
                continue
        creds = cloud.load_credentials()
        if not creds:
            relay = None
            sleep(10)
            continue
        if relay is None or relay.creds.get("device_token") != creds.get("device_token"):
            relay = Relay(creds, log=log)
        if time.time() - stats_at >= STATS_EVERY_S:
            _write_stats(stats)
            stats_at = time.time()
        try:
            n = relay.step()
            failures = 0
            stats["takes"] += 1
            stats["commands"] += n
            wait, hot_until = idle_wait(n, hot_until, time.time())
            if wait:
                stats["idle_waits"] += 1
                sleep(wait)
        except cloud.CloudError as e:
            stats["errors"] += 1
            if e.code == "28000":
                log("relay stopped: this Mac was disconnected from your account")
                relay = None
                sleep(10)
                continue
            if e.code in ("PGRST202", "42883"):  # migration 0010 pas encore appliquée
                log("relay: the server doesn't have the relay yet")
                sleep(300)
                continue
            failures += 1
            wait = cloud.backoff(failures)
            log(f"relay: {e} (retrying in {int(wait)} s)")
            sleep(wait)


def start_in_background(log: Callable[[str], None] = print) -> threading.Thread:
    t = threading.Thread(target=run_forever, kwargs={"log": log}, daemon=True, name="awaytap-relay")
    t.start()
    return t


# --- Appairage d'une Watch depuis le Mac -----------------------------------------------------

def claim_watch(code: str, creds: Optional[dict] = None) -> dict:
    creds = creds or cloud.load_credentials()
    if not creds:
        raise cloud.CloudError("this Mac isn't connected to an account")
    rows = cloud.rpc("pair_claim_device", {"p_token": creds["device_token"], "p_code": code})
    return rows[0] if rows else {}


SHORTCUTS_PLATFORM = "shortcuts"


def pair_shortcuts(creds: Optional[dict] = None, name: str = "iPhone Shortcuts") -> str:
    """Crée, depuis ce Mac, un appareil « Raccourcis » sur le même compte et rend sa clé.

    Les Raccourcis d'Apple ne savent pas chiffrer (X25519) : avec cette clé ils envoient
    approve / deny / stop et lisent l'état en métadonnées (projet, agent, état), jamais la
    commande ni une dictée (le Mac refuse un prompt d'un appareil sans clé publique).
    Même chemin qu'une Watch : pair_start → pair_claim_device (par ce Mac) → pair_poll.
    La clé n'est gardée nulle part sur le Mac ; elle se révoque depuis le dashboard."""
    creds = creds or cloud.load_credentials()
    if not creds:
        raise cloud.CloudError("this Mac isn't connected to an account")
    row = cloud.rpc("pair_start", {"p_device_name": name, "p_platform": SHORTCUTS_PLATFORM})[0]
    cloud.rpc("pair_claim_device", {"p_token": creds["device_token"], "p_code": row["code"]})
    res = cloud.rpc("pair_poll", {"p_poll_secret": row["poll_secret"]})[0]
    if res.get("status") != "linked" or not res.get("device_token"):
        raise cloud.CloudError("pairing the shortcuts failed: try again")
    return res["device_token"]


def list_devices(creds: Optional[dict] = None) -> List[dict]:
    """Appareils du compte (hors Macs) vus par ce Mac, avec leur statut ici."""
    creds = creds or cloud.load_credentials()
    if not creds:
        raise cloud.CloudError("this Mac isn't connected to an account")
    allowed = load_allowed()
    out = []
    for p in cloud.rpc("relay_peers", {"p_token": creds["device_token"]}) or []:
        mine = p.get("mine") is True
        out.append({"id": p["id"], "name": p.get("name") or "", "platform": p.get("platform") or "",
                    "status": "paired here" if mine else "allowed" if p["id"] in allowed else "not allowed"})
    return out


def allow_device(selector: str, creds: Optional[dict] = None) -> dict:
    """Autorise sur ce Mac un appareil qu'il n'a pas appairé. `selector` : début d'id ou nom exact."""
    devs = [d for d in list_devices(creds) if d["status"] == "not allowed"]
    sel = selector.strip()
    hit = [d for d in devs if d["id"].startswith(sel.lower()) or d["name"] == sel] if sel else devs
    if len(hit) != 1:
        raise cloud.CloudError("no single matching device: run `awaytap devices` and give its id"
                               if hit or sel else "no device waiting to be allowed")
    save_allowed(load_allowed() | {hit[0]["id"]})
    return hit[0]


def forget_device(selector: str) -> int:
    """Retire l'autorisation locale (l'appareil reste sur le compte : le dashboard le supprime)."""
    allowed = load_allowed()
    keep = {i for i in allowed if not i.startswith(selector.strip().lower())} if selector.strip() else allowed
    save_allowed(keep)
    return len(allowed) - len(keep)


def peer_fingerprints(creds: dict) -> List[str]:
    out = []
    for p in cloud.rpc("relay_peers", {"p_token": creds["device_token"]}) or []:
        try:
            out.append(f"{p['name']}: {e2e.fingerprint(base64.b64decode(p['pubkey']))}")
        except (ValueError, TypeError):
            continue
    return out
