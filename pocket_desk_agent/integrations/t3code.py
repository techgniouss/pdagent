"""T3 Code (optional, external): drive its threads with the ``t3`` command.

T3 Code (github.com/pingdotgg/t3code, MIT) runs Claude Code, Codex,
Antigravity and other agents behind one server, with its own phone app for
approvals. When it is installed, ``t3 thread`` lets Pocket Desk Agent list,
start and message its threads from Telegram. Prompts are sent on stdin
(``-``), never on the command line.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from typing import Any, Optional

from pocket_desk_agent.integrations import tools

WAIT_TIMEOUT_SECS = 30 * 60
EXIT_NEEDS_INPUT = 2
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def available() -> bool:
    return tools.which("t3") is not None


async def _run(args: list[str], *, cwd: Optional[str] = None, stdin_text: Optional[str] = None,
               timeout: float = 120) -> tuple[int, str]:
    exe = tools.which("t3")
    if not exe:
        return 127, "T3 Code isn't installed on this PC."
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = await asyncio.create_subprocess_exec(
        *tools.checked_argv(exe, args),
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=tools.child_env(),
        **kwargs,
    )
    try:
        out, _ = await asyncio.wait_for(
            process.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None), timeout
        )
    except asyncio.TimeoutError:
        await tools.end_process(process)
        return 124, "T3 Code didn't answer in time."
    return process.returncode or 0, out.decode("utf-8", "replace").strip()


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def reply_text(output: str) -> str:
    data = _json(output)
    if isinstance(data, dict):
        for key in ("reply", "text", "message", "output"):
            if isinstance(data.get(key), str) and data[key].strip():
                return data[key]
    return output


def thread_id(output: str) -> Optional[str]:
    data = _json(output)
    if isinstance(data, dict):
        for key in ("threadId", "thread_id", "id"):
            if data.get(key):
                return str(data[key])
    first = output.strip().splitlines()[0].strip() if output.strip() else ""
    # Plain output: only a bare id counts, never a sentence such as an error.
    return first if _ID_RE.fullmatch(first) else None


async def list_threads() -> str:
    _code, output = await _run(["thread", "list"])
    return output[:3500] or "No threads."


async def start(cwd: str, prompt: str) -> tuple[int, str]:
    return await _run(["thread", "start", ".", "-", "--json"], cwd=cwd, stdin_text=prompt, timeout=60)


async def send(thread: str, prompt: str) -> tuple[int, str]:
    return await _run(["thread", "send", thread, "-", "--wait", "--json"], stdin_text=prompt, timeout=WAIT_TIMEOUT_SECS)
