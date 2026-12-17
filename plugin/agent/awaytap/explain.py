"""« Explique avant d'approuver » : une ligne sur le poignet qui dit ce que fait la demande, et son risque.

Tout est calculé sur le Mac, par des règles : aucun modèle, aucun appel réseau. La ligne ne contient
jamais la commande elle-même ni un chemin (elle passe aussi par des canaux en clair : le pont
même Wi-Fi, le raccourci Status, le SMS) : seulement une catégorie, le nom du programme et, pour
un fichier, son extension.

    explain("Bash", "npm test")            -> {"text": "Runs the tests (npm)", "risk": "low"}
    explain("Bash", "rm -rf build && ls")  -> {"text": "Deletes files recursively (rm)", "risk": "high"}
"""
from __future__ import annotations

import os
import re
import shlex
from typing import Dict, List, Tuple

LOW, MEDIUM, HIGH = "low", "medium", "high"
_ORDER = {LOW: 0, MEDIUM: 1, HIGH: 2}
LABELS = {LOW: "low risk", MEDIUM: "check it", HIGH: "risky"}

# Fichiers qu'on ne modifie jamais à la légère : secrets, clés, config du shell.
_SENSITIVE = re.compile(r"(^|/)(\.env[^/]*|\.ssh/|id_rsa|id_ed25519|\.npmrc|\.pypirc|\.netrc|credentials|"
                        r"\.aws/|\.zshrc|\.bashrc|\.bash_profile|\.profile|\.gitconfig|\.git/)", re.I)

_TEST = re.compile(r"^(npm|pnpm|yarn|bun) (run )?test\b|^(pytest|jest|vitest|mocha|rspec|phpunit|tox)\b|"
                   r"^(go|cargo|swift|dotnet|mix|deno) test\b|^python3? -m (pytest|unittest)\b|^make (test|check)\b|"
                   r"^bundle exec (rspec|rake test)\b|^(npx|bunx) (jest|vitest|playwright test)\b")
_BUILD = re.compile(r"^(npm|pnpm|yarn|bun) (run )?(build|lint|typecheck|check|format|fmt)\b|^(tsc|eslint|prettier|ruff|black|"
                    r"mypy|flake8|rubocop|swiftlint|clippy)\b|^(cargo|go|swift) (build|check|vet|fmt|clippy)\b|"
                    r"^make( |$)|^xcodebuild\b|^gradle(w)? |^\./gradlew |^mvn ")
_DEV = re.compile(r"^(npm|pnpm|yarn|bun) (run )?(dev|start|serve|preview)\b|^(vite|next dev|python3? -m http.server)")
_READ = {"ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "fd", "pwd", "echo", "printf", "which", "whoami",
         "date", "tree", "stat", "file", "du", "df", "less", "more", "sort", "uniq", "diff", "jq", "env", "type",
         "basename", "dirname", "realpath", "sed -n", "awk", "cut", "tr", "true", "test", "["}
_GIT_READ = {"status", "diff", "log", "show", "branch", "remote", "rev-parse", "blame", "ls-files", "describe", "tag"}
_INSTALL = re.compile(r"^(npm|pnpm|yarn|bun) (install|i|add|ci|remove|uninstall|rm|update|upgrade)\b|"
                      r"^(pip3?|uv pip|poetry|gem|cargo|go|brew|apt(-get)?|composer|bundle) (install|add|get|uninstall|remove|update|upgrade)\b|"
                      r"^(npx|bunx|pipx|uvx) ")
_DEPLOY = re.compile(r"^(vercel|netlify|fly|flyctl|heroku|firebase|wrangler|railway|gcloud|aws|az|kubectl|helm|terraform|pulumi|"
                     r"supabase|eas|fastlane)\b|^(npm|pnpm|yarn) publish\b|^docker (push|login)\b|^gh (release|pr merge)\b")


def _worst(a: str, b: str) -> str:
    return a if _ORDER[a] >= _ORDER[b] else b


def _program(words: List[str]) -> str:
    for w in words:
        if "=" in w and not w.startswith(("-", "/", ".")):
            continue  # FOO=bar cmd
        return os.path.basename(w)[:24]
    return "a command"


