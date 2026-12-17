"""Synchro facultative du Mac vers le compte Awaytap (Supabase, région Paris).

N'envoie que des métadonnées :
- sessions : projet, source, dates, durées, nombre de prompts, modèles, tokens ;
- état en direct : projet, outil, état (« travaille », « attend ta permission »…) ;
- résultats par jour : nombre de tours finis, ratés, arrêtés, de réponses refusées ou approuvées
  (outcomes.py) — que des nombres, ni projet ni texte.
Jamais : prompts, réponses, code, chemins complets, ni la commande en attente
(elle peut contenir des secrets). Les identifiants de session sont remplacés par
une empreinte HMAC dont la clé reste sur le Mac.

La clé d'appareil est stockée dans ~/.awaytap/credentials.json (0600) ; la base
n'en garde que l'empreinte SHA-256.
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import platform
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, List, Optional

from . import accounts, history, outcomes, registry

# Valeurs publiques (clé « publishable », faite pour être distribuée).
DEFAULT_URL = "https://mprdmqdnrmbkzvhithuw.supabase.co"
DEFAULT_KEY = "sb_publishable_1U7pwTpooYGJy8tZLXolAA_enyhOufV"
DEFAULT_SITE = "https://awaytap.com"  # bin/set-domain keeps this in step with the site
BATCH = 500
LIVE_EVERY_S = 5
FULL_EVERY_S = 60
RESEND_ALL_S = 24 * 3600  # renvoi complet de filet de sécurité, une fois par jour


class CloudError(Exception):
    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def _url() -> str:
    return os.environ.get("AWAYTAP_CLOUD_URL", DEFAULT_URL).rstrip("/")


def site_url() -> str:
    return os.environ.get("AWAYTAP_SITE_URL", DEFAULT_SITE).rstrip("/")


def pair_url(code: str) -> str:
    """The dashboard page that shows this code ready to confirm (one click, after sign-in)."""
    return f"{site_url()}/dashboard.html?pair={urllib.parse.quote(code)}"


def _key() -> str:
    return os.environ.get("AWAYTAP_CLOUD_KEY", DEFAULT_KEY)


def rpc(name: str, payload: dict, timeout: float = 20):
    req = urllib.request.Request(
        f"{_url()}/rest/v1/rpc/{name}", data=json.dumps(payload).encode(), method="POST",
        headers={"apikey": _key(), "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read() or b"{}")
        except ValueError:
            err = {}
        raise CloudError(err.get("message") or f"erreur HTTP {e.code}", str(err.get("code", ""))) from e
    except (urllib.error.URLError, OSError) as e:
        raise CloudError(f"server unreachable: {e}") from e


# --- Identifiants locaux --------------------------------------------------------

def _creds_path():
    return registry.awaytap_home() / "credentials.json"


def load_credentials() -> Optional[dict]:
    try:
        return json.loads(_creds_path().read_text())
    except (OSError, ValueError):
        return None


def _save_credentials(data: dict) -> None:
    path = _creds_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _id_secret_path():
    return registry.awaytap_home() / "id-secret"


def id_secret(adopt: Optional[str] = None) -> str:
    """Secret des identifiants de session, propre à ce Mac et stable d'un `awaytap link` à l'autre.

    Avant 0.4.5 il était recréé à chaque liaison, ce qui changeait l'identifiant de toutes les
    sessions. `adopt` reprend celui de la liaison en cours (installations existantes) pour que
    les identifiants déjà envoyés restent valables à la prochaine liaison."""
    path = _id_secret_path()
    try:
        value = path.read_text().strip()
        if len(value) >= 32:
            return value
    except OSError:
        pass
    value = adopt if adopt and len(adopt) >= 32 else secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    os.replace(tmp, path)
    return value


def revoke_on_server(creds: Optional[dict] = None, timeout: float = 5) -> bool:
    """Révoque la clé de ce Mac côté serveur (best effort : hors ligne, on continue).
    Une copie du fichier d'identifiants ne marchera plus. Les sessions restent sur le compte."""
    creds = creds if creds is not None else load_credentials()
    token = (creds or {}).get("device_token")
    if not token:
        return False
    try:
        return bool(rpc("revoke_self", {"p_token": token}, timeout=timeout))
    except CloudError:
        return False


