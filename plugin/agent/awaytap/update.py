"""`awaytap update`: install the latest release over this one, keeping the previous one for rollback.

Same source and same checks as the one-line installer:
- reads VERSION and SHA256 from <site>/install.sh;
- downloads <site>/download/awaytap-<version>.tar.gz;
- refuses to install anything whose SHA-256 differs;
- extracts into ~/.awaytap/app.new, refusing absolute paths, "..", links and devices;
- swaps it in with two renames (~/.awaytap/app → app.prev, app.new → app);
- rebuilds the menu bar app if it is installed, and restarts the background services.

Nothing runs with sudo, nothing is written outside ~/.awaytap and ~/Applications/Awaytap.app,
(setup_from_app, for the downloaded app, also links the awaytap command like the installer),
and nothing updates by itself: the weekly check (check_weekly) only records that a release exists.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import registry

DEFAULT_SITE = "https://awaytap.com"
MAX_MANIFEST = 256 * 1024
MAX_ARCHIVE = 20 * 1024 * 1024
CHECK_EVERY_S = 7 * 24 * 3600
LABELS = ("com.awaytap.sync", "com.awaytap.remote")


class UpdateError(Exception):
    pass


def site() -> str:
    return (os.environ.get("AWAYTAP_URL") or os.environ.get("AWAYTAP_SITE_URL") or DEFAULT_SITE).rstrip("/")


def app_dir() -> Path:
    return registry.awaytap_home() / "app"


def _state_path() -> Path:
    return registry.awaytap_home() / "update.json"


def parse_version(v: str) -> tuple:
    parts = re.findall(r"\d+", v or "")
    if not parts:
        raise UpdateError(f"not a version: {v!r}")
    return tuple(int(p) for p in parts[:4])


def installed_version() -> Optional[str]:
    try:
        return (app_dir() / "VERSION").read_text().strip() or None
    except OSError:
        return None


def _get(url: str, limit: int, timeout: float = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "awaytap-update"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise UpdateError("the download was blocked by the site's bot protection (HTTP 403). "
                              "Wait a minute and run `awaytap update` again.") from e
        raise UpdateError(f"download failed (HTTP {e.code}): {url}") from e
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError(f"can't reach {site()}: check your connection ({e})") from e
    if len(data) > limit:
        raise UpdateError(f"unexpectedly large download, refused: {url}")
    return data


def latest() -> dict:
    """{"version", "sha256", "url"} of the release the installer currently serves."""
    text = _get(f"{site()}/install.sh", MAX_MANIFEST).decode("utf-8", "replace")
    v = re.search(r'^VERSION="([0-9][0-9A-Za-z.\-]*)"$', text, re.M)
    s = re.search(r'^SHA256="([0-9a-f]{64})"$', text, re.M)
    if not v or not s:
        raise UpdateError("the installer at the site doesn't name a version and checksum")
    return {"version": v.group(1), "sha256": s.group(1),
            "url": f"{site()}/download/awaytap-{v.group(1)}.tar.gz"}


def _record(**fields) -> None:
    try:
        path = _state_path()
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            state = {}
        state.update(fields)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, path)
    except OSError:
        pass


def check() -> dict:
    """{"current", "latest", "available"}; records the result for the weekly notice."""
    current = installed_version()
    info = latest()
    available = bool(current) and parse_version(info["version"]) > parse_version(current)
    _record(checked_at=time.time(), current=current, latest=info["version"], available=available)
    return {"current": current, "latest": info["version"], "available": available}


def check_weekly(now: Optional[float] = None) -> Optional[dict]:
    """At most one check every 7 days (background loop). Never raises, never installs."""
    now = time.time() if now is None else now
    try:
        state = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        state = {}
    if now - float(state.get("checked_at") or 0) < CHECK_EVERY_S:
        return None
    try:
        return check()
    except (UpdateError, ValueError):
        _record(checked_at=now)  # offline or site down: try again next week, not every minute
        return None


def notice() -> Optional[str]:
    """One line for the CLI when the last check found a newer release, else None."""
    try:
        state = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return None
    current = installed_version()
    if not state.get("latest") or not current:
        return None
    try:
        if parse_version(state["latest"]) > parse_version(current):
            return f"Awaytap {state['latest']} is available (you have {current}): run `awaytap update`."
    except UpdateError:
        return None
    return None


def _safe_extract(archive: Path, dest: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            name = m.name
            parts = Path(name).parts
            if name.startswith("/") or ".." in parts:
                raise UpdateError(f"unsafe path in the archive, refused: {name}")
            if not (m.isfile() or m.isdir()):
                raise UpdateError(f"unexpected entry in the archive, refused: {name}")
        for m in members:
            target = dest / m.name
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(m)
            if src is None:
                raise UpdateError(f"unreadable entry in the archive: {m.name}")
            with src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)


def _run(cmd: list, timeout: float = 120) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _restart(app: Path, run: Callable[[list], bool]) -> list:
    """Rebuild the menu bar app if it's installed, then restart the background services."""
    notes = []
    installed = Path(os.environ.get("HOME") or Path.home()) / "Applications" / "Awaytap.app"
    if installed.exists() and shutil.which("swiftc"):
        if run([str(app / "bin" / "build-mac-app")]) and (app / "build" / "Awaytap.app").exists():
            running = run(["pgrep", "-x", "Awaytap"])
            if running:
                run(["osascript", "-e", 'quit app id "dev.awaytap.hub"'])
            shutil.rmtree(installed, ignore_errors=True)
            shutil.copytree(app / "build" / "Awaytap.app", installed, symlinks=True)
            notes.append("menu bar app rebuilt")
            if running:
                run(["open", str(installed)])
        else:
            notes.append("menu bar app not rebuilt (the awaytap command is updated)")
    uid = os.getuid()
    agents = Path(os.environ.get("HOME") or Path.home()) / "Library" / "LaunchAgents"
    for label in LABELS:
        try:
            ours = str(app / "bin" / "awaytap") in (agents / f"{label}.plist").read_text()
        except OSError:
            ours = False
        if not ours:
            continue  # pas installé, ou lance une autre copie d'Awaytap : on n'y touche pas
        if run(["launchctl", "print", f"gui/{uid}/{label}"]):
            run(["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"])
            notes.append(f"{label} restarted")
    return notes


