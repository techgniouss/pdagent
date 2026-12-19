"""DeskDive (optional, external): screen control from a description.

DeskDive (github.com/lymvista/DeskDive, MIT or Apache-2.0) is a separate
program the user installs and sets up with their own model. It works from
screenshots, so it is the last resort, for apps nothing else can reach.

Pocket Desk Agent only starts it after the user taps Approve in Telegram for
that exact task. DeskDive's own safety gate still applies: risky steps wait
for a Confirm click on the PC screen, and moving the mouse or pressing Esc
twice on the PC stops it.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from typing import Optional

from pocket_desk_agent.integrations import tools

RUN_TIMEOUT_SECS = 15 * 60


def available() -> bool:
    return tools.which("deskdive") is not None


async def _run(args: list[str], timeout: float, stdin_text: Optional[str] = None) -> tuple[int, str]:
    exe = tools.which("deskdive")
    if not exe:
        return 127, "DeskDive isn't installed on this PC."
    argv = tools.checked_argv(exe, args)
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **kwargs,
    )
    try:
        out, _ = await asyncio.wait_for(
            process.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None), timeout
        )
    except asyncio.TimeoutError:
        process.kill()
        await stop()
        return 124, "DeskDive was still working after the time limit, so it was stopped."
    return process.returncode or 0, out.decode("utf-8", "replace")


def summarize_doctor(output: str) -> str:
    """Turn ``deskdive doctor --json`` into a few lines."""
    try:
        data = json.loads(output)
    except ValueError:
        return output.strip()[:1500]
    checks = data.get("checks") if isinstance(data, dict) else data
    if not isinstance(checks, list):
        return json.dumps(data)[:1500]
    lines = []
    for check in checks[:20]:
        if not isinstance(check, dict):
            continue
        ok = check.get("ok", check.get("status") in {"ok", "pass", "passed"})
        name = check.get("name") or check.get("id") or "check"
        line = f"{'✅' if ok else '⚠️'} {name}"
        if not ok and check.get("fix"):
            line += f": {check['fix']}"
        lines.append(line)
    return "\n".join(lines) or "No checks reported."


async def doctor() -> str:
    code, output = await _run(["doctor", "--json"], 60)
    return summarize_doctor(output) if code in {0, 1} else output.strip()[:1500]


async def run_task(task: str) -> str:
    code, output = await _run(
        # "--prompt=TEXT" so a task that starts with "-" is never read as an option.
        ["run", f"--prompt={task}", "--text-only", "--headless"], RUN_TIMEOUT_SECS
    )
    text = output.strip()
    if len(text) > 3000:
        text = "…" + text[-3000:]
    return text or ("DeskDive finished." if code == 0 else f"DeskDive stopped (exit code {code}).")


async def stop() -> str:
    _code, output = await _run(["session", "stop", "--json"], 20)
    return output.strip()[:500] or "Stop sent."
