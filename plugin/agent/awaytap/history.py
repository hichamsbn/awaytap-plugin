"""Historique des sessions Claude Code, lu dans ~/.claude/projects/**/<session>.jsonl.

Ne lit que des métadonnées : dates, dossier, modèles, tokens, nombre de prompts.
Jamais le contenu des messages, du code ou des résultats d'outils.

Particularités du format réel (vérifiées sur des fichiers existants) :
- un même message assistant est écrit sur plusieurs lignes (une par bloc de
  contenu) avec le même `message.id` : on compte ses tokens une seule fois ;
- des messages `<synthetic>` (internes à Claude Code) : ignorés ;
- des lignes tronquées (fichier en cours d'écriture) : ignorées ;
- des fichiers de plusieurs centaines de Mo : lecture ligne par ligne, plus un
  cache par (taille, date de modification) pour ne pas tout relire.
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .registry import awaytap_home

# Au-delà de ce silence entre deux messages, on considère que tu ne codais plus.
ACTIVE_GAP_S = 5 * 60
CACHE_VERSION = 2


def claude_projects_dir() -> Path:
    return Path(os.environ.get("AWAYTAP_CLAUDE_PROJECTS", Path.home() / ".claude" / "projects"))


def _ts(value) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _is_human_prompt(entry: dict) -> bool:
    """Un vrai prompt tapé (ou dicté), pas un résultat d'outil ni un message interne."""
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("toolUseResult") is not None:
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text" for b in content) and not any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return False


def parse_session(path: Path) -> Optional[dict]:
    """Résumé (métadonnées seulement) d'un fichier de session. None si vide."""
    timestamps: List[float] = []
    cwd = None
    version = None
    entrypoint = None
    title = None
    prompts = 0
    models: Counter = Counter()
    tokens = Counter()
    seen_messages = set()
    bad_lines = 0

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                bad_lines += 1
                continue
            if not isinstance(e, dict):
                continue
            kind = e.get("type")
            if kind == "custom-title" and e.get("customTitle"):
                title = e["customTitle"]  # titre choisi par l'utilisateur, pas du contenu
            if kind not in ("user", "assistant"):
                continue
            t = _ts(e.get("timestamp"))
            if t is not None:
                timestamps.append(t)
            cwd = cwd or e.get("cwd")
            version = e.get("version") or version
            entrypoint = entrypoint or e.get("entrypoint")

            if kind == "user":
                if _is_human_prompt(e):
                    prompts += 1
                continue

            msg = e.get("message") or {}
            model = msg.get("model")
            mid = msg.get("id") or e.get("requestId") or e.get("uuid")
            if not model or model == "<synthetic>" or mid in seen_messages:
                continue
            seen_messages.add(mid)
            models[model] += 1
            usage = msg.get("usage") or {}
            for key, field in (("input", "input_tokens"), ("output", "output_tokens"),
                               ("cache_read", "cache_read_input_tokens"),
                               ("cache_creation", "cache_creation_input_tokens")):
                if isinstance(usage.get(field), int):
                    tokens[key] += usage[field]

    if not timestamps:
        return None
    timestamps.sort()
    active = sum(b - a for a, b in zip(timestamps, timestamps[1:]) if b - a <= ACTIVE_GAP_S)
    return {
        "source": "claude_code",
        "id": path.stem,
        "project": os.path.basename(cwd.rstrip("/")) if cwd else path.parent.name,
        "cwd": cwd,
        "title": title,
        "started_at": timestamps[0],
        "ended_at": timestamps[-1],
        "duration_s": round(timestamps[-1] - timestamps[0]),
        "active_s": round(active),
        "prompts": prompts,
        "assistant_messages": sum(models.values()),
        "models": dict(models),
        "tokens": {k: tokens[k] for k in ("input", "output", "cache_read", "cache_creation")},
        "version": version,
        "entrypoint": entrypoint,
        "bad_lines": bad_lines,
    }


def _session_files(root: Path) -> Iterable[Path]:
    # Une session = un fichier <uuid>.jsonl directement dans le dossier du projet.
    # (Les sous-dossiers contiennent les sous-agents et résultats d'outils.)
    if not root.exists():
        return []
    return sorted(root.glob("*/*.jsonl"))


# --- Codex --------------------------------------------------------------------
# ~/.codex/sessions/AAAA/MM/JJ/rollout-<date>-<uuid>.jsonl, une ligne = {timestamp, type, payload} :
#   session_meta  {id, cwd, cli_version, …}
#   turn_context  {cwd, model, …}               (un par tour)
#   event_msg     {type: "user_message" | "token_count" | "agent_message" | …}
#   response_item (messages et appels d'outils : jamais lus ici)

def codex_sessions_dir() -> Path:
    return Path(os.environ.get("AWAYTAP_CODEX_SESSIONS", Path.home() / ".codex" / "sessions"))


def _codex_files(root: Path) -> Iterable[Path]:
    if not root.exists():
        return []
    return sorted(root.rglob("rollout-*.jsonl"))