def apply(info: Optional[dict] = None, run: Callable[[list], bool] = _run, force: bool = False) -> dict:
    """Install the latest release. Returns {"from", "to", "notes"}; raises UpdateError, changing nothing."""
    app = app_dir()
    current = installed_version()
    if current is None:
        raise UpdateError("`awaytap update` works on installs made with the one-line installer "
                          "(~/.awaytap/app). For a copy of the source, use git pull.")
    info = info or latest()
    if not force and parse_version(info["version"]) <= parse_version(current):
        _record(checked_at=time.time(), current=current, latest=info["version"], available=False)
        return {"from": current, "to": current, "notes": ["already up to date"]}

    home = registry.awaytap_home()
    work = home / "update.tmp"
    new, prev = home / "app.new", home / "app.prev"
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(new, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        data = _get(info["url"], MAX_ARCHIVE, timeout=120)
        got = hashlib.sha256(data).hexdigest()
        if got != info["sha256"]:
            raise UpdateError("the download doesn't match the expected checksum. Nothing was changed.")
        archive = work / "awaytap.tar.gz"
        archive.write_bytes(data)
        new.mkdir()
        _safe_extract(archive, new)
        if (new / "VERSION").read_text().strip() != info["version"]:
            raise UpdateError("the archive's version doesn't match the installer. Nothing was changed.")
        if not (new / "bin" / "awaytap").exists() or not (new / "agent" / "awaytap" / "__main__.py").exists():
            raise UpdateError("the archive is incomplete. Nothing was changed.")
    except Exception:
        shutil.rmtree(new, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return _swap_in(new, current, info["version"], run)


def _swap_in(new: Path, current: str, version: str, run: Callable[[list], bool]) -> dict:
    """app.new becomes app, the old app is kept as app.prev; then restart what runs it."""
    home = registry.awaytap_home()
    app, prev = home / "app", home / "app.prev"
    shutil.rmtree(prev, ignore_errors=True)
    os.rename(app, prev)
    try:
        os.rename(new, app)
    except OSError:
        os.rename(prev, app)  # put the old one back: never leave no install at all
        raise
    _record(checked_at=time.time(), current=version, latest=version, available=False,
            updated_at=time.time(), previous=current)
    return {"from": current, "to": version, "notes": _restart(app, run)}


PLUGIN_PARTS = ("VERSION", "agent", "bin")


def plugin_version(src: Path) -> Optional[str]:
    try:
        return (Path(src) / "VERSION").read_text().strip() or None
    except OSError:
        return None


def needs_install_from(src: Path) -> bool:
    """True when the copy at `src` (the Claude Code plugin) is newer than ~/.awaytap/app."""
    current, theirs = installed_version(), plugin_version(src)
    if not current or not theirs:
        return False
    try:
        return parse_version(theirs) > parse_version(current)
    except UpdateError:
        return False


def install_from(src: Path, run: Callable[[list], bool] = _run, force: bool = False) -> dict:
    """Install the copy of Awaytap carried by the Claude Code plugin at `src` (no download).

    Claude Code keeps the plugin up to date; this brings ~/.awaytap/app (what the background
    services and the menu bar app run) to the same version. Raises UpdateError, changing nothing.
    """
    src = Path(src)
    current = installed_version()
    if current is None:
        raise UpdateError("Awaytap isn't installed on this Mac yet (~/.awaytap/app): "
                          "run the installer first, `curl -fsSL https://awaytap.com/install.sh | sh`.")
    version = plugin_version(src)
    if not version:
        raise UpdateError(f"no Awaytap copy at {src}.")
    if not force and parse_version(version) <= parse_version(current):
        return {"from": current, "to": current, "notes": ["already up to date"]}
    new = _copy_parts(src)
    return _swap_in(new, current, version, run)


def _copy_parts(src: Path) -> Path:
    """Copy VERSION, agent/ and bin/ from `src` into ~/.awaytap/app.new and check the result."""
    home = registry.awaytap_home()
    new = home / "app.new"
    shutil.rmtree(new, ignore_errors=True)
    try:
        new.mkdir(parents=True)
        for part in PLUGIN_PARTS:
            p = src / part
            if p.is_dir():
                shutil.copytree(p, new / part, symlinks=False,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "build"))
            else:
                shutil.copy2(p, new / part)
        if not (new / "bin" / "awaytap").exists() or not (new / "agent" / "awaytap" / "__main__.py").exists():
            raise UpdateError("the copy is incomplete. Nothing was changed.")
        os.chmod(new / "bin" / "awaytap", 0o755)
    except Exception as e:
        shutil.rmtree(new, ignore_errors=True)
        if isinstance(e, UpdateError):
            raise
        raise UpdateError(f"couldn't copy the files ({e}). Nothing was changed.")
    return new


# Where the installer links the awaytap command, in this order (same rules as install.sh).
BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
PROFILE_MARK = "# Added by the Awaytap installer"


def link_command(target: Path) -> dict:
    """Link the awaytap command into the first writable bin folder, as install.sh does.

    /opt/homebrew/bin and /usr/local/bin are on the PATH of a normal Terminal; ~/.local/bin is
    added to ~/.zprofile. Returns {"link": path, "profile": True when ~/.zprofile was changed}.
    """
    home = Path(os.environ.get("HOME") or Path.home())
    chosen = os.environ.get("AWAYTAP_BIN_DIR", "")
    if not chosen:
        chosen = next((d for d in BIN_DIRS if os.path.isdir(d) and os.access(d, os.W_OK)), "")
    on_path = bool(chosen) and chosen in BIN_DIRS
    bin_dir = Path(chosen) if chosen else home / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "awaytap"
    if link.is_symlink() or not link.exists():
        link.unlink(missing_ok=True)
        link.symlink_to(target)
    changed = False
    if not on_path and not os.environ.get("AWAYTAP_BIN_DIR"):
        profile = home / ".zprofile"
        line = f'export PATH="{bin_dir}:$PATH"'
        text = profile.read_text(errors="replace") if profile.exists() else ""
        if line not in text:
            with profile.open("a") as f:
                f.write(f"\n{PROFILE_MARK}\n{line}\n")
            changed = True
    return {"link": str(link), "profile": changed}


def setup_from_app(src: Path, run: Callable[[list], bool] = _run) -> dict:
    """First launch of the downloaded Awaytap.app: install the copy it carries, link the command.

    `src` is Awaytap.app/Contents/Resources/awaytap (VERSION, agent/, bin/). A Mac without
    ~/.awaytap/app gets it; an older install is updated (previous one kept for --rollback);
    a newer or equal one is left alone. Returns {"from", "to", "notes", "fresh", "link", "profile"}.
    """
    src = Path(src)
    version = plugin_version(src)
    if not version:
        raise UpdateError(f"no Awaytap copy at {src}.")
    current = installed_version()
    if current is None:
        new = _copy_parts(src)
        app = app_dir()
        shutil.rmtree(app, ignore_errors=True)
        os.rename(new, app)
        _record(checked_at=time.time(), current=version, latest=version, available=False,
                updated_at=time.time())
        result = {"from": None, "to": version, "notes": [], "fresh": True}
    else:
        result = install_from(src, run)
        result["fresh"] = False
    result.update(link_command(app_dir() / "bin" / "awaytap"))
    return result


def install_from_background(src: Path) -> bool:
    """For the plugin's SessionStart hook: returns at once; installs in a detached process.

    Prints nothing (a SessionStart hook's output goes into Claude's context). Returns True when an
    install was started.
    """
    if not needs_install_from(src):
        return False
    home = registry.awaytap_home()
    try:
        log = open(home / "update.log", "ab")
    except OSError:
        return False
    with log:
        subprocess.Popen([sys.executable, "-m", "awaytap", "update", "--from", str(src)],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True,
                         env=dict(os.environ, PYTHONPATH=str(Path(src) / "agent")))
    return True


def install_from_locked(src: Path, run: Callable[[list], bool] = _run) -> Optional[dict]:
    """install_from, unless another install is already running (two sessions starting at once)."""
    import fcntl
    home = registry.awaytap_home()
    with open(home / "update.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        return install_from(src, run)


def rollback(run: Callable[[list], bool] = _run) -> dict:
    """Swap back to the version kept by the last update."""
    home = registry.awaytap_home()
    app, prev, tmp = home / "app", home / "app.prev", home / "app.swap"
    if not (prev / "VERSION").exists():
        raise UpdateError("no previous version to go back to.")
    current, older = installed_version(), (prev / "VERSION").read_text().strip()
    shutil.rmtree(tmp, ignore_errors=True)
    os.rename(app, tmp)
    os.rename(prev, app)
    os.rename(tmp, prev)
    _record(current=older, rolled_back_at=time.time())
    return {"from": current, "to": older, "notes": _restart(app, run)}
