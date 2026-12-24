"""Drive desktop apps through Vercel Labs' agent-desktop, the recommended way.

agent-desktop (https://github.com/vercel-labs/agent-desktop, Apache-2.0)
reads an app's accessibility tree through Windows UI Automation and acts on
elements by reference, without screenshots, OCR or the window being in
front. The bot installs it with one tap (``agent_desktop_install``); a copy
installed with npm works too. Without it the bot falls back to the OCR /
pywinauto code, so nothing here is required.

Rules this wrapper keeps:
- The native ``.exe`` is started directly with a list of arguments; never
  through ``cmd.exe``, so labels or app names can't run shell commands.
- Only reads (``find``) and clicks on a ref the bot itself just found are
  exposed. Every click still comes from a user action in Telegram (a button
  they tapped, or a watcher they started); the AI gets no new tools here.
- ``--headed`` (foreground input) is only used where the existing code already
  takes the foreground, e.g. focusing the Claude composer before pasting.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from pocket_desk_agent.app_paths import app_path

logger = logging.getLogger(__name__)

_TIMEOUT_SECS = 20
# agent-desktop gives up after 5 seconds by itself. Every search, and every click
# or typed text (it looks its target up again), reads the whole window first, and
# that takes longer in a long chat.
_LOOK_MS = 15_000
# What it answers when it couldn't read the window, not when the thing isn't there.
_UNREAD_CODES = {"TIMEOUT", "APP_UNRESPONSIVE", "TREE_TOO_LARGE"}


class SearchFailed(Exception):
    """The window couldn't be read, so nobody knows what is in it. ``code`` is agent-desktop's."""

    def __init__(self, code: str = "") -> None:
        super().__init__(code)
        self.code = code
# `"%~dp0\node_modules\agent-desktop\...\agent-desktop.exe" %*` in npm's .cmd shim.
_CMD_SHIM_TARGET = re.compile(r'"%~dp0\\+([^"]+\.exe)"', re.IGNORECASE)

_cached_exe: Optional[Path] = None
_cache_checked = False
_checked_at = 0.0
_LOOK_AGAIN_SECS = 60


@dataclass
class DesktopElement:
    ref: str
    name: str
    role: str


def _enabled_setting() -> str:
    return os.getenv("AGENT_DESKTOP_ENABLED", "auto").strip().lower()


def is_turned_off() -> bool:
    return _enabled_setting() in {"0", "false", "no", "off"}


def own_folder() -> Path:
    """Where the bot keeps the copy it installed itself, one folder for each version."""
    return app_path("tools", "agent-desktop")


def own_copy() -> Optional[Path]:
    """The newest copy the bot installed itself, or None."""
    def version(exe: Path) -> tuple[int, ...]:
        return tuple(int(part) if part.isdigit() else 0 for part in exe.parent.name.split("."))

    try:
        return max(own_folder().glob("*/agent-desktop.exe"), key=version, default=None)
    except OSError:
        return None


def _exe_from_cmd_shim(shim: Path) -> Optional[Path]:
    """Read npm's ``agent-desktop.cmd`` and return the native exe it starts."""
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _CMD_SHIM_TARGET.search(text)
    if not match:
        return None
    candidate = (shim.parent / match.group(1).replace("\\", "/")).resolve()
    try:
        candidate.relative_to(shim.parent.resolve())
    except ValueError:
        return None  # a shim pointing outside its own folder is not trusted
    return candidate if candidate.is_file() else None