def parse_codex_session(path: Path) -> Optional[dict]:
    timestamps: List[float] = []
    session_id = cwd = version = None
    prompts = 0
    models: Counter = Counter()
    usage: dict = {}
    bad_lines = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                bad_lines += 1
                continue
            if not isinstance(e, dict):
                continue
            kind, payload = e.get("type"), e.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if kind == "session_meta":
                session_id = payload.get("id") or session_id
                cwd = cwd or payload.get("cwd")
                version = payload.get("cli_version") or version
                continue
            if kind == "turn_context":
                cwd = cwd or payload.get("cwd")
                if payload.get("model"):
                    models[payload["model"]] += 1
                continue
            if kind != "event_msg":
                continue
            t = _ts(e.get("timestamp"))
            if t is not None:
                timestamps.append(t)
            sub = payload.get("type")
            if sub == "user_message":
                prompts += 1
            elif sub == "token_count":
                total = (payload.get("info") or {}).get("total_token_usage")
                if isinstance(total, dict):
                    usage = total  # cumulatif : la dernière valeur fait foi
    if not timestamps:
        return None
    timestamps.sort()
    active = sum(b - a for a, b in zip(timestamps, timestamps[1:]) if b - a <= ACTIVE_GAP_S)
    cached = int(usage.get("cached_input_tokens") or 0)
    return {
        "source": "codex",
        "id": session_id or path.stem,
        "project": os.path.basename(cwd.rstrip("/")) if cwd else "codex",
        "cwd": cwd,
        "title": None,
        "started_at": timestamps[0],
        "ended_at": timestamps[-1],
        "duration_s": round(timestamps[-1] - timestamps[0]),
        "active_s": round(active),
        "prompts": prompts,
        "assistant_messages": sum(models.values()),
        "models": dict(models),  # pour Codex : nombre de tours par modèle
        "tokens": {"input": max(0, int(usage.get("input_tokens") or 0) - cached),
                   "output": int(usage.get("output_tokens") or 0),
                   "cache_read": cached, "cache_creation": 0},
        "version": version,
        "entrypoint": "codex",
        "bad_lines": bad_lines,
    }


def _cache_path() -> Path:
    return awaytap_home() / "cache" / "history.json"


def load_sessions(root: Optional[Path] = None, use_cache: bool = True,
                  codex_root: Optional[Path] = None) -> List[dict]:
    """Sessions Claude Code + Codex. Avec `root` seul (tests), Codex n'est lu que si `codex_root` est donné.
    Sans argument : chaque compte connecté (accounts.py), chaque session porte `account`."""
    # (dossier, lecteur, compte) : un compte = un dossier de config Claude Code ou Codex.
    roots = []
    if root is None and codex_root is None and not (
            os.environ.get("AWAYTAP_CLAUDE_PROJECTS") or os.environ.get("AWAYTAP_CODEX_SESSIONS")):
        from . import accounts
        for a in accounts.connected():
            folder = Path(a["path"])
            if a["app"] == "claude":
                roots.append((folder / "projects", _session_files, parse_session, accounts.label(a)))
            else:
                roots.append((folder / "sessions", _codex_files, parse_codex_session, accounts.label(a)))
    else:
        if root is None:
            codex_root = codex_root or codex_sessions_dir()
        roots.append((root or claude_projects_dir(), _session_files, parse_session, None))
        if codex_root is not None:
            roots.append((codex_root, _codex_files, parse_codex_session, None))
    cache: Dict[str, dict] = {}
    cp = _cache_path()
    if use_cache and cp.exists():
        try:
            data = json.loads(cp.read_text())
            if data.get("version") == CACHE_VERSION:
                cache = data.get("files", {})
        except (OSError, ValueError):
            cache = {}

    sessions, new_cache = [], {}
    files = [(p, parser, account) for folder, lister, parser, account in roots for p in lister(folder)]
    for path, parser, account in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        key = str(path)
        sig = [stat.st_size, int(stat.st_mtime)]
        hit = cache.get(key)
        if hit and hit.get("sig") == sig:
            summary = hit.get("summary")
        else:
            summary = parser(path)
        new_cache[key] = {"sig": sig, "summary": summary}
        if summary:
            sessions.append(dict(summary, account=account) if account else summary)

    if use_cache:
        cp.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(cp.parent, 0o700)
        tmp = cp.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": CACHE_VERSION, "files": new_cache}))
        os.chmod(tmp, 0o600)
        os.replace(tmp, cp)
    return sorted(sessions, key=lambda s: s["started_at"], reverse=True)


def summarize(sessions: List[dict]) -> dict:
    """Vue d'ensemble : projets, modèles favoris, temps actif — la base du futur dashboard."""
    models: Counter = Counter()
    projects: Dict[str, dict] = {}
    tokens = Counter()
    for s in sessions:
        models.update(s["models"])
        tokens.update(s["tokens"])
        p = projects.setdefault(s["project"], {"project": s["project"], "sessions": 0, "active_s": 0,
                                              "prompts": 0, "last_at": 0})
        p["sessions"] += 1
        p["active_s"] += s["active_s"]
        p["prompts"] += s["prompts"]
        p["last_at"] = max(p["last_at"], s["ended_at"])
    return {
        "sessions": len(sessions),
        "active_s": sum(s["active_s"] for s in sessions),
        "prompts": sum(s["prompts"] for s in sessions),
        "favorite_models": [{"model": m, "messages": n} for m, n in models.most_common()],
        "projects": sorted(projects.values(), key=lambda p: p["last_at"], reverse=True),
        "tokens": dict(tokens),
        "current_project": max(projects.values(), key=lambda p: p["last_at"])["project"] if projects else None,
        "generated_at": time.time(),
    }
