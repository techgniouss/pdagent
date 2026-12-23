"""Claude Code's official Remote Control (``claude remote-control``).

Starts Remote Control in a folder and returns the claude.ai/code link, so the
session continues in the Claude app on the phone. Approvals for that session
happen in the Claude app, not in Telegram.

First use in a folder may ask to trust it and to turn Remote Control on. Those
questions need a terminal on the PC; when they come up, the user is told to run
``claude remote-control`` there once.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Optional

from pocket_desk_agent.integrations import tools

URL_RE = re.compile(r"https://claude\.ai/code[^\s\"'<>]*")
START_TIMEOUT_SECS = 45


@dataclass
class RemoteSession:
    process: asyncio.subprocess.Process
    url: str
    folder: str


_sessions: dict[int, RemoteSession] = {}


def available() -> bool:
    return tools.find_claude_cli() is not None


def find_url(text: str) -> Optional[str]:
    from pocket_desk_agent.integrations.cli_login import clean

    match = URL_RE.search(clean(text or ""))
    return match.group(0).rstrip(".,)") if match else None


def current(user_id: int) -> Optional[RemoteSession]:
    session = _sessions.get(user_id)
    if session and session.process.returncode is not None:
        _sessions.pop(user_id, None)
        return None
    return session


async def start(user_id: int, folder: str, name: str) -> tuple[bool, str]:
    """Start Remote Control in ``folder``. Returns (ok, url or explanation)."""
    existing = current(user_id)
    if existing and existing.folder == folder:
        return True, existing.url
    if existing:
        await stop(user_id)  # one session per person, in the folder they're in now
    exe = tools.find_claude_cli()
    if not exe:
        return False, "Claude Code isn't installed on this PC."
    argv = tools.checked_argv(exe, ["remote-control", "--name", name])
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=folder,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=tools.child_env(),
        **kwargs,
    )
    seen = ""

    async def wait_for_url() -> Optional[str]:
        # Not line by line: a status line that redraws itself has no line end.
        nonlocal seen
        assert process.stdout is not None
        while True:
            chunk = await process.stdout.read(4096)
            if chunk:
                seen = (seen + chunk.decode("utf-8", "replace"))[-20000:]
            url = find_url(seen)
            # The link may still be arriving; it is complete once something follows it.
            if url and (not chunk or not clean(seen).endswith(url)):
                return url
            if not chunk:
                return None

    from pocket_desk_agent.integrations.cli_login import clean

    try:
        url = await asyncio.wait_for(wait_for_url(), START_TIMEOUT_SECS)
    except asyncio.TimeoutError:
        url = find_url(seen)
    except BaseException:
        await tools.end_process(process)
        raise
    if not url:
        await tools.end_process(process)
        tail = " ".join(line.strip() for line in clean(seen).splitlines()[-6:] if line.strip())[:500]
        lowered = tail.lower()
        if "trust" in lowered or "enable remote control" in lowered or "(y/n)" in lowered:
            return False, (
                "Remote Control needs a one-time yes on the PC for this folder. "
                f"Open a terminal in {folder}, run: claude remote-control, answer its questions, then try again."
            )
        return False, "Remote Control didn't start." + (f" It said: {tail}" if tail else "")
    _sessions[user_id] = RemoteSession(process=process, url=url, folder=folder)
    asyncio.get_running_loop().create_task(_drain(process))
    return True, url


async def _drain(process: asyncio.subprocess.Process) -> None:
    # Keep reading so the child never blocks on a full output pipe.
    try:
        while process.stdout and await process.stdout.read(4096):
            pass
    except Exception:
        pass


async def stop(user_id: int) -> bool:
    session = _sessions.pop(user_id, None)
    if session is None:
        return False
    await tools.end_process(session.process)
    return True


async def stop_all() -> None:
    for user_id in list(_sessions):
        await stop(user_id)