def find_executable() -> Optional[Path]:
    """Locate the agent-desktop binary, or None when it isn't installed/enabled."""
    global _cached_exe
    # A found copy is remembered; a missing one is looked for again after a
    # minute, so installing it needs no restart of the bot.
    if _cache_checked and (_cached_exe is not None or time.monotonic() - _checked_at < _LOOK_AGAIN_SECS):
        return _cached_exe
    _remember_check()
    _cached_exe = None

    if is_turned_off():
        return None

    override = os.getenv("AGENT_DESKTOP_PATH", "").strip()
    if override:
        path = Path(os.path.expandvars(override)).expanduser()
        if path.is_file():
            _cached_exe = path
            return path
        logger.warning("AGENT_DESKTOP_PATH=%s is not a file; ignoring it", override)

    found = shutil.which("agent-desktop")
    if found:
        path = Path(found)
        if path.suffix.lower() == ".exe" or platform.system() != "Windows":
            _cached_exe = path
        elif path.suffix.lower() == ".cmd":
            _cached_exe = _exe_from_cmd_shim(path)
        else:
            cmd = path.with_suffix(".cmd")
            _cached_exe = _exe_from_cmd_shim(cmd) if cmd.is_file() else None
    if _cached_exe is None and platform.system() == "Windows":
        _cached_exe = own_copy()
    return _cached_exe


def _remember_check() -> None:
    global _cache_checked, _checked_at
    _cache_checked = True
    _checked_at = time.monotonic()


def reset_cache() -> None:
    """Forget the cached location (tests, or after the user installs it)."""
    global _cached_exe, _cache_checked
    _cached_exe = None
    _cache_checked = False


def is_available() -> bool:
    return find_executable() is not None


