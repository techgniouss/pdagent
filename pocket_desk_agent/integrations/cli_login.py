"""Sign in to Claude Code and Codex from Telegram, through their own login.

The bot never handles these accounts itself. It starts the official login of
the tool on this PC (``claude auth login`` or ``codex login``), sends the link
it prints to Telegram, and hands back what the phone shows:

* a code shown on the page is typed into the tool's own prompt, or
* the ``http://localhost…`` address the phone couldn't open is replayed on
  this PC, to the tool's own waiting callback.

The tool stores the sign-in where it always does, so ``/claudecode`` and
``/codex`` use it. Codex can also sign in with a one-time code typed on the
phone (``codex login --device-auth``), which needs nothing pasted back.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qs, urlparse

import requests

from pocket_desk_agent.integrations import tools

logger = logging.getLogger(__name__)

CLAUDE = "claude"
CODEX = "codex"
LABELS = {CLAUDE: "Claude Code (your Claude plan)", CODEX: "Codex (your ChatGPT plan)"}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_URL = re.compile(r"https://[^\s\"'<>]+")
_DEVICE_CODE = re.compile(r"\b[A-Z0-9]{4,}-[A-Z0-9]{4,}\b")
_LOCAL_HOSTS = {"localhost", "127.0.0.1"}
_STARTUP_SECS = 45
_FINISH_SECS = 90
_MAX_AGE_SECS = 15 * 60


@dataclass
class LoginRun:
    tool: str
    process: asyncio.subprocess.Process
    url: str = ""
    device_code: str = ""
    redirect: str = ""  # the tool's own callback, e.g. http://localhost:1455/auth/callback
    started: float = field(default_factory=time.time)
    output: str = ""
    reader: Optional[asyncio.Task] = None
    cancelled: bool = False

    def finished(self) -> bool:
        return self.process.returncode is not None


_runs: dict[int, LoginRun] = {}


def executable(tool: str) -> Optional[str]:
    return tools.find_claude_cli() if tool == CLAUDE else tools.find_codex()


def missing_text(tool: str) -> str:
    if tool == CLAUDE:
        return "Claude Code isn't on this PC. Install it from claude.com/claude-code, then try again."
    return "Codex isn't on this PC. Install the Codex app or the Codex CLI, then try again."


def _argv(tool: str, device: bool) -> list[str]:
    path = executable(tool)
    if not path:
        raise FileNotFoundError(missing_text(tool))
    if tool == CLAUDE:
        return [path, "auth", "login", "--claudeai"]
    return [path, "login", "--device-auth"] if device else [path, "login"]


def clean(text: str) -> str:
    return _ANSI.sub("", text).replace("\r", "")


def parse_output(tool: str, text: str, device: bool) -> tuple[str, str, str]:
    """(sign-in link, one-time code, the tool's local callback) found in the output so far."""
    text = clean(text)
    url = ""
    for candidate in _URL.findall(text):
        candidate = candidate.rstrip(".,)")
        host = urlparse(candidate).hostname or ""
        if host.endswith(("claude.ai", "anthropic.com", "claude.com", "openai.com", "chatgpt.com")):
            url = candidate
            break
    code = ""
    if device:
        after = text.split("one-time code", 1)[-1] if "one-time code" in text else text
        match = _DEVICE_CODE.search(after)
        code = match.group(0) if match else ""
    redirect = ""
    if url:
        values = parse_qs(urlparse(url).query).get("redirect_uri") or []
        if values and (urlparse(values[0]).hostname or "") in _LOCAL_HOSTS:
            redirect = values[0]
    return url, code, redirect


async def _read(run: LoginRun) -> None:
    stream = run.process.stdout
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while stream is not None:
        chunk = await stream.read(1024)
        if not chunk:
            break
        run.output += decoder.decode(chunk)
        if len(run.output) > 20000:
            run.output = run.output[-20000:]


async def start(user_id: int, tool: str, device: bool = False) -> LoginRun:
    """Start the tool's own login; returns once it has printed its link."""
    await cancel(user_id)
    argv = _argv(tool, device)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=tools.child_env(),
    )
    run = LoginRun(tool=tool, process=process)
    run.reader = asyncio.create_task(_read(run))
    _runs[user_id] = run
    # A sign-in nobody finishes is stopped, so it doesn't keep its port busy.
    loop = asyncio.get_running_loop()
    loop.call_later(_MAX_AGE_SECS, lambda: loop.create_task(cancel(user_id, run)))
    deadline = time.time() + _STARTUP_SECS
    while time.time() < deadline:
        run.url, run.device_code, run.redirect = parse_output(tool, run.output, device)
        if run.url and (run.device_code or not device):
            return run
        if run.finished():
            break
        await asyncio.sleep(0.3)
    detail = clean(run.output).strip()[-400:]
    await cancel(user_id)
    raise RuntimeError(f"The sign-in didn't start. {detail or 'No link was printed.'}")


