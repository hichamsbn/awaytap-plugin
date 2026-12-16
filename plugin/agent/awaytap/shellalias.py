"""`awaytap alias on`: typing `claude` (or `codex`) starts it through Awaytap.

Awaytap's best features (loops, Night shift, resume after a usage limit, dictation) need the
session to be started by `awaytap claude`. This makes that automatic: it adds a small block to
your shell startup file (~/.zshrc) with two functions, `claude` and `codex`, that run
`awaytap claude` / `awaytap codex` when Awaytap is installed and the plain tool otherwise.
`awaytap alias off` removes the block. Nothing else in the file is touched, and nothing is
written until you run the command yourself.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import List

BEGIN = "# >>> awaytap (awaytap alias off removes this block) >>>"
END = "# <<< awaytap <<<"
BLOCK = f"""{BEGIN}
claude() {{ if command -v awaytap >/dev/null 2>&1; then awaytap claude "$@"; else command claude "$@"; fi; }}
codex() {{ if command -v awaytap >/dev/null 2>&1; then awaytap codex "$@"; else command codex "$@"; fi; }}
{END}
"""
_PATTERN = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.S)


def rc_files() -> List[Path]:
    """The startup files to edit: ~/.zshrc (macOS default), plus ~/.bash_profile if it exists."""
    override = os.environ.get("AWAYTAP_SHELL_RC")
    if override:
        return [Path(override)]
    home = Path.home()
    files = [home / ".zshrc"]
    if (home / ".bash_profile").exists():
        files.append(home / ".bash_profile")
    return files


def is_on(path: Path) -> bool:
    try:
        return BEGIN in path.read_text()
    except OSError:
        return False


def turn_on(path: Path) -> bool:
    """True if the block was added (False: it was already there)."""
    try:
        text = path.read_text()
    except OSError:
        text = ""
    if BEGIN in text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not text or text.endswith("\n") else "\n"
    path.write_text(text + sep + ("\n" if text else "") + BLOCK)
    return True


def turn_off(path: Path) -> bool:
    try:
        text = path.read_text()
    except OSError:
        return False
    new = _PATTERN.sub("", text)
    if new == text:
        return False
    path.write_text(new.rstrip("\n") + "\n" if new.strip() else "")
    return True