def unlink(revoke: bool = True) -> bool:
    """Déconnecte ce Mac : révoque sa clé sur le serveur (si possible), retire la synchro de fond
    et efface la clé locale. Le secret des identifiants de session (id-secret) est gardé."""
    remove_sync_agent()
    creds = load_credentials()
    if revoke and creds:
        revoke_on_server(creds)
    try:
        _creds_path().unlink()
        return True
    except FileNotFoundError:
        return False


def device_name() -> str:
    try:
        name = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True,
                              timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        name = ""
    return (name or socket.gethostname() or "Mac")[:80]


# --- Appairage ------------------------------------------------------------------

def link(on_code: Callable[[str, float], None], poll_every: float = 2.0,
         sleep: Callable[[float], None] = time.sleep) -> dict:
    """Demande un code, l'affiche via on_code, attend la validation sur le site."""
    name = device_name()
    row = rpc("pair_start", {"p_device_name": name, "p_platform": "macos " + platform.mac_ver()[0]})[0]
    on_code(row["code"], 600)
    deadline = time.time() + 600
    while time.time() < deadline:
        sleep(poll_every)
        res = rpc("pair_poll", {"p_poll_secret": row["poll_secret"]})[0]
        if res["status"] == "linked":
            creds = {"device_token": res["device_token"], "device_name": name,
                     "hmac_secret": id_secret(), "linked_at": time.time()}
            _save_credentials(creds)
            return creds
        if res["status"] == "expired":
            break
    raise CloudError("code expired: run `awaytap link` again")


# --- Connect (consent page, several accounts) -------------------------------------------
# `awaytap connect` (and /awaytap:connect in Claude Code) opens awaytap.com/connect?code=…, which
# asks "Connect Claude Code to Awaytap?" with the Claude and Codex accounts found on this Mac.
# The ticked ones are the only ones synced. Works on a Mac not linked yet (it links it) and on a
# linked one (it changes which accounts are connected, the device stays the same).

CLIENTS = ("claude_code", "codex", "cli")


def connect_url(code: str) -> str:
    return f"{site_url()}/connect.html?code={urllib.parse.quote(code)}"


def connect(on_code: Callable[[str, float], None], client: str = "cli", poll_every: float = 2.0,
            sleep: Callable[[float], None] = time.sleep) -> dict:
    """Shows the consent page and waits for Yes. Returns {status, creds, accounts}: status is
    "linked" (new link), "approved" (accounts changed on a linked Mac) or "legacy" (server
    without connect_*: the old pairing ran, accounts unchanged)."""
    client = client if client in CLIENTS else "cli"
    found = accounts.discover()
    creds = load_credentials()
    name = (creds or {}).get("device_name") or device_name()
    payload = {"p_device_name": name, "p_platform": "macos " + platform.mac_ver()[0], "p_client": client,
               "p_accounts": [accounts.public(a) for a in found]}
    if creds:
        payload["p_token"] = creds["device_token"]
    try:
        row = rpc("connect_start", payload)[0]
    except CloudError as e:
        if e.code in ("PGRST202", "42883") and not creds:
            return {"status": "legacy", "creds": link(on_code, poll_every, sleep), "accounts": None}
        raise _revoked(e) from e
    on_code(row["code"], 600)
    deadline = time.time() + 600
    while time.time() < deadline:
        sleep(poll_every)
        res = rpc("connect_poll", {"p_poll_secret": row["poll_secret"]})[0]
        status = res["status"]
        if status in ("linked", "approved"):
            keys = {a.get("key") for a in (res.get("accounts") or []) if isinstance(a, dict)}
            chosen = [a for a in found if a["key"] in keys]
            accounts.save_connected([a["key"] for a in chosen])
            if status == "linked":
                creds = {"device_token": res["device_token"], "device_name": name,
                         "hmac_secret": id_secret(), "linked_at": time.time()}
                _save_credentials(creds)
            return {"status": status, "creds": creds, "accounts": chosen}
        if status == "declined":
            raise CloudError("connection declined on the website: nothing changed", "declined")
        if status == "expired":
            break
    raise CloudError("code expired: run `awaytap connect` again")


