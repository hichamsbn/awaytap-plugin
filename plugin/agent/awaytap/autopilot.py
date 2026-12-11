"""Autopilot (Awaytap Pro): fewer interruptions, measured.

Every permission request an agent makes through Awaytap is logged on this Mac
(~/.awaytap/permissions.jsonl): when it came, what it was, how long the agent
waited, and how it was answered. From that log Awaytap:

- measures interruptions: how many, how long the agent sat waiting;
- suggests rules for the requests you always approve ("npm test", 14 times);
- applies the rules you accept: the request is approved at once, the agent
  never stops (Pro only, see plan.py).

Safety, applied when a rule is created AND every time it matches:
- a request that looks risky is never approved by a rule: deleting, pushing,
  rewriting history, sudo, network downloads, redirections, chained commands…
- Bash rules are an exact command or a safe prefix ("npm test", "pytest");
- file edits and reads can only be allowed per project, never everywhere.

Nothing here leaves the Mac: the log and the rules stay in ~/.awaytap.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .registry import awaytap_home

MAX_LOG_LINES = 20000
SUGGEST_MIN_APPROVALS = 3
DEFAULT_WAIT_S = 45.0  # used for "time saved" until there are enough measured waits

READ_ONLY_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead", "WebSearch", "TodoWrite"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
# Bash commands whose prefix may be allowed (arguments then vary freely).
SAFE_PREFIXES = (
    "npm test", "npm run test", "npm run lint", "npm run build", "npm run typecheck", "npm run check",
    "pnpm test", "pnpm lint", "pnpm build", "yarn test", "yarn lint", "yarn build", "bun test",
    "npx tsc", "npx eslint", "npx prettier --check", "npx vitest", "npx jest",
    "pytest", "python -m pytest", "python3 -m pytest", "python -m unittest", "python3 -m unittest",
    "ruff check", "mypy", "go test", "go vet", "go build", "cargo test", "cargo check", "cargo build",
    "cargo clippy", "swift build", "swift test", "make test", "make lint", "make check",
    "git status", "git diff", "git log", "git show", "git branch", "ls", "pwd", "cat", "head", "tail",
    "wc", "grep", "rg", "find", "tree", "which", "echo",
)
RISKY = [re.compile(p) for p in (
    r"\brm\b", r"\brmdir\b", r"\bsudo\b", r"\bsu\b", r"\bdd\b", r"\bmkfs", r"\bshred\b",
    r"\bchmod\b", r"\bchown\b", r"\bkill(all)?\b", r"\bpkill\b", r"\blaunchctl\b", r"\bdefaults\s+write\b",
    r"\bgit\s+(push|reset|clean|rebase|checkout\s+--|restore|stash\s+drop|branch\s+-D|tag\s+-d|filter-branch|commit\s+--amend)",
    r"--force\b", r"--hard\b", r"\bcurl\b", r"\bwget\b", r"\bssh\b", r"\bscp\b", r"\brsync\b", r"\bnc\b",
    r"\b(npm|pnpm|yarn)\s+publish\b", r"\bdeploy\b", r"\bvercel\b", r"\bterraform\s+(apply|destroy)",
    r"\bkubectl\s+(delete|apply)", r"\bdocker\s+(rm|rmi|system\s+prune)", r"\bdrop\s+(table|database)\b",
    r"\btruncate\b", r"\bmv\b", r"\beval\b", r"\bsource\b", r"\bexec\b", r"\bxargs\b",
    r"[;&|`<>]", r"\$\(", r"-delete\b", r"-exec\b", r"\binstall\b", r"\buninstall\b", r"\bsecret|\btoken|\bpassword|\.env\b|id_rsa|\.ssh/", r"\bsecurity\s",
)]


# --- Files --------------------------------------------------------------------

def _log_path() -> Path:
    return awaytap_home() / "permissions.jsonl"


def _rules_path() -> Path:
    return awaytap_home() / "rules.json"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# --- Requests -----------------------------------------------------------------

def normalize(detail: str) -> str:
    return " ".join(str(detail or "").split())[:500]


def is_risky(tool: str, detail: str) -> bool:
    """True if no rule may ever approve this request."""
    if tool in READ_ONLY_TOOLS:
        return bool(re.search(r"\.env\b|id_rsa|\.ssh/|\.aws/|keychain", detail or ""))
    if tool in EDIT_TOOLS:
        return bool(re.search(r"\.env\b|\.ssh/|\.aws/|\.git/|/etc/|~/Library|\.zshrc|\.bashrc", detail or ""))
    if tool == "Bash":
        cmd = normalize(detail).lower()
        return not cmd or any(p.search(cmd) for p in RISKY)
    return tool not in ("WebFetch",)  # other tools (MCP, unknown) are never automated


def safe_prefix(command: str) -> Optional[str]:
    cmd = normalize(command)
    for prefix in sorted(SAFE_PREFIXES, key=len, reverse=True):
        if cmd == prefix or cmd.startswith(prefix + " "):
            return prefix
    return None


def candidate(tool: str, detail: str, project: str) -> Optional[dict]:
    """The rule that would cover this request, or None if it may not be automated."""
    if is_risky(tool, detail):
        return None
    if tool == "Bash":
        prefix = safe_prefix(detail)
        if prefix:
            return {"tool": "Bash", "kind": "prefix", "value": prefix, "project": project or None}
        return {"tool": "Bash", "kind": "exact", "value": normalize(detail), "project": project or None}
    if tool in READ_ONLY_TOOLS or tool in EDIT_TOOLS:
        return {"tool": tool, "kind": "tool", "value": "", "project": project or None} if project else None
    if tool == "WebFetch":
        host = re.sub(r"^https?://", "", normalize(detail)).split("/")[0]
        return {"tool": "WebFetch", "kind": "host", "value": host, "project": None} if host else None
    return None


def rule_key(rule: dict) -> tuple:
    return (rule["tool"], rule["kind"], rule["value"], rule.get("project"))


def describe(rule: dict) -> str:
    where = f" in {rule['project']}" if rule.get("project") else " in every project"
    if rule["kind"] == "prefix":
        return f"Run `{rule['value']} …`{where}"
    if rule["kind"] == "exact":
        return f"Run `{rule['value']}`{where}"
    if rule["kind"] == "host":
        return f"Fetch pages from {rule['value']}"
    verb = "Edit files" if rule["tool"] in EDIT_TOOLS else f"Use {rule['tool']}"
    return f"{verb}{where}"


def matches(rule: dict, tool: str, detail: str, project: str) -> bool:
    if rule.get("paused") or rule["tool"] != tool:
        return False
    if rule.get("project") and rule["project"] != project:
        return False
    if is_risky(tool, detail):
        return False
    cmd = normalize(detail)
    kind = rule["kind"]
    if kind == "exact":
        return cmd == rule["value"]
    if kind == "prefix":
        return safe_prefix(cmd) == rule["value"]
    if kind == "host":
        return re.sub(r"^https?://", "", cmd).split("/")[0] == rule["value"]
    return kind == "tool"


# --- Rules --------------------------------------------------------------------

def load_rules() -> List[dict]:
    try:
        rules = json.loads(_rules_path().read_text()).get("rules", [])
        return [r for r in rules if isinstance(r, dict) and r.get("tool") and r.get("kind")]
    except (OSError, ValueError, AttributeError):
        return []


def save_rules(rules: List[dict]) -> None:
    _write_private(_rules_path(), json.dumps({"rules": rules}, ensure_ascii=False, indent=1))


def add_rule(tool: str, kind: str, value: str, project: Optional[str] = None) -> dict:
    rule = {"tool": str(tool), "kind": str(kind), "value": normalize(value), "project": project or None}
    if rule["kind"] not in ("exact", "prefix", "tool", "host"):
        raise ValueError("unknown rule kind")
    probe = rule["value"] if kind != "tool" else ""
    if kind == "prefix" and safe_prefix(rule["value"]) != rule["value"]:
        raise ValueError("this prefix is not on the safe list: allow the exact command instead")
    if kind == "tool" and not rule["project"]:
        raise ValueError("file reads and edits can only be allowed for one project")
    if kind != "tool" and is_risky(tool, probe):
        raise ValueError("this request looks risky: Awaytap never approves it automatically")
    rules = load_rules()
    for existing in rules:
        if rule_key(existing) == rule_key(rule):
            existing.pop("paused", None)
            save_rules(rules)
            return existing
    rule.update(id=uuid.uuid4().hex[:8], created_at=time.time(), hits=0, last_hit=None)
    rules.append(rule)
    save_rules(rules)
    return rule


def remove_rule(rule_id: str) -> bool:
    rules = load_rules()
    kept = [r for r in rules if r.get("id") != rule_id]
    if len(kept) == len(rules):
        return False
    save_rules(kept)
    return True


def set_paused(rule_id: str, paused: bool) -> Optional[dict]:
    rules = load_rules()
    for r in rules:
        if r.get("id") == rule_id:
            if paused:
                r["paused"] = True
            else:
                r.pop("paused", None)
            save_rules(rules)
            return r
    return None


def find_rule(tool: str, detail: str, project: str) -> Optional[dict]:
    """The first active rule that approves this request (and counts the hit)."""
    rules = load_rules()
    for r in rules:
        if matches(r, tool, detail, project):
            r["hits"] = int(r.get("hits") or 0) + 1
            r["last_hit"] = time.time()
            save_rules(rules)
            return r
    return None


# --- Log ----------------------------------------------------------------------

def record(entry: dict) -> None:
    """Appends one answered request to the log (outcome: auto, approve, deny, stop)."""
    line = json.dumps({k: entry.get(k) for k in ("ts", "project", "tool", "detail", "outcome", "via",
                                                  "wait_s", "rule", "agent")}, ensure_ascii=False)
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    if new:
        os.chmod(path, 0o600)
    try:
        if path.stat().st_size > MAX_LOG_LINES * 400:
            lines = path.read_text(encoding="utf-8").splitlines()[-MAX_LOG_LINES:]
            _write_private(path, "\n".join(lines) + "\n")
    except OSError:
        pass


def load_log(since: float = 0.0) -> List[dict]:
    out = []
    try:
        with open(_log_path(), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and (e.get("ts") or 0) >= since:
                    out.append(e)
    except OSError:
        pass
    return out


# --- Insights -----------------------------------------------------------------

def _hour_of(ts: float) -> int:
    return time.localtime(ts).tm_hour


def stats(entries: Iterable[dict]) -> dict:
    entries = list(entries)
    manual = [e for e in entries if e.get("outcome") != "auto"]
    auto = [e for e in entries if e.get("outcome") == "auto"]
    waits = [float(e.get("wait_s") or 0) for e in manual if e.get("wait_s") is not None]
    median = statistics.median(waits) if len(waits) >= 3 else DEFAULT_WAIT_S
    by_project: Dict[str, dict] = defaultdict(lambda: {"interruptions": 0, "wait_s": 0.0, "auto": 0})
    by_hour = [0] * 24
    for e in entries:
        p = by_project[e.get("project") or "—"]
        if e.get("outcome") == "auto":
            p["auto"] += 1
        else:
            p["interruptions"] += 1
            p["wait_s"] += float(e.get("wait_s") or 0)
            by_hour[_hour_of(e.get("ts") or 0)] += 1
    via = defaultdict(int)
    for e in manual:
        via[e.get("via") or "terminal"] += 1
    projects = sorted(({"project": k, **v} for k, v in by_project.items()),
                      key=lambda p: p["wait_s"], reverse=True)
    return {
        "requests": len(entries),
        "interruptions": len(manual),
        "auto_approved": len(auto),
        "wait_s": round(sum(waits), 1),
        "median_wait_s": round(median, 1),
        "saved_s": round(len(auto) * median, 1),
        "denied": sum(1 for e in manual if e.get("outcome") in ("deny", "stop")),
        "answered_away": sum(n for k, n in via.items() if k != "terminal"),
        "autopilot_rate": round(100 * len(auto) / len(entries)) if entries else 0,
        "by_project": projects[:8],
        "by_hour": by_hour,
    }


def suggestions(entries: Iterable[dict], rules: Optional[List[dict]] = None, limit: int = 8) -> List[dict]:
    """Rules worth creating: requests approved at least 3 times and never refused."""
    existing = {rule_key(r) for r in (rules if rules is not None else load_rules())}
    groups: Dict[tuple, dict] = {}
    refused = set()
    for e in entries:
        if e.get("outcome") == "auto":
            continue
        cand = candidate(e.get("tool") or "", e.get("detail") or "", e.get("project") or "")
        if not cand:
            continue
        key = rule_key(cand)
        if e.get("outcome") in ("deny", "stop"):
            refused.add(key)
            continue
        g = groups.setdefault(key, {**cand, "approvals": 0, "wait_s": 0.0, "last": 0, "examples": []})
        g["approvals"] += 1
        g["wait_s"] += float(e.get("wait_s") or 0)
        g["last"] = max(g["last"], e.get("ts") or 0)
        ex = normalize(e.get("detail") or "")
        if ex and ex not in g["examples"] and len(g["examples"]) < 3:
            g["examples"].append(ex)
    out = []
    for key, g in groups.items():
        if key in existing or key in refused or g["approvals"] < SUGGEST_MIN_APPROVALS:
            continue
        g["wait_s"] = round(g["wait_s"], 1)
        g["label"] = describe(g)
        out.append(g)
    out.sort(key=lambda g: (g["wait_s"], g["approvals"]), reverse=True)
    return out[:limit]


def report(days: int = 7) -> dict:
    """Everything the app and `awaytap rules` show."""
    since = time.time() - days * 86400
    entries = load_log(since)
    all_entries = load_log(time.time() - 60 * 86400)
    rules = load_rules()
    return {
        "days": days,
        "stats": stats(entries),
        "suggestions": suggestions(all_entries, rules),
        "rules": [dict(r, label=describe(r)) for r in rules],
        "recent": [{k: e.get(k) for k in ("ts", "project", "tool", "detail", "outcome", "via", "wait_s")}
                   for e in entries[-30:]][::-1],
    }
