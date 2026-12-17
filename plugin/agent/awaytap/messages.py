"""`awaytap messages` : piloter sa session depuis l'app Messages de l'iPhone (prototype, opt-in).

Tout reste sur le Mac, aucun serveur :
- lecture seule de ~/Library/Messages/chat.db (sqlite) : il faut l'Accès complet au disque ;
- on ne regarde QUE la conversation « avec soi-même » (ton propre numéro / Apple ID),
  jamais les autres conversations ;
- un message qui commence par le préfixe (`@a` par défaut, ou `away`) est traité :
    @a approve | yes | ok    valide la permission en attente
    @a deny | no             la refuse
    @a stop                  interrompt l'agent
    @a status                état en une ligne
    @a help                  rappel des commandes
    @a loop <nom>            lance une boucle de prompts (awaytap loop)
    @a <texte>               tapé dans la session, comme la dictée
- les réponses partent par AppleScript (app Messages) dans la même conversation :
  une ligne d'état, jamais de code, de commande ni de contenu de fichier.

Mêmes règles que le bracelet et la Watch : le pont passe par `inject.send` / `inject.action`,
donc le lanceur refuse `approve` si l'agent n'attend pas vraiment une permission. En plus,
`approve` ne vise que la permission annoncée par message : si une autre est apparue entre-temps,
le pont la décrit et demande de renvoyer `approve`.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import inject, loops, quiet, registry, remote
from . import state as st

DEFAULT_PREFIXES = ("@a", "away")
REPLY_MARK = "⌚ Awaytap"            # toutes nos réponses commencent par là : jamais relues comme commande
POLL_S = 1.0
NOTIFY_WINDOW_S = 3 * 3600           # notifications seulement si tu as écrit au pont depuis moins de 3 h
DEDUPE_WINDOW_S = 15                 # copie envoyée + copie reçue du même message = une seule commande
CHAT_STYLE_DIRECT = 45               # 43 = groupe ; on ignore les groupes
APPLE_EPOCH = 978307200              # 2001-01-01 en temps Unix

APPROVE_WORDS = {"approve", "yes", "ok", "oui", "y"}
DENY_WORDS = {"deny", "no", "non", "n"}

FDA_HELP = """Awaytap needs Full Disk Access to read your Messages database (read-only).

Why: macOS keeps every iMessage in ~/Library/Messages/chat.db and only apps with
Full Disk Access can open it. Awaytap reads ONLY your conversation with yourself
(messages you send to your own number / Apple ID), never any other chat.
Nothing leaves this Mac: no server, no upload, replies go through the Messages app.