# --- Projets privés ---------------------------------------------------------------
# ~/.awaytap/privacy.json : {"exclude": ["client-*", "perso"], "mask_names": false}
# - exclude : motifs (comme dans un terminal : *, ?) comparés au nom du dossier, sans tenir
#   compte des majuscules. Un projet exclu n'est jamais envoyé, ni en direct ni dans
#   l'historique, et ses sessions déjà envoyées sont effacées du compte à la synchro suivante.
# - mask_names : remplace chaque nom de projet par un alias stable (« projet-3f9a1c »),
#   calculé avec la clé HMAC de ce Mac : le compte ne voit jamais le vrai nom.

def _privacy_path():
    return registry.awaytap_home() / "privacy.json"


def load_privacy() -> dict:
    try:
        data = json.loads(_privacy_path().read_text())
    except (OSError, ValueError):
        data = {}
    exclude = [str(p).strip() for p in data.get("exclude") or [] if str(p).strip()]
    return {"exclude": exclude[:200], "mask_names": bool(data.get("mask_names"))}


def save_privacy(settings: dict) -> None:
    path = _privacy_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {"exclude": sorted(set(settings.get("exclude") or []), key=str.lower),
             "mask_names": bool(settings.get("mask_names"))}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)


def is_excluded(project: str, settings: Optional[dict] = None) -> bool:
    settings = settings if settings is not None else load_privacy()
    name = (project or "").lower()
    return any(fnmatch.fnmatchcase(name, p.lower()) for p in settings["exclude"])


def shown_name(project: str, secret: Optional[str], settings: Optional[dict] = None) -> str:
    settings = settings if settings is not None else load_privacy()
    project = str(project or "")[:200]
    if settings["mask_names"] and secret and project:
        return "projet-" + hmac.new(secret.encode(), b"projet:" + project.encode(), hashlib.sha256).hexdigest()[:6]
    return project


# --- Synchro --------------------------------------------------------------------

def external_id(secret: str, session: dict) -> str:
    raw = f"{session.get('source', '')}:{session['id']}".encode()
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()[:40]


def forget_keys(sessions: List[dict], secret: str) -> List[dict]:
    """Ce qui identifie une session sur le compte, quel que soit le lien qui l'a envoyée.
    Le nom peut avoir été envoyé en clair ou masqué : on envoie les deux formes."""
    out, seen = [], set()
    for s in sessions:
        source = s.get("source") or "claude_code"
        for project in (shown_name(s.get("project"), secret, {"mask_names": False}),
                        shown_name(s.get("project"), secret, {"mask_names": True})):
            k = (source, project, s["started_at"])
            if project and k not in seen:
                seen.add(k)
                out.append({"source": source, "project": project, "started_at": s["started_at"]})
    return out


def session_payload(secret: str, s: dict, settings: Optional[dict] = None) -> dict:
    """Métadonnées seulement — liste blanche explicite des champs."""
    return {
        "external_id": external_id(secret, s),
        "source": s.get("source") or "claude_code",
        "project": shown_name(s.get("project"), secret, settings),
        "started_at": s["started_at"],
        "ended_at": s["ended_at"],
        "duration_s": int(s.get("duration_s") or 0),
        "active_s": int(s.get("active_s") or 0),
        "prompts": int(s.get("prompts") or 0),
        "models": {str(k)[:80]: int(v) for k, v in (s.get("models") or {}).items()},
        "tokens": {k: int(v) for k, v in (s.get("tokens") or {}).items()
                   if k in ("input", "output", "cache_read", "cache_creation")},
        # The Claude or Codex account it ran under (its email, or its folder name): one Mac can
        # connect several (accounts.py). A server without 0021 ignores the field.
        **({"account": str(s["account"])[:254]} if s.get("account") else {}),
    }