def run(
    args: list[str], *, headed: bool = False, timeout: float = _TIMEOUT_SECS, exe: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Run one agent-desktop command and return its JSON envelope, or None."""
    exe = exe or find_executable()
    if exe is None:
        return None
    argv = [str(exe)] + (["--headed"] if headed else []) + [str(arg) for arg in args]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("agent-desktop %s failed to run: %s", args[:1], exc)
        return None
    try:
        envelope = json.loads(completed.stdout or "{}")
    except ValueError:
        logger.warning("agent-desktop %s returned non-JSON output", args[:1])
        return None
    if not isinstance(envelope, dict):
        return None
    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        logger.info("agent-desktop %s: %s %s", args[:1], error.get("code"), error.get("message"))
    return envelope


def _error_code(envelope: Optional[dict[str, Any]]) -> str:
    return str(((envelope or {}).get("error") or {}).get("code") or "")


def _run_patiently(args: list[str], *, headed: bool = False, extra_ms: int = 0) -> Optional[dict[str, Any]]:
    """``run`` with the time that a long chat needs."""
    allowed = _LOOK_MS + extra_ms
    envelope = run([*args, "--timeout-ms", str(allowed)], headed=headed, timeout=allowed / 1000 + 10)
    if _error_code(envelope) == "INVALID_ARGS":
        # A copy older than ours, installed with npm, may not know the time limit.
        envelope = run(args, headed=headed)
    return envelope


def _find(app: str, limit: int, *more: str) -> Optional[dict[str, Any]]:
    return _run_patiently(["find", "--app", app, "--limit", str(max(0, limit)), *more])


def _check_was_read(envelope: Optional[dict[str, Any]]) -> None:
    if envelope is None or _error_code(envelope) in _UNREAD_CODES:
        raise SearchFailed(_error_code(envelope))


def find_elements(
    app: str, *, role: Optional[str] = None, name: Optional[str] = None, limit: int = 20, strict: bool = False,
) -> list[DesktopElement]:
    """Elements of ``app`` matching role/name, with refs usable by ``click``. A ``limit`` of 0 means all.

    An empty list can also mean that the window couldn't be read; ``strict``
    raises :class:`SearchFailed` then.
    """
    more: list[str] = []
    if role:
        more += ["--role", role]
    if name:
        more += ["--name", name]
    envelope = _find(app, limit, *more)
    if strict:
        _check_was_read(envelope)
    if not envelope or not envelope.get("ok"):
        message = str(((envelope or {}).get("error") or {}).get("message") or "")
        if "tree is still thin" in message:
            logger.warning(
                "agent-desktop can't see inside %s: its Chromium accessibility is off. "
                "Restart %s with --force-renderer-accessibility (/openantigravity does this).",
                app,
                app,
            )
        return []
    matches = (envelope.get("data") or {}).get("matches") or []
    elements = []
    for match in matches:
        if not isinstance(match, dict):
            continue
        ref = str(match.get("ref_id") or match.get("ref") or "")
        if not ref.startswith("@"):
            continue
        elements.append(
            DesktopElement(ref=ref, name=str(match.get("name") or ""), role=str(match.get("role") or role or ""))
        )
    return elements


def click(ref: str, *, headed: bool = False) -> tuple[bool, str]:
    """Click an element by ref. Headless clicks don't take the foreground."""
    if not ref.startswith("@"):
        return False, "Invalid element reference."
    envelope = _run_patiently(["click", ref], headed=headed)
    if envelope is None:
        return False, "agent-desktop is not available."
    if envelope.get("ok"):
        return True, ""
    error = envelope.get("error") or {}
    return False, f"{error.get('code', 'ERROR')}: {error.get('message', 'click failed')}"


def screen_access(envelope: Optional[dict[str, Any]]) -> str:
    """"granted", "denied", … from the answer to ``status``; "unknown" when it doesn't say."""
    data = (envelope or {}).get("data") or {}
    access = (data.get("permissions") or {}).get("accessibility")
    if isinstance(access, dict):  # {"state": "denied", "suggestion": …}
        access = access.get("state")
    return str(access or "unknown").lower()


def read_texts(app: str, *, strict: bool = False) -> list[str]:
    """The text pieces agent-desktop can see in ``app``, top to bottom.

    Chat apps show each message as text elements, so the last few entries are
    usually the latest reply. Empty strings and duplicates in a row are dropped.
    ``strict`` is as in :func:`find_elements`.
    """
    # Plain text has no ref to act on, so find_elements() would leave it out.
    envelope = _find(app, 0, "--role", "statictext")
    if strict:
        _check_was_read(envelope)
    if not envelope or not envelope.get("ok"):
        return []
    texts: list[str] = []
    for match in (envelope.get("data") or {}).get("matches") or []:
        if not isinstance(match, dict):
            continue
        text = str(match.get("name") or match.get("value") or "").strip()
        if text and (not texts or texts[-1] != text):
            texts.append(text)
    return texts


def last_text(app: str, *, max_chars: int = 3500, strict: bool = False) -> str:
    """Roughly the last ``max_chars`` characters of text shown in ``app``."""
    pieces: list[str] = []
    total = 0
    for text in reversed(read_texts(app, strict=strict)):
        pieces.append(text)
        total += len(text) + 1
        if total >= max_chars:
            break
    joined = "\n".join(reversed(pieces))
    return joined[-max_chars:]


def _result(envelope: Optional[dict[str, Any]], what: str) -> tuple[bool, str]:
    if envelope is None:
        return False, "agent-desktop is not available."
    if envelope.get("ok"):
        return True, ""
    error = envelope.get("error") or {}
    return False, f"{error.get('code', 'ERROR')}: {error.get('message', what + ' failed')}"


def type_text(ref: str, text: str, *, headed: bool = False) -> tuple[bool, str]:
    """Type ``text`` into the element ``ref`` (an app's chat box, say).

    agent-desktop is started as its own .exe with an argument list, never
    through a shell, so the text needs no escaping.
    """
    if not ref.startswith("@"):
        return False, "Invalid element reference."
    return _result(_run_patiently(["type", ref, text], headed=headed, extra_ms=30 * len(text)), "type")


def press(combo: str, *, app: Optional[str] = None, headed: bool = False) -> tuple[bool, str]:
    """Press a key combo such as ``return`` or ``shift+return``, sent to ``app``'s process."""
    args = ["press", combo]
    if app:
        args += ["--app", app]
    return _result(run(args, headed=headed), "press")