def _segment(seg: str) -> Tuple[str, str]:
    """(texte, risque) pour une commande simple, sans && ni |."""
    try:
        words = shlex.split(seg, posix=True)
    except ValueError:
        words = seg.split()
    words = [w for w in words if w]
    if not words:
        return "", LOW
    if words[0] in ("sudo", "doas"):
        return f"Runs {_program(words[1:])} as administrator (sudo)", HIGH
    while words and words[0] in ("env", "time", "nohup", "command", "exec") and len(words) > 1:
        words = words[1:]
    prog = _program(words)
    line = " ".join([prog] + words[1:])
    args = words[1:]
    flags = "".join(a.lstrip("-") for a in args if a.startswith("-") and not a.startswith("--"))
    long = {a for a in args if a.startswith("--")}

    if prog == "rm":
        if "r" in flags or "R" in flags or "--recursive" in long:
            return "Deletes files recursively (rm)", HIGH
        return "Deletes files (rm)", MEDIUM
    if prog in ("dd", "mkfs", "diskutil", "shutdown", "reboot", "halt", "launchctl", "csrutil", "security", "crontab"):
        return f"Changes the system ({prog})", HIGH
    if prog == "defaults" and args[:1] == ["write"]:
        return "Changes a macOS setting (defaults)", HIGH
    if prog in ("chmod", "chown"):
        return (f"Changes permissions recursively ({prog})", HIGH) if "R" in flags else (f"Changes permissions ({prog})", MEDIUM)
    if prog in ("kill", "killall", "pkill"):
        return f"Stops a running program ({prog})", MEDIUM
    if prog == "git":
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub == "push":
            if long & {"--force", "--force-with-lease", "--mirror", "--delete"} or "f" in flags:
                return "Force-pushes to the remote (git)", HIGH
            return "Pushes commits to the remote (git)", MEDIUM
        if sub == "reset" and "--hard" in long:
            return "Discards local changes (git reset --hard)", HIGH
        if sub == "clean":
            return "Deletes untracked files (git clean)", HIGH
        if sub in ("checkout", "restore") and "." in args:
            return "Discards local changes (git)", HIGH
        if sub == "branch" and ("D" in flags or "d" in flags):
            return "Deletes a branch (git)", MEDIUM
        if sub in _GIT_READ:
            return "Reads the git history (git)", LOW
        if sub in ("add", "commit", "stash", "switch", "checkout", "merge", "rebase", "pull", "fetch", "cherry-pick", "revert", "worktree"):
            return f"Changes the repository (git {sub})", MEDIUM
        return f"Runs git {sub}".strip(), MEDIUM
    if _TEST.search(line):
        return f"Runs the tests ({prog})", LOW
    if _BUILD.search(line):
        return f"Builds or checks the code ({prog})", LOW
    if _DEV.search(line):
        return f"Starts a dev server ({prog})", LOW
    if _INSTALL.search(line):
        return f"Installs or removes packages ({prog})", MEDIUM
    if _DEPLOY.search(line):
        return f"Deploys or publishes ({prog})", HIGH
    if prog in ("curl", "wget"):
        if any(a in ("-o", "-O", "--output") for a in args) or prog == "wget":
            return f"Downloads a file ({prog})", MEDIUM
        if any(a in ("-X", "--request", "-d", "--data", "-F", "--form", "--data-raw") for a in args):
            return f"Sends a request to a server ({prog})", MEDIUM
        return f"Reads from the internet ({prog})", LOW
    if prog in ("ssh", "scp", "rsync", "sftp"):
        return f"Connects to another machine ({prog})", MEDIUM
    if prog in ("mv", "cp", "mkdir", "touch", "ln", "tee"):
        return {"mv": "Moves files (mv)", "cp": "Copies files (cp)", "mkdir": "Creates a folder (mkdir)",
                "touch": "Creates a file (touch)", "ln": "Creates a link (ln)", "tee": "Writes a file (tee)"}[prog], LOW if prog in ("mkdir", "touch") else MEDIUM
    if prog in ("docker", "podman"):
        if args[:2] in (["system", "prune"],) or args[:1] in (["rm"], ["rmi"]):
            return f"Deletes containers or images ({prog})", HIGH
        return f"Runs containers ({prog})", MEDIUM
    if prog in ("psql", "mysql", "sqlite3", "mongosh", "redis-cli"):
        return f"Talks to a database ({prog})", HIGH if re.search(r"\b(drop|delete|truncate|update)\b", line, re.I) else MEDIUM
    if prog in ("python", "python3", "node", "ruby", "perl", "bun", "deno", "php", "bash", "sh", "zsh"):
        if len(args) >= 1 and args[0] in ("-c", "-e"):
            return f"Runs inline code ({prog})", MEDIUM
        return f"Runs a script ({prog})", MEDIUM
    if prog in _READ or f"{prog} {args[0] if args else ''}".strip() in _READ:
        return f"Reads files ({prog})", LOW
    if prog in ("cd", "export", "source", "."):
        return "", LOW
    return f"Runs {prog}", MEDIUM


