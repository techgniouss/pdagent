"""Install a pinned release with pip, working around Windows file locks.

Kept free of third-party imports on purpose: ``update_helper`` runs this while
pip may be replacing compiled modules of packages such as ``requests``, so
loading them here could lock the very files pip needs to overwrite.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import sysconfig
import time
from pathlib import Path
from typing import Optional

from pocket_desk_agent.app_paths import app_path

logger = logging.getLogger(__name__)

PACKAGE_NAME = "pocket-desk-agent"
_LAUNCHER_NAMES = ("pdagent.exe", "pdagent-script.py")
_OLD_LAUNCHER_SUFFIX = ".old"
_VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}([abc]|rc)?\d*(\.post\d+)?(\.dev\d+)?$")
_LOCK_ERROR_MARKERS = ("winerror 32", "winerror 5", "being used by another process", "access is denied")
UPDATE_RESULT_FILE = "update_result.json"


def is_valid_version(version: str) -> bool:
    """True for a plain PEP 440 release string such as ``3.7.0`` or ``3.8.0rc1``."""
    return bool(_VERSION_RE.match(version or ""))


def looks_like_file_lock_error(output: str) -> bool:
    lowered = (output or "").lower()
    return any(marker in lowered for marker in _LOCK_ERROR_MARKERS)


def _script_dirs() -> list[Path]:
    """Every scripts folder where pip may have put the ``pdagent`` launcher."""
    dirs: list[Path] = []
    for scheme in (None, f"{os.name}_user"):
        try:
            raw = sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")
        except KeyError:
            continue
        if raw:
            path = Path(raw)
            if path not in dirs:
                dirs.append(path)
    return dirs


def move_launchers_aside() -> list[tuple[Path, Path]]:
    """Rename ``pdagent.exe`` out of pip's way (Windows only).

    Windows refuses to overwrite or delete a running .exe but does allow
    renaming it, so pip can then write a fresh launcher at the original path.
    Returns ``(original, renamed)`` pairs so a failed install can undo it.
    """
    if os.name != "nt":
        return []
    moved: list[tuple[Path, Path]] = []
    stamp = str(int(time.time()))
    for folder in _script_dirs():
        for name in _LAUNCHER_NAMES:
            original = folder / name
            if not original.is_file():
                continue
            renamed = original.with_name(f"{name}.{stamp}{_OLD_LAUNCHER_SUFFIX}")
            try:
                original.rename(renamed)
                moved.append((original, renamed))
            except OSError as exc:
                logger.warning("Could not move %s aside before updating: %s", original, exc)
    return moved


def restore_launchers(moved: list[tuple[Path, Path]]) -> None:
    """Put renamed launchers back when pip did not write new ones."""
    for original, renamed in moved:
        if original.exists() or not renamed.exists():
            continue
        try:
            renamed.rename(original)
        except OSError as exc:
            logger.warning("Could not restore %s: %s", original, exc)


def cleanup_old_launchers() -> int:
    """Delete launchers left behind by earlier updates; returns how many went."""
    removed = 0
    for folder in _script_dirs():
        if not folder.is_dir():
            continue
        for path in folder.glob(f"pdagent*{_OLD_LAUNCHER_SUFFIX}"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass  # still running (e.g. an old console window); next start retries
    return removed


def install_version(version: str, timeout_secs: int = 180) -> tuple[bool, str]:
    """``pip install pocket-desk-agent==<version>``; returns (ok, pip's error text)."""
    if not is_valid_version(version):
        return False, f"Invalid version string: {version!r}"
    moved = move_launchers_aside()
    try:
        result = subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                f"{PACKAGE_NAME}=={version}",
                "--disable-pip-version-check", "--quiet",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_secs,
        )
    except subprocess.TimeoutExpired:
        restore_launchers(moved)
        return False, f"pip did not finish within {timeout_secs} seconds."
    except OSError as exc:
        restore_launchers(moved)
        return False, str(exc)
    if result.returncode != 0:
        restore_launchers(moved)
        return False, (result.stderr or result.stdout or "").strip()
    return True, ""


def spawn_bot_process() -> bool:
    """Start the bot as a detached ``python -m pocket_desk_agent.main``."""
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    env = dict(os.environ)
    env["PDAGENT_ENABLE_RELOADER"] = "0"
    log_file = app_path("bot.log")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(log_file, "ab") as log:
            subprocess.Popen(
                [sys.executable, "-m", "pocket_desk_agent.main"],
                stdout=log,
                stderr=log,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=creationflags,
                close_fds=True,
            )
        return True
    except OSError as exc:
        logger.error("Could not start the bot: %s", exc)
        return False


def spawn_update_helper(version: str, wait_pid: int) -> bool:
    """Start ``update_helper`` detached so it can finish after this process exits."""
    if not is_valid_version(version):
        return False
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    try:
        subprocess.Popen(
            [
                sys.executable, "-m", "pocket_desk_agent.update_helper",
                "--version", version, "--wait-pid", str(wait_pid),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        return True
    except OSError as exc:
        logger.error("Could not start the update helper: %s", exc)
        return False


def save_update_result(*, ok: bool, version: str, detail: str = "") -> None:
    path = app_path(UPDATE_RESULT_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"ok": ok, "version": version, "detail": detail[-800:], "at": time.time()}),
        encoding="utf-8",
    )


def pop_update_result() -> Optional[dict]:
    """Return and delete the outcome a previous update left for the new bot."""
    path = app_path(UPDATE_RESULT_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        path.unlink()
    except OSError:
        pass
    return data if isinstance(data, dict) else None