def live_payload(creds: Optional[dict] = None, settings: Optional[dict] = None) -> List[dict]:
    """État en direct, sans la commande en attente ni le chemin du dossier, ni les projets exclus."""
    settings = settings if settings is not None else load_privacy()
    secret = (creds or {}).get("hmac_secret")
    out = []
    for m in registry.list_live()[:20]:
        project = os.path.basename((m.get("cwd") or "").rstrip("/"))
        if is_excluded(project, settings):
            continue
        state = "outdated" if registry.is_outdated(m) else (m.get("state") or "starting")
        item = {"project": shown_name(project, secret, settings),
                "tool": str(m.get("tool") or "")[:20], "state": state[:20]}
        if m.get("account"):
            from . import usage
            used = usage.short(str(m["account"]))  # radar de limite : {"5h": 72, "7d": 30}
            if used:
                item["usage"] = used
        out.append(item)
    return out


def _state_path():
    return registry.awaytap_home() / "sync_state.json"


def load_sync_state() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _record(**fields) -> None:
    """Garde la trace de la dernière synchro (pour `awaytap doctor`) ; jamais bloquant."""
    try:
        state = dict(load_sync_state(), **fields)
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, path)
    except OSError:
        pass


def _revoked(e: CloudError) -> CloudError:
    if e.code == "28000":  # appareil révoqué depuis le site : rien à révoquer de plus
        unlink(revoke=False)
        return CloudError("this Mac was disconnected from your account (local key deleted)", e.code)
    return e


def _sent_path():
    return registry.awaytap_home() / "sync-sent.json"


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def _load_sent(creds: dict, settings: dict) -> Optional[dict]:
    """Ce qui a déjà été envoyé avec CETTE liaison et CES réglages ; None = tout renvoyer."""
    try:
        data = json.loads(_sent_path().read_text())
    except (OSError, ValueError):
        return None
    if data.get("link") != _digest([creds.get("device_token"), creds.get("hmac_secret"), creds.get("linked_at")]):
        return None  # nouvelle liaison
    if data.get("settings") != _digest(settings):
        return None  # projets privés ou masquage changés : exclusions à recalculer
    if time.time() - float(data.get("full_at") or 0) >= RESEND_ALL_S:
        return None
    return data


def _save_sent(creds: dict, settings: dict, sent: dict, full_at: float) -> None:
    try:
        path = _sent_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"link": _digest([creds.get("device_token"), creds.get("hmac_secret"), creds.get("linked_at")]),
                                   "settings": _digest(settings), "full_at": full_at, "sent": sent}))
        os.replace(tmp, path)
    except OSError:
        pass


PLAN_EVERY_S = 6 * 3600


def device_key(creds: Optional[dict]) -> str:
    """Identifie l'appareil connecté sans garder sa clé en double : l'empreinte de la clé."""
    token = (creds or {}).get("device_token") or ""
    return hashlib.sha256(token.encode()).hexdigest()[:16] if token else ""


