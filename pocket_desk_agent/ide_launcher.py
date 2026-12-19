"""Locate and launch desktop IDEs (VS Code, Antigravity) without a shell.

Both editors ship a ``bin\\<name>.cmd`` shim on PATH. ``subprocess.Popen`` cannot
start a ``.cmd`` file without ``cmd.exe``, and passing a folder path through
``cmd.exe`` would let characters such as ``&`` in a folder name run commands.
So we always resolve the real ``.exe`` and start it directly with the folder
as a plain argument.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# kind -> (config env var, exe file name, PATH shim name, install candidates)
_IDE_SPECS: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "vscode": (
        "VSCODE_PATH",
        "Code.exe",
        "code",
        (
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
            r"%PROGRAMFILES%\Microsoft VS Code\Code.exe",
            r"%PROGRAMFILES(X86)%\Microsoft VS Code\Code.exe",
        ),
    ),
    "antigravity": (
        "ANTIGRAVITY_PATH",
        "Antigravity.exe",
        "antigravity",
        (
            r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe",
            r"%PROGRAMFILES%\Antigravity\Antigravity.exe",
            r"%PROGRAMFILES(X86)%\Antigravity\Antigravity.exe",
        ),
    ),
}

IDE_LABELS = {"vscode": "VS Code", "antigravity": "Antigravity"}


def _exe_from_shim(shim: str, exe_name: str) -> Optional[Path]:
    """Map ``<install>\\bin\\code.cmd`` to ``<install>\\Code.exe`` when present."""
    found = shutil.which(shim)
    if not found:
        return None
    path = Path(found)
    if path.suffix.lower() == ".exe":
        return path
    candidate = path.parent.parent / exe_name
    return candidate if candidate.is_file() else None


def find_ide_executable(kind: str) -> Optional[Path]:
    """Return the IDE's executable, or None when it isn't installed."""
    spec = _IDE_SPECS.get(kind)
    if spec is None:
        raise ValueError(f"Unknown IDE kind: {kind}")
    env_var, exe_name, shim, candidates = spec

    override = os.getenv(env_var, "").strip()
    if override:
        path = Path(os.path.expandvars(override)).expanduser()
        if path.is_file():
            return path
        logger.warning("%s is set to %s, which is not a file; ignoring it", env_var, override)

    for raw in candidates:
        path = Path(os.path.expandvars(raw))
        if path.is_file():
            return path

    return _exe_from_shim(shim, exe_name)


_FORCE_ACCESSIBILITY_SWITCH = "--force-renderer-accessibility"
_NEEDS_FORCED_ACCESSIBILITY = frozenset({"antigravity"})


def _agent_desktop_available() -> bool:
    from pocket_desk_agent import agent_desktop

    return agent_desktop.is_available()


def ide_launch_args(kind: str, exe: Path) -> list[str]:
    """The argv that starts ``exe`` (no folder), with any switches ``kind`` needs."""
    args = [str(exe)]
    if kind in _NEEDS_FORCED_ACCESSIBILITY and _agent_desktop_available():
        # Antigravity keeps its web UI out of UI Automation unless Chromium
        # accessibility is forced, so agent-desktop sees only the title bar.
        # The switch only takes effect when this starts a new process.
        args.append(_FORCE_ACCESSIBILITY_SWITCH)
    return args


def launch_ide(kind: str, folder: Optional[str] = None) -> tuple[bool, str]:
    """Start the IDE, optionally opening ``folder``.

    The caller is responsible for sandbox-checking ``folder`` first.
    """
    label = IDE_LABELS.get(kind, kind)
    exe = find_ide_executable(kind)
    if exe is None:
        env_var = _IDE_SPECS[kind][0]
        return False, (
            f"Could not find {label}. Install it, or set {env_var} in your "
            "Pocket Desk Agent config to the full path of its .exe."
        )

    args = ide_launch_args(kind, exe)
    if folder:
        args.append(folder)
    try:
        subprocess.Popen(args, shell=False, close_fds=True)
    except OSError as exc:
        logger.error("Failed to start %s (%s): %s", label, exe, exc, exc_info=True)
        return False, f"Failed to start {label}: {exc}"
    return True, f"Started {label}" + (f" with folder:\n`{folder}`" if folder else ".")