def explain_command(command: str) -> Dict[str, str]:
    cmd = " ".join(str(command or "").split())
    if not cmd:
        return {"text": "Runs a command", "risk": MEDIUM}
    parts: List[Tuple[str, str]] = []
    # Télécharger puis exécuter : le cas le plus dangereux, à repérer avant de découper.
    if re.search(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z)?sh\b", cmd):
        return {"text": "Downloads a script and runs it (curl | sh)", "risk": HIGH}
    if re.search(r">\s*/(etc|usr|System|Library|dev/disk)", cmd):
        parts.append(("Writes into system folders", HIGH))
    for seg in re.split(r"\s*(?:&&|\|\||;|\|)\s*", cmd):
        text, r = _segment(seg)
        if text and text not in [p[0] for p in parts]:
            parts.append((text, r))
    if not parts:
        return {"text": "Runs a command", "risk": MEDIUM}
    # La partie la plus risquée d'abord : c'est elle qu'on doit lire sur le poignet.
    parts.sort(key=lambda p: -_ORDER[p[1]])
    more = len(parts) - 1
    text = parts[0][0] + (f", then {more} more step{'s' if more > 1 else ''}" if more else "")
    return {"text": text, "risk": parts[0][1]}


def _file_text(verb: str, path: str) -> Dict[str, str]:
    path = str(path or "")
    if _SENSITIVE.search(path):
        name = os.path.basename(path.rstrip("/")) or "a file"
        safe = name if name.startswith(".") and len(name) <= 16 else "a sensitive file"
        return {"text": f"{verb} {safe}", "risk": HIGH}
    ext = os.path.splitext(path)[1].lower()[:8]
    outside = path.startswith(("/etc", "/usr", "/System", "/Library", "/private", "/bin", "/sbin"))
    if outside:
        return {"text": f"{verb} a file outside the project", "risk": HIGH}
    return {"text": f"{verb} a {ext} file" if ext else f"{verb} a file", "risk": LOW if verb == "Edits" else MEDIUM if verb == "Deletes" else LOW}


def explain(tool: str, detail: str = "") -> Dict[str, str]:
    """{"text", "risk"} pour une demande de permission (nom de l'outil + sa cible, voir hook.to_event)."""
    t = str(tool or "").strip()
    low = t.lower()
    if low in ("bash", "shell", "run_shell_command", "exec", "local_shell", "terminal", "command"):
        return explain_command(detail)
    if low in ("edit", "multiedit", "notebookedit", "replace", "apply_patch", "patch", "str_replace_editor"):
        return _file_text("Edits", detail)
    if low in ("write", "write_file", "create"):
        return _file_text("Writes", detail)
    if low in ("read", "read_file", "glob", "grep", "ls", "list_directory", "search_file_content", "notebookread"):
        return {"text": "Reads files", "risk": LOW}
    if low in ("webfetch", "web_fetch", "fetch"):
        return {"text": "Reads a web page", "risk": LOW}
    if low in ("websearch", "web_search", "google_web_search"):
        return {"text": "Searches the web", "risk": LOW}
    if low in ("task", "agent"):
        return {"text": "Starts a sub-agent", "risk": LOW}
    if low.startswith("mcp__"):
        parts = t.split("__")
        server = parts[1][:24] if len(parts) > 1 else "an MCP server"
        return {"text": f"Uses a tool from {server} (MCP)", "risk": MEDIUM}
    if detail and re.match(r"^[\w./-]+(\s|$)", detail) and low in ("", "?"):
        return explain_command(detail)
    return {"text": f"Uses {t[:24] or 'a tool'}", "risk": MEDIUM}


def wrist_line(info: Dict[str, str]) -> str:
    """« Runs the tests (npm) · low risk » : ce que lit le poignet."""
    if not info or not info.get("text"):
        return ""
    return f"{info['text']} · {LABELS.get(info.get('risk', ''), 'check it')}"