1. Open System Settings › Privacy & Security › Full Disk Access
   (or run: open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles")
2. Turn on the app that runs Awaytap: your terminal (Terminal, iTerm, …){extra}
3. Quit and reopen that terminal, then run `awaytap messages enable` again."""


class MessagesError(Exception):
    pass


# --- Réglages -------------------------------------------------------------------

def _config_path() -> Path:
    return registry.awaytap_home() / "messages.json"


def load_config() -> dict:
    try:
        cfg = json.loads(_config_path().read_text())
    except (OSError, ValueError):
        cfg = {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("handles", [])
    cfg.setdefault("prefixes", list(DEFAULT_PREFIXES))
    cfg.setdefault("last_rowid", 0)
    cfg.setdefault("notify", "after_message")  # after_message | always | off
    return cfg


def save_config(cfg: dict) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, path)


# --- chat.db (lecture seule) ------------------------------------------------------

def db_path() -> Path:
    return Path(os.environ.get("AWAYTAP_CHAT_DB", Path.home() / "Library" / "Messages" / "chat.db"))


def open_db(path: Optional[Path] = None) -> sqlite3.Connection:
    """Ouvre chat.db en lecture seule. MessagesError avec l'explication si l'accès est refusé."""
    path = path or db_path()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.execute("SELECT 1 FROM message LIMIT 1").fetchall()
        return conn
    except sqlite3.Error as e:
        msg = str(e).lower()
        if "authorization denied" in msg or "unable to open" in msg or "not permitted" in msg:
            raise MessagesError("no Full Disk Access") from e
        raise MessagesError(f"can't read {path}: {e}") from e


def normalize_handle(h: str) -> str:
    """`+33 6 12…`, `tel:+336…`, `E:Me@iCloud.com` → forme comparable."""
    h = (h or "").strip()
    h = re.sub(r"^(?:[EP]:|tel:|mailto:)", "", h, flags=re.I)
    if "@" in h:
        return h.lower()
    digits = re.sub(r"[^\d+]", "", h)
    return digits


def guess_self_handles(conn: sqlite3.Connection) -> List[str]:
    """Tes adresses iMessage, déduites des comptes utilisés pour écrire (aucun contenu lu)."""
    found: Dict[str, None] = {}
    for col in ("account_login", "last_addressed_handle"):
        try:
            rows = conn.execute(f"SELECT DISTINCT {col} FROM chat WHERE {col} IS NOT NULL AND {col} != ''")
        except sqlite3.Error:
            continue
        for (v,) in rows:
            n = normalize_handle(v)
            if n:
                found[n] = None
    return list(found)


def self_chats(conn: sqlite3.Connection, handles: Iterable[str]) -> List[int]:
    """ROWID des conversations à deux dont l'interlocuteur est toi-même."""
    wanted = {normalize_handle(h) for h in handles}
    ids = []
    for rowid, ident, style in conn.execute("SELECT ROWID, chat_identifier, style FROM chat"):
        if style == CHAT_STYLE_DIRECT and normalize_handle(ident) in wanted:
            ids.append(rowid)
    return ids


def decode_attributed_body(blob: Optional[bytes]) -> Optional[str]:
    """Texte d'un `attributedBody` (NSAttributedString archivé en typedstream).

    Depuis macOS 13, `message.text` est souvent vide et le texte n'est que là.
    Format : … b"NSString" + 5 octets + longueur + UTF-8. Longueur sur 1 octet,
    ou 0x81 + 2 octets (petit-boutiste), ou 0x82 + 4 octets.
    """
    if not blob:
        return None
    i = blob.find(b"NSString")
    if i < 0:
        return None
    p = i + len(b"NSString") + 5
    if p >= len(blob):
        return None
    n = blob[p]
    p += 1
    if n == 0x81:
        n, p = int.from_bytes(blob[p:p + 2], "little"), p + 2
    elif n == 0x82:
        n, p = int.from_bytes(blob[p:p + 4], "little"), p + 4
    raw = blob[p:p + n]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace")


def max_rowid(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]


def new_messages(conn: sqlite3.Connection, chat_ids: List[int], handles: Iterable[str],
                 after: int) -> List[dict]:
    """Messages de la conversation avec toi-même, après `after`. Tout autre chat est ignoré."""
    if not chat_ids:
        return []
    mine = {normalize_handle(h) for h in handles}
    marks = ",".join("?" * len(chat_ids))
    rows = conn.execute(
        f"""SELECT m.ROWID, m.guid, m.text, m.attributedBody, m.is_from_me, m.date, h.id
            FROM message m
            JOIN chat_message_join j ON j.message_id = m.ROWID
            LEFT JOIN handle h ON h.ROWID = m.handle_id
            WHERE m.ROWID > ? AND j.chat_id IN ({marks})
            ORDER BY m.ROWID""",
        (after, *chat_ids)).fetchall()
    out = []
    for rowid, guid, text, body, from_me, date, sender in rows:
        # Copie reçue : l'expéditeur doit être une de tes adresses (sécurité en plus du chat).
        if not from_me and normalize_handle(sender or "") not in mine:
            continue
        text = text or decode_attributed_body(body) or ""
        text = text.replace("￼", "").strip()  # pièces jointes
        out.append({"rowid": rowid, "guid": guid, "text": text, "from_me": bool(from_me),
                    "at": apple_time(date)})
    return out


def apple_time(date) -> float:
    if not date:
        return time.time()
    d = float(date)
    if d > 1e12:  # nanosecondes depuis 2001 (macOS 10.13+)
        d /= 1e9
    return d + APPLE_EPOCH


# --- Commandes -------------------------------------------------------------------

def parse(text: str, prefixes: Iterable[str]) -> Optional[Tuple[str, str]]:
    """(commande, argument) si le message s'adresse à Awaytap, sinon None."""
    t = (text or "").strip()
    if not t or t.startswith(REPLY_MARK):
        return None
    low = t.lower()
    for p in sorted(prefixes, key=len, reverse=True):
        pl = p.lower()
        if low == pl:
            return ("help", "")
        if low.startswith(pl) and (not pl[-1].isalnum() or not low[len(pl)].isalnum()):
            rest = t[len(p):].lstrip(" :,").strip()
            break
    else:
        return None
    word = rest.lower().rstrip(".!")
    if word in APPROVE_WORDS:
        return ("approve", "")
    if word in DENY_WORDS:
        return ("deny", "")
    if word in ("stop", "status", "help", "?"):
        return ("help" if word == "?" else word, "")
    if not rest:
        return ("help", "")
    return ("send", rest)


def tool_only(pending: Optional[str]) -> str:
    """`Bash · rm -rf build` → `Bash` : on n'envoie jamais la commande ni le chemin par message."""
    return (pending or "an action").split(" · ")[0].strip()[:40] or "an action"


def project(meta: dict) -> str:
    return os.path.basename((meta.get("cwd") or "").rstrip("/")) or "session"


def asks_for(m: dict) -> str:
    """« Bash (Runs the tests (npm) · low risk) » : l'outil, et ce que fait la demande, jamais la commande."""
    from .explain import wrist_line
    why = wrist_line(m.get("explain") or {})
    return f"{tool_only(m.get('pending'))} ({why})" if why else tool_only(m.get("pending"))


def status_line() -> str:
    live = [m for m in registry.list_live() if not registry.is_outdated(m)]
    if not live:
        return "No session running. Start one on the Mac with `awaytap claude`."
    parts = []
    for m in live[:3]:
        s = m.get("state")
        if s == st.PERMISSION:
            parts.append(f"{project(m)}: needs approval for {asks_for(m)}")
        else:
            parts.append(f"{project(m)}: {st_label(s)}")
    return " · ".join(parts)


def st_label(s: Optional[str]) -> str:
    return {st.IDLE: "waiting for your prompt", st.WORKING: "working", st.STARTING: "starting",
            st.ENDED: "ended"}.get(s or "", s or "?")


HELP = ("Commands: '@a <text>' types it in the session · '@a approve' / '@a deny' · "
        "'@a stop' · '@a status'")


class Bridge:
    """Boucle du pont. `send_reply` est injectable pour les tests."""

    def __init__(self, cfg: dict, conn: sqlite3.Connection,
                 send_reply: Optional[Callable[[str], None]] = None) -> None:
        self.cfg = cfg
        self.conn = conn
        self.chat_ids = self_chats(conn, cfg["handles"])
        self.send_reply = send_reply or (lambda text: send_imessage(cfg["handles"][0], text))
        self.seen: List[Tuple[str, float, bool]] = []   # (texte, heure du message, envoyé par moi)
        self.last_command_at = 0.0
        self.announced: Optional[Tuple[str, float]] = None   # (session, state_since) annoncée
        self.states: Dict[str, Tuple[str, float]] = {}       # session → (état, depuis)
        self._snapshot_states()

    # -- entrée
    def poll_once(self) -> List[str]:
        """Traite les nouveaux messages ; renvoie les réponses envoyées (pour les tests)."""
        sent = []
        msgs = new_messages(self.conn, self.chat_ids, self.cfg["handles"], self.cfg["last_rowid"])
        for m in msgs:
            self.cfg["last_rowid"] = max(self.cfg["last_rowid"], m["rowid"])
            cmd = parse(m["text"], self.cfg["prefixes"])
            if cmd is None or self._duplicate(m):
                continue
            if time.time() - m["at"] > 600:  # Mac en veille longtemps : on n'exécute pas un vieux message
                sent.append(self.reply("Ignored a message older than 10 min (Mac was asleep?). Send it again."))
                continue
            self.last_command_at = time.time()
            sent.append(self.reply(self.handle(*cmd)))
        if msgs:
            save_config(self.cfg)
        sent += self.watch_sessions()
        return sent

    def _duplicate(self, m: dict) -> bool:
        """Dans la conversation avec soi-même, un message peut figurer deux fois : la copie
        envoyée (is_from_me=1) et la copie reçue (is_from_me=0), à quelques secondes d'écart.
        Un vrai second envoi (ex. `approve` pour confirmer) vient du même côté : il passe."""
        key = " ".join(m["text"].lower().split())
        self.seen = [s for s in self.seen if abs(m["at"] - s[1]) < DEDUPE_WINDOW_S]
        for i, (k, at, mine) in enumerate(self.seen):
            if k == key and mine != m["from_me"]:
                del self.seen[i]
                return True
        self.seen.append((key, m["at"], m["from_me"]))
        return False

    def handle(self, cmd: str, arg: str) -> str:
        if cmd == "help":
            return HELP
        if cmd == "status":
            return status_line()
        try:
            if cmd == "send":
                meta = remote._target(None)
                if meta is None:
                    return "No session running. Start one on the Mac with `awaytap claude`."
                looped = loops.dispatch(arg, meta["id"])
                if looped:
                    return looped
                inject.send(arg, meta["id"])
                return f"Sent to {project(meta)}."
            meta = remote._target(cmd)
            if meta is None:
                return "No session running."
            if cmd in ("approve", "deny"):
                if meta.get("state") != st.PERMISSION:
                    return f"Nothing to {cmd}: {project(meta)} is {st_label(meta.get('state'))}."
                key = (meta["id"], meta.get("state_since", 0))
                if self.announced != key:
                    # Pas annoncée (ou une autre est apparue) : décrire, ne rien valider.
                    self.announced = key
                    return (f"{project(meta)} is asking for {tool_only(meta.get('pending'))}. "
                            f"Send '@a {cmd}' again to confirm.")
            inject.action(cmd, meta["id"], via="imessage")
            self.announced = None
            done = {"approve": "Approved", "deny": "Denied", "stop": "Stopped"}[cmd]
            return f"{done} ({project(meta)})."
        except inject.InjectError as e:
            return f"Refused: {e}"

    # -- sortie : changements d'état
    def _snapshot_states(self) -> None:
        for m in registry.list_live():
            self.states[m["id"]] = (m.get("state"), m.get("state_since", 0))

    def _notify_on(self) -> bool:
        mode = self.cfg.get("notify")
        if mode == "always":
            return True
        if mode == "off":
            return False
        return time.time() - self.last_command_at < NOTIFY_WINDOW_S

    def watch_sessions(self) -> List[str]:
        sent = []
        live = [m for m in registry.list_live() if not registry.is_outdated(m)]
        for m in live:
            now = (m.get("state"), m.get("state_since", 0))
            before = self.states.get(m["id"])
            self.states[m["id"]] = now
            if before == now or not self._notify_on():
                continue
            if now[0] == st.PERMISSION and quiet.held_back(m):
                self.states[m["id"]] = before  # ne pas déranger : annoncée plus tard, par l'escalade
                continue
            if now[0] == st.PERMISSION:
                self.announced = (m["id"], now[1])
                sent.append(self.reply(f"{project(m)} needs approval for {asks_for(m)}. "
                                       "Reply '@a approve' or '@a deny'."))
            elif now[0] == st.IDLE and before and before[0] in (st.WORKING, st.PERMISSION):
                sent.append(self.reply(f"{project(m)} finished, waiting for your prompt."))
        for gone in set(self.states) - {m["id"] for m in live}:
            del self.states[gone]
        return sent

    def reply(self, text: str) -> str:
        line = f"{REPLY_MARK}: {' '.join(text.split())}"[:300]
        try:
            self.send_reply(line)
        except MessagesError as e:
            print(f"awaytap messages: reply not sent: {e}", file=sys.stderr)
        return line


# --- Envoi (AppleScript) -----------------------------------------------------------

_SEND_SCRIPT = """on run argv
  set theHandle to item 1 of argv
  set theText to item 2 of argv
  tell application "Messages"
    set svc to 1st account whose service type = iMessage
    try
      send theText to participant theHandle of svc
    on error
      send theText to buddy theHandle of svc
    end try
  end tell
end run"""


def send_imessage(handle: str, text: str) -> None:
    """Envoie `text` à `handle` via l'app Messages. Texte passé en argument : pas d'injection AppleScript."""
    try:
        r = subprocess.run(["osascript", "-e", _SEND_SCRIPT, handle, text],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        raise MessagesError(str(e)) from e
    if r.returncode != 0:
        err = r.stderr.strip()
        if "-1743" in err or "not allowed" in err.lower():
            err = "macOS blocked Awaytap from controlling Messages: allow it in System Settings › Privacy & Security › Automation"
        raise MessagesError(err or f"osascript exit {r.returncode}")


# --- CLI -----------------------------------------------------------------------------

def _fda_help() -> str:
    extra = ""
    if os.environ.get("AWAYTAP_PARENT_PID"):
        extra = " — here it's Awaytap.app"
    return FDA_HELP.format(extra=extra)


def cmd_enable(handle: Optional[str], prefix: Optional[str], notify: Optional[str]) -> int:
    print("iMessage bridge (prototype): text your running session from the Messages app.\n")
    try:
        conn = open_db()
    except MessagesError as e:
        if "Full Disk Access" in str(e):
            print(_fda_help())
        else:
            print(f"awaytap: {e}", file=sys.stderr)
        return 1
    cfg = load_config()
    if handle:
        handles = [normalize_handle(handle)]
    else:
        guesses = guess_self_handles(conn)
        with_chat = [h for h in guesses if self_chats(conn, [h])]
        handles = with_chat or guesses[:1]
    if not handles:
        print("Couldn't find your iMessage address. Run: awaytap messages enable --handle +33612345678 (or your Apple ID email)")
        return 1
    cfg.update(enabled=True, handles=handles, last_rowid=max_rowid(conn))  # rien d'avant n'est rejoué
    if prefix:
        cfg["prefixes"] = [prefix]
    if notify:
        cfg["notify"] = notify
    save_config(cfg)
    chats = self_chats(conn, handles)
    print(f"✓ Enabled. Listening to your conversation with yourself: {', '.join(handles)}")
    if not chats:
        print("  No conversation with yourself yet: on your iPhone, open Messages and send")
        print(f"  '{cfg['prefixes'][0]} status' to your own number or Apple ID, then run `awaytap messages run`.")
    print("  Every other conversation is ignored. Nothing leaves this Mac.")
    print(f"\nFrom your iPhone, text yourself:  {cfg['prefixes'][0]} status   ·   {cfg['prefixes'][0]} approve   ·   "
          f"{cfg['prefixes'][0]} fix the failing test")
    print("Then keep the bridge running on this Mac:  awaytap messages run")
    print("(The first reply asks macOS to let your terminal control Messages: click OK.)")
    return 0


def cmd_disable() -> int:
    cfg = load_config()
    cfg["enabled"] = False
    save_config(cfg)
    print("iMessage bridge disabled. You can also remove Full Disk Access from your terminal.")
    return 0


def cmd_status() -> int:
    cfg = load_config()
    print(f"iMessage bridge: {'enabled' if cfg['enabled'] else 'disabled'}")
    if cfg["handles"]:
        print(f"  your address: {', '.join(cfg['handles'])}")
    print(f"  prefix: {' or '.join(cfg['prefixes'])}  ·  notifications: {cfg['notify']}")
    try:
        conn = open_db()
        print(f"  Messages database: readable · self conversations found: {len(self_chats(conn, cfg['handles']))}")
    except MessagesError as e:
        print(f"  Messages database: {e}")
    return 0


def cmd_test() -> int:
    """Envoie un message de test à toi-même (vérifie l'autorisation Automation)."""
    cfg = load_config()
    if not cfg["handles"]:
        print("Run `awaytap messages enable` first.")
        return 1
    try:
        send_imessage(cfg["handles"][0], f"{REPLY_MARK}: bridge test. {status_line()}")
    except MessagesError as e:
        print(f"awaytap: {e}", file=sys.stderr)
        return 1
    print("✓ Test message sent to yourself.")
    return 0


def cmd_run() -> int:
    cfg = load_config()
    if not cfg["enabled"]:
        print("The iMessage bridge is off. Turn it on with `awaytap messages enable`.")
        return 1
    try:
        conn = open_db()
    except MessagesError as e:
        print(_fda_help() if "Full Disk Access" in str(e) else f"awaytap: {e}")
        return 1
    bridge = Bridge(cfg, conn)
    if not bridge.chat_ids:
        print("Waiting for your first message to yourself…")
    print(f"iMessage bridge running for {', '.join(cfg['handles'])}. Ctrl-C to stop.")
    try:
        while True:
            if not bridge.chat_ids:  # conversation créée après le lancement
                bridge.chat_ids = self_chats(conn, cfg["handles"])
            try:
                quiet.tick()
            except OSError:
                pass
            try:
                for line in bridge.poll_once():
                    print(f"  → {line}")
            except sqlite3.Error as e:  # base verrouillée un instant par Messages
                print(f"  (database busy: {e})", file=sys.stderr)
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        return 0


def main(args) -> int:
    action = args.action
    if action == "enable":
        return cmd_enable(args.handle, args.prefix, args.notify)
    if action == "disable":
        return cmd_disable()
    if action == "run":
        return cmd_run()
    if action == "test":
        return cmd_test()
    return cmd_status()
