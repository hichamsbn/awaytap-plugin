"""`awaytap uninstall` : retire tout ce que l'installeur et `awaytap watch` ont posé sur ce Mac.

Ce qui est retiré :
  - le pont Apple Watch (LaunchAgent com.awaytap.remote) ;
  - l'app de la barre de menus (~/Applications/Awaytap.app, ou /Applications/Awaytap.app
    si elle vient du DMG), après l'avoir quittée ;
  - le lien `awaytap` dans le PATH (seulement s'il pointe vers Awaytap) ;
  - la ligne PATH ajoutée par l'installeur dans ~/.zprofile ;
  - ~/.awaytap (logiciel, clés, réglages, modèle Whisper), sauf avec --keep-data.

Rien n'est envoyé au compte : les données déjà synchronisées se suppriment depuis le site.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from . import registry

WATCH_LABEL = "com.awaytap.remote"
PROFILE_MARK = "# Added by the Awaytap installer"
BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin")


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def plan(keep_data: bool = False) -> list[tuple[str, Path]]:
    """Ce qui serait retiré, sans rien toucher : [(description, chemin)]."""
    home = _home()
    data = registry.awaytap_home()
    items: list[tuple[str, Path]] = []
    plist = home / "Library" / "LaunchAgents" / f"{WATCH_LABEL}.plist"
    if plist.exists():
        items.append(("Apple Watch bridge (runs at login)", plist))
    sync = home / "Library" / "LaunchAgents" / "com.awaytap.sync.plist"
    if sync.exists():
        items.append(("Background sync (runs at login)", sync))
    app = home / "Applications" / "Awaytap.app"
    if app.exists():
        items.append(("Menu bar app", app))
    downloaded = Path(os.environ.get("AWAYTAP_APPLICATIONS", "/Applications")) / "Awaytap.app"
    if _is_ours(downloaded):
        items.append(("Menu bar app (downloaded)", downloaded))
    for d in BIN_DIRS:
        link = Path(os.path.expanduser(d)) / "awaytap"
        if link.is_symlink() and _points_into(link, data):
            items.append(("awaytap command", link))
    profile = home / ".zprofile"
    if profile.exists() and PROFILE_MARK in profile.read_text(errors="replace"):
        items.append(("PATH line added by the installer", profile))
    if not keep_data and data.exists():
        items.append(("Software, keys and settings", data))
    return items


def _is_ours(app: Path) -> bool:
    """True for an Awaytap.app (bundle id dev.awaytap.hub), never for another app of that name."""
    try:
        return "<string>dev.awaytap.hub</string>" in (app / "Contents" / "Info.plist").read_text(errors="replace")
    except OSError:
        return False


def _points_into(link: Path, root: Path) -> bool:
    try:
        target = Path(os.path.realpath(link))
        return str(target).startswith(str(Path(os.path.realpath(root))) + os.sep)
    except OSError:
        return False


def _strip_profile(profile: Path) -> None:
    """Retire le commentaire de l'installeur et la ligne `export PATH` qui le suit."""
    lines = profile.read_text(errors="replace").splitlines(keepends=True)
    out, skip_next = [], False
    for line in lines:
        if skip_next:
            skip_next = False
            if line.startswith("export PATH="):
                continue
        if line.rstrip("\n") == PROFILE_MARK:
            skip_next = True
            if out and out[-1].strip() == "":
                out.pop()  # la ligne vide que l'installeur avait ajoutée avant
            continue
        out.append(line)
    profile.write_text("".join(out))


def run(keep_data: bool = False) -> list[str]:
    """Retire tout ; renvoie les descriptions de ce qui a été fait."""
    done = []
    if not keep_data:
        # Avant d'effacer la clé locale : la révoquer sur le serveur (best effort, 5 s au plus),
        # pour qu'une copie de ce fichier ne puisse plus envoyer de données. Les sessions restent.
        from . import cloud
        if cloud.revoke_on_server():
            done.append("Server: this Mac's key revoked (its sessions stay on your account)")
    for label, path in plan(keep_data):
        if path.name.endswith(".plist"):
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(path)], capture_output=True)
            path.unlink(missing_ok=True)
        elif path.name == "Awaytap.app":
            subprocess.run(["osascript", "-e", 'quit app id "dev.awaytap.hub"'], capture_output=True, timeout=10)
            subprocess.run(["pkill", "-x", "Awaytap"], capture_output=True)
            shutil.rmtree(path, ignore_errors=True)
        elif path.name == ".zprofile":
            _strip_profile(path)
        elif path.is_symlink():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, ignore_errors=True)
        done.append(f"{label}: {path}")
    return done