def current(user_id: int) -> Optional[LoginRun]:
    """The sign-in still waiting for this user, if any."""
    run = _runs.get(user_id)
    if run is None or run.finished() or time.time() - run.started > _MAX_AGE_SECS:
        return None
    return run


def check_callback(run: LoginRun, pasted: str) -> Optional[str]:
    """Why a pasted address can't be replayed, or None when it's the tool's own callback."""
    parsed = urlparse(pasted)
    if parsed.scheme != "http" or (parsed.hostname or "") not in _LOCAL_HOSTS:
        return "That isn't the http://localhost address the sign-in page tried to open."
    if "code=" not in parsed.query:
        return "That address has no sign-in code in it."
    if run.redirect:
        expected = urlparse(run.redirect)
        if (parsed.hostname, parsed.port, parsed.path) != (expected.hostname, expected.port, expected.path):
            return "That address isn't the one this sign-in is waiting on."
    elif "callback" not in parsed.path:
        return "That address isn't a sign-in callback."
    return None


def _replay(url: str) -> requests.Response:
    """GET the tool's own callback on this PC, never through a proxy."""
    with requests.Session() as session:
        session.trust_env = False
        return session.get(url, timeout=20, allow_redirects=False)


async def finish(user_id: int, pasted: str) -> tuple[bool, str]:
    """Hand the pasted code or callback address to the waiting login."""
    run = current(user_id)
    if run is None:
        ended = _runs.get(user_id)
        if ended is not None and ended.finished():
            # It ended without the paste: the PC's own browser finished it.
            return await wait_done(user_id, 1)
        return False, "No sign-in is waiting. Start it again from /aimodel."
    pasted = pasted.strip()
    if pasted.lower().startswith("http"):
        problem = check_callback(run, pasted)
        if problem:
            return False, problem
        try:
            response = await asyncio.to_thread(_replay, pasted)
            logger.info("Replayed %s sign-in callback: HTTP %s", run.tool, response.status_code)
        except requests.RequestException as exc:
            return False, f"The sign-in on this PC didn't take the address ({exc.__class__.__name__}). Start again."
    elif run.tool == CODEX:
        return False, "Paste the whole address the page tried to open. It starts with http://localhost:1455."
    else:
        if not re.fullmatch(r"[A-Za-z0-9_\-#.~]{6,512}", pasted):
            return False, "That doesn't look like the code from the sign-in page."
        if run.process.stdin is None:
            return False, "This sign-in doesn't take a typed code. Paste the address instead."
        run.process.stdin.write((pasted + "\n").encode())
        await run.process.stdin.drain()
    return await wait_done(user_id, _FINISH_SECS)


async def wait_done(user_id: int, timeout: float, run: Optional[LoginRun] = None) -> tuple[bool, str]:
    run = run or _runs.get(user_id)
    if run is None:
        return False, "No sign-in is waiting."
    try:
        await asyncio.wait_for(asyncio.shield(run.process.wait()), timeout=timeout)
    except asyncio.TimeoutError:
        signed_in = await asyncio.to_thread(is_signed_in, run.tool)
        if signed_in:
            await cancel(user_id, run)
            return True, f"✅ Signed in to {LABELS[run.tool]}."
        return False, "The sign-in is still waiting. Paste the code or address again, or start over."
    if run.reader:
        try:
            await asyncio.wait_for(run.reader, timeout=2)
        except asyncio.TimeoutError:
            pass
    if _runs.get(user_id) is run:
        _runs.pop(user_id, None)
    if run.cancelled:
        return False, "That sign-in was replaced by a newer one."
    if run.process.returncode == 0 or await asyncio.to_thread(is_signed_in, run.tool):
        return True, f"✅ Signed in to {LABELS[run.tool]}. /{'claudecode' if run.tool == CLAUDE else 'codex'} now uses it."
    detail = clean(run.output).strip().splitlines()[-1:] or ["no details"]
    return False, f"❌ The sign-in didn't finish: {detail[0][:300]}"


async def cancel_all() -> None:
    """Stop every waiting sign-in (the bot is shutting down)."""
    for user_id in list(_runs):
        await cancel(user_id)


async def cancel(user_id: int, run: Optional[LoginRun] = None) -> None:
    """Stop this user's waiting sign-in (or only ``run``, if it's still theirs)."""
    if run is None:
        run = _runs.pop(user_id, None)
    elif _runs.get(user_id) is run:
        _runs.pop(user_id, None)
    if run:
        run.cancelled = True
    if run and not run.finished():
        await tools.end_process(run.process)


def is_signed_in(tool: str) -> bool:
    path = executable(tool)
    if not path:
        return False
    argv = [path, "auth", "status"] if tool == CLAUDE else [path, "login", "status"]
    try:
        done = subprocess.run(
            argv, capture_output=True, encoding="utf-8", errors="replace", timeout=20, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=tools.child_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = (done.stdout or "") + (done.stderr or "")
    if tool == CLAUDE:
        return '"loggedIn": true' in text.replace("'", '"')
    return done.returncode == 0 and "logged in" in text.lower() and "not logged in" not in text.lower()