def refresh_plan(creds: dict, force: bool = False) -> Optional[float]:
    """Pro accordé par le compte (parrainage, cadeau : migration 0022), lu au plus toutes les 6 h.
    Le serveur décide : le Mac ne garde que la date de fin, avec l'appareil qui l'a lue."""
    from . import plan
    cached = plan.server_cache()
    if not force and cached.get("device") == device_key(creds) and time.time() - float(cached.get("checked_at") or 0) < PLAN_EVERY_S:
        return cached.get("pro_until")
    try:
        rows = rpc("device_plan", {"p_token": creds["device_token"]})
    except CloudError:
        return cached.get("pro_until")  # serveur pas encore à jour ou réseau : on garde ce qu'on sait
    until = None
    if isinstance(rows, list) and rows and isinstance(rows[0], dict) and rows[0].get("pro_until"):
        try:
            from datetime import datetime
            until = datetime.fromisoformat(str(rows[0]["pro_until"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            until = None
    plan.save_server_cache({"device": device_key(creds), "checked_at": time.time(), "pro_until": until})
    return until


def _outcomes_path():
    return registry.awaytap_home() / "outcomes-sent.json"


def sync_outcomes(creds: dict, settings: Optional[dict] = None) -> int:
    """Envoie les décomptes de résultats par jour (outcomes.py) s'ils ont changé depuis le dernier
    envoi. Que des nombres. Un serveur sans cette fonction, ou un échec réseau, ne gêne jamais la
    synchro des sessions : seul un appareil révoqué remonte. Renvoie le nombre de lignes envoyées."""
    settings = settings if settings is not None else load_privacy()
    rows = outcomes.daily_counts(excluded=lambda p: is_excluded(p, settings))
    stamp = _digest([creds.get("device_token"), rows])
    try:
        if json.loads(_outcomes_path().read_text()).get("digest") == stamp:
            return 0
    except (OSError, ValueError):
        pass
    def send(batch: list) -> None:
        for i in range(0, len(batch), 1000):
            rpc("sync_outcomes", {"p_token": creds["device_token"], "p_rows": batch[i:i + 1000]})

    try:
        try:
            send(rows)
        except CloudError as e:
            if e.code != "23514":
                raise
            # Serveur d'avant la migration 0022 : ni Gemini / Aider, ni temps d'attente. On envoie le reste.
            send([r for r in rows if r["source"] in ("claude_code", "codex") and r["kind"] in outcomes.KINDS])
    except CloudError as e:
        if e.code == "28000":
            err = _revoked(e)
            _record(last_error=str(err), last_error_at=time.time())
            raise err from e
        return 0  # PGRST202 : serveur pas encore à jour ; sinon réseau : on réessaie à la prochaine passe
    try:
        _outcomes_path().write_text(json.dumps({"digest": stamp}))
    except OSError:
        pass
    return len(rows)


def sync_once(creds: dict, include_history: bool = True, full: bool = False) -> int:
    """Envoie l'état en direct et, avec include_history, les sessions qui ont changé depuis le
    dernier envoi (empreinte locale par session). Tout est renvoyé une fois par jour, après un
    nouveau `awaytap link`, après un changement de réglages de confidentialité, ou avec full=True.
    Renvoie le nombre de sessions envoyées."""
    settings = load_privacy()
    sessions = history.load_sessions() if include_history else []
    kept = [s for s in sessions if not is_excluded(s.get("project"), settings)]
    id_secret(adopt=creds["hmac_secret"])  # installations d'avant 0.4.5 : garder ces identifiants au prochain link
    excluded = [s for s in sessions if is_excluded(s.get("project"), settings)]
    forgotten = [external_id(creds["hmac_secret"], s) for s in excluded]
    payloads = [session_payload(creds["hmac_secret"], s, settings) for s in kept]
    live = live_payload(creds, settings)
    previous = None if (full or not include_history) else _load_sent(creds, settings)
    everything = include_history and previous is None
    hashes = {p["external_id"]: _digest(p) for p in payloads}
    if include_history and previous is not None:
        done = previous.get("sent") or {}
        todo = [p for p in payloads if done.get(p["external_id"]) != hashes[p["external_id"]]]
    else:
        todo = payloads
    sent = 0
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)] or [[]]
    for batch in batches:
        try:
            rpc("sync_sessions", {"p_token": creds["device_token"], "p_sessions": batch, "p_live": live})
            sent += len(batch)
        except CloudError as e:
            err = _revoked(e)
            _record(last_error=str(err), last_error_at=time.time())
            raise err from e
    if not everything:
        excluded, forgotten = [], []  # exclusions : recalculées à chaque renvoi complet
    # Projets exclus après coup : on efface du compte ce qui avait déjà été envoyé, par ce Mac ou
    # par un autre lien du compte (v2 : par contenu). Serveur sans v2 : v1, par identifiant.
    keys = forget_keys(excluded, creds["hmac_secret"])
    use_v1 = False
    for i in range(0, len(keys), 1000):
        try:
            rpc("forget_sessions_v2", {"p_token": creds["device_token"], "p_keys": keys[i:i + 1000]})
        except CloudError as e:
            if e.code in ("PGRST202", "42883"):
                use_v1 = True
                break
            err = _revoked(e)
            _record(last_error=str(err), last_error_at=time.time())
            raise err from e
    for i in range(0, len(forgotten) if use_v1 else 0, 1000):
        try:
            rpc("forget_sessions", {"p_token": creds["device_token"], "p_external_ids": forgotten[i:i + 1000]})
        except CloudError as e:
            err = _revoked(e)
            _record(last_error=str(err), last_error_at=time.time())
            raise err from e
    if include_history:
        sync_outcomes(creds, settings)
        refresh_plan(creds)
        if everything:
            _save_sent(creds, settings, hashes, time.time())
        else:
            _save_sent(creds, settings, hashes, float(previous["full_at"]))  # tout est à jour côté serveur
        _record(last_ok=time.time(), sessions=len(payloads), last_sent=sent, last_error=None,
                **({"excluded": len(forgotten)} if everything else {}))
    return sent


SYNC_LABEL = "com.awaytap.sync"


def _sync_plist() -> "Path":
    from pathlib import Path
    return Path(os.environ.get("HOME") or Path.home()) / "Library" / "LaunchAgents" / f"{SYNC_LABEL}.plist"


def install_sync_agent() -> bool:
    """La synchro tourne aussi sans l'app de la barre de menus : LaunchAgent lancé à l'ouverture de
    session et relancé s'il s'arrête. Sans lui, fermer l'app ou redémarrer le Mac figeait le tableau
    de bord. Ne fait rien hors d'une installation réelle (~/.awaytap/app/bin/awaytap) ni hors macOS."""
    bin_path = registry.awaytap_home() / "app" / "bin" / "awaytap"
    plist = _sync_plist()
    if platform.system() != "Darwin" or not bin_path.exists() or plist.exists():
        return False
    log = registry.awaytap_home() / "sync.log"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{SYNC_LABEL}</string>
  <key>ProgramArguments</key><array><string>{bin_path}</string><string>sync</string><string>--watch</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
""")
    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True)
    subprocess.run(["launchctl", "kickstart", f"gui/{uid}/{SYNC_LABEL}"], capture_output=True)
    return True


def remove_sync_agent() -> None:
    """Retire le LaunchAgent, seulement s'il lance CETTE installation : une autre copie d'Awaytap
    (tests, dossier AWAYTAP_HOME différent) ne doit jamais toucher la synchro réelle du Mac."""
    plist = _sync_plist()
    try:
        ours = str(registry.awaytap_home() / "app" / "bin" / "awaytap") in plist.read_text()
    except OSError:
        return
    if ours:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)], capture_output=True)
        plist.unlink(missing_ok=True)


def _sync_lock():
    """Une seule boucle de synchro par Mac, même si l'app et le LaunchAgent tournent tous les deux."""
    import fcntl
    path = registry.awaytap_home() / "sync.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def watch(log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep) -> None:
    """Boucle de fond (LaunchAgent com.awaytap.sync, ou Awaytap.app) : état en direct toutes les 5 s,
    historique toutes les 60 s. Lance aussi le relais en ligne (Watch hors du Wi-Fi), qui attend tout
    seul que le Mac soit relié. Si une autre boucle tient déjà le verrou, celle-ci attend son tour."""
    from . import relay
    relay.start_in_background(log)
    last_live, last_full, failures, lock, agent_checked = None, 0.0, 0, None, False
    last_update_check = 0.0
    while True:
        creds = load_credentials()
        if not creds:
            sleep(10)  # pas encore relié : on attend `awaytap link`
            continue
        if not agent_checked:
            agent_checked = True
            try:
                install_sync_agent()  # Mac relié avant cette version : on ajoute la synchro de fond
            except OSError:
                pass
        if lock is None:
            lock = _sync_lock()
            if lock is None:
                sleep(30)  # une autre boucle synchronise déjà ce Mac
                continue
        now = time.time()
        if now - last_update_check >= 3600:
            last_update_check = now
            from . import update
            if update.installed_version():
                update.check_weekly(now)  # une requête par semaine au plus ; n'installe jamais rien
        live = live_payload(creds)
        try:
            if now - last_full >= FULL_EVERY_S:
                n = sync_once(creds, include_history=True)
                last_full, last_live = now, live
                log(f"synchro : {n} session(s)")
            elif live != last_live:
                sync_once(creds, include_history=False)
                last_live = live
            failures = 0
        except CloudError as e:
            if e.code == "28000":
                log(f"sync stopped: {e}")
                continue
            failures += 1
            wait = backoff(failures)
            log(f"sync failed: {e} (retrying in {int(wait)} s)")
            sleep(wait)
            continue
        sleep(LIVE_EVERY_S)


def backoff(failures: int) -> float:
    """Attente après des échecs consécutifs : 10 s, 20 s, 40 s… plafonnée à 5 min."""
    return float(min(300, 5 * 2 ** max(1, failures)))
