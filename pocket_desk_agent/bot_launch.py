"""Starts the bot in the background and says whether it came up.

``bot.log`` belongs to the running bot alone. Earlier versions also sent the
new process's console output into it; on Windows a second open handle keeps the
log from being rotated, so it stopped working at 5 MB, and every line was in
it twice. Console output (a crash before logging is set up) now goes to
``bot-console.log``.

Standard library only: ``update_helper`` uses this while pip may be replacing
the packages the bot depends on.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

from pocket_desk_agent.app_paths import app_path

BACKGROUND_ENV = "PDAGENT_BACKGROUND"
CONSOLE_LOG = "bot-console.log"
# Written to bot.log once Telegram has accepted the bot (see main.post_init).
CONNECTED_TEXT = "Connected to Telegram."


def no_window_flags() -> int:
    """Keeps a command-line program from opening a console window of its own."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def detached_flags() -> int:
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)


def child_env() -> dict[str, str]:
    """This environment without the settings that came from the config files.

    The bot reads its files into ``os.environ``. Passed on, those old values
    would win over the files, and a setting changed on the PC would not take
    effect after /restart or /update.
    """
    from pocket_desk_agent.configure import env_from_files

    from_files = env_from_files()
    return {key: value for key, value in os.environ.items() if key not in from_files}


def start_bot() -> subprocess.Popen:
    """Start the bot detached, as ``python -m pocket_desk_agent.main``. Raises OSError."""
    env = child_env()
    env["PDAGENT_ENABLE_RELOADER"] = "0"
    env[BACKGROUND_ENV] = "1"
    console = app_path(CONSOLE_LOG)
    console.parent.mkdir(parents=True, exist_ok=True)
    with open(console, "wb") as out:
        return subprocess.Popen(
            [sys.executable, "-m", "pocket_desk_agent.main"],
            stdout=out, stderr=out, stdin=subprocess.DEVNULL,
            env=env, creationflags=detached_flags(), close_fds=True,
        )


def release_log_file(log_file: Path, console_file: Path) -> bool:
    """Point stdout and stderr somewhere else when they are ``log_file`` itself.

    A bot started by an older version (its /update or /restart) still gets
    them that way. True when something was moved.
    """
    moved = False
    for fd in (1, 2):
        try:
            if not os.path.samestat(os.fstat(fd), os.stat(log_file)):
                continue
            target = os.open(console_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.dup2(target, fd)
            finally:
                os.close(target)
            moved = True
        except (OSError, ValueError):
            continue
    return moved


class BotLogHandler(RotatingFileHandler):
    """A rotating log that goes on in the same file while Windows won't let it be renamed.

    Another program can hold bot.log open, such as the small starter program of
    a Python virtual environment after an update from an older version. The
    plain handler then drops every line; this one tries again an hour later.
    """

    _not_before = 0.0

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: N802 (logging's own name)
        return time.monotonic() >= self._not_before and bool(super().shouldRollover(record))

    def doRollover(self) -> None:  # noqa: N802
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        aside = f"{self.baseFilename}.moving"
        try:
            # Tried first by itself: the older logs must not be shifted for nothing.
            os.replace(self.baseFilename, aside)
            os.replace(aside, self.baseFilename)
        except OSError:
            self._not_before = time.monotonic() + 3600
            self.stream = self._open()
            return
        super().doRollover()


def _new_text(path: Path, offset: int) -> str:
    """What was added to ``path`` after ``offset`` (all of it when it was rotated)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(offset if handle.tell() >= offset else 0)
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _failure_reason(log_text: str) -> str:
    """The errors a bot that stopped left behind, without times and names."""
    from pocket_desk_agent.log_redaction import redact_secrets

    errors = [line.split(" - ERROR - ", 1)[1] for line in log_text.splitlines() if " - ERROR - " in line]
    if not errors:
        console = _new_text(app_path(CONSOLE_LOG), 0)
        errors = [line for line in console.splitlines() if line.strip()][-3:]
    return redact_secrets("\n".join(errors[-6:]).strip())


def start_and_check(
    timeout_secs: float = 25.0, start: Optional[Callable[[], subprocess.Popen]] = None,
) -> tuple[Optional[bool], str]:
    """(True, "") when the bot is connected, (False, why) when it stopped, (None, "") when it's still trying."""
    log_file = app_path("bot.log")
    offset = _size(log_file)
    process = (start or start_bot)()
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        code = process.poll()
        text = _new_text(log_file, offset)
        if CONNECTED_TEXT in text:
            return True, ""
        if code is not None:
            return False, _failure_reason(text) or f"it ended right away (exit code {code})"
        time.sleep(0.3)
    return None, ""
