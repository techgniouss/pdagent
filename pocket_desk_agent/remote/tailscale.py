"""What Tailscale on this PC can do right now, and the steps to set it up.

``look`` asks Tailscale's own command line and names the one thing that is
missing (:class:`State`). The other functions each do one step: install it,
start its app, sign in, turn on secure (HTTPS) links. The chat pages for them
are in ``handlers/tailscale_setup.py``.

Facts this relies on, from Tailscale's documentation and its command-line
source: a normal Windows user may sign in and forward a port, only the install
needs permission at the PC; and on Windows Tailscale disconnects when none of
its programs is connected to its service, so its tray app has to run.

The sign-in page's address is a secret (whoever opens it puts this PC in their
own Tailscale account), so the sign-in reads its program's output here and
never logs it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import platform
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from pocket_desk_agent.remote.install import no_window_flags, winget_available

logger = logging.getLogger(__name__)

# What is missing, in the order to fix it.
MISSING = "missing"
NOT_RUNNING = "not_running"
OTHER_USER = "other_user"
SIGNED_OUT = "signed_out"
NOT_APPROVED = "not_approved"
TURNED_OFF = "turned_off"
CONNECTING = "connecting"
NO_HTTPS = "no_https"
NO_DEVICE = "no_device"
READY = "ready"

_STATUS_TIMEOUT_SECS = 8.0
_CONNECT_WAIT_SECS = 10.0
_POLL_SECS = 1.0
_LINK_WAIT_SECS = 10 * 60
_SETTLE_SECS = 30.0
_INSTALL_TIMEOUT_SECS = 10 * 60
_TRAY_APP = "tailscale-ipn.exe"
_LINK = re.compile(r"https://[^\s\"'<>]+")
_PHONES = {"android", "ios"}
# A plain name, for people who don't want the PC's own name in a public list.
NEUTRAL_NAME = "my-pc"

# Called with a page the user has to open.
OnLink = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class State:
    step: str
    # The PC's address in the account (pc.words.ts.net), and the account.
    address: str = ""
    account: str = ""
    # Another device of the same person is in the account; a phone; a phone
    # that is connected now.
    has_phone: bool = False
    phone_on: bool = False
    # Days until Tailscale wants the PC to sign in again; None when it doesn't.
    days_left: Optional[int] = None
    detail: str = ""

    @property
    def signed_in(self) -> bool:
        """The PC is in an account now, whatever else is missing."""
        return self.step in (NOT_APPROVED, NO_HTTPS, NO_DEVICE, READY)

    @property
    def usable(self) -> bool:
        """A private link would work, on a device that is in the account."""
        return self.step == READY


def _run(args: list[str], timeout: float) -> tuple[Optional[int], str, str]:
    """(exit code, output, errors); the code is None when it didn't run or finish. Blocking."""
    from pocket_desk_agent.remote.tunnel import _child_env

    try:
        done = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            stdin=subprocess.DEVNULL, creationflags=no_window_flags(), env=_child_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "", type(exc).__name__
    return done.returncode, done.stdout or "", done.stderr or ""


def _days_left(expiry: Any) -> Optional[int]:
    if not isinstance(expiry, str) or not expiry:
        return None
    try:
        # Python before 3.11 can't read more than six digits after the point; neither do we need them.
        when = dt.datetime.fromisoformat(re.sub(r"\.\d+", "", expiry).replace("Z", "+00:00"))
        return max(0, (when - dt.datetime.now(dt.timezone.utc)).days)
    except (ValueError, TypeError):
        return None


def _read(answer: dict) -> State:
    """The state in the answer of ``tailscale status --json``."""
    me = answer.get("Self") or {}
    users = answer.get("User") or {}
    address = str(me.get("DNSName") or "").rstrip(".").lower()
    account = str((users.get(str(me.get("UserID"))) or {}).get("LoginName") or "")
    backend = str(answer.get("BackendState") or "")
    early = {
        "NeedsLogin": SIGNED_OUT, "NeedsMachineAuth": NOT_APPROVED, "Stopped": TURNED_OFF,
    }.get(backend)
    if early:
        return State(early, address=address, account=account)
    if backend != "Running" or not address:
        return State(CONNECTING, address=address, account=account)

    tagged = bool(me.get("Tags"))
    own = [
        peer for peer in (answer.get("Peer") or {}).values()
        if isinstance(peer, dict) and not peer.get("Expired") and not peer.get("ShareeNode")
        # A tagged PC belongs to no person, so any person's device counts.
        and (not peer.get("Tags") if tagged else peer.get("UserID") == me.get("UserID"))
    ]
    phones = [peer for peer in own if str(peer.get("OS") or "").lower() in _PHONES]
    if not answer.get("CertDomains"):
        step = NO_HTTPS
    elif not own:
        step = NO_DEVICE
    else:
        step = READY
    return State(
        step, address=address, account=account, has_phone=bool(phones),
        phone_on=any(peer.get("Online") for peer in phones), days_left=_days_left(me.get("KeyExpiry")),
    )


def _ask(binary: str) -> State:
    code, output, errors = _run([binary, "status", "--json"], _STATUS_TIMEOUT_SECS)
    try:
        answer = json.loads(output)
    except ValueError:
        answer = None
    if isinstance(answer, dict) and answer.get("BackendState"):
        return _read(answer)
    if "already in use" in errors.lower():
        return State(OTHER_USER)
    logger.info("[tailscale] no status (exit %s)", code)
    return State(NOT_RUNNING)


def look(start: bool = True) -> State:
    """What is missing on this PC for a private Tailscale link. Blocking.

    With ``start`` it also starts Tailscale's own app when that isn't running,
    and waits a moment for it. Only a tap in the setup asks for that; without
    it nothing on the PC changes.
    """
    from pocket_desk_agent.remote.tunnel import TailscaleMissingError, resolve_tailscale

    try:
        binary = resolve_tailscale()
    except TailscaleMissingError:
        return State(MISSING)
    state = _ask(binary)
    if start and state.step in (NOT_RUNNING, CONNECTING):
        start_app(binary)
        end = time.monotonic() + _CONNECT_WAIT_SECS
        while state.step in (NOT_RUNNING, CONNECTING) and time.monotonic() < end:
            time.sleep(_POLL_SECS)
            state = _ask(binary)
    return state


def start_app(binary: str) -> bool:
    """Start Tailscale's tray app when it isn't running. Blocking."""
    if platform.system() != "Windows":
        return False
    app = Path(binary).with_name(_TRAY_APP)
    try:
        import psutil

        if any((proc.info.get("name") or "").lower() == _TRAY_APP for proc in psutil.process_iter(["name"])):
            return True
        if not app.is_file():
            return False
        subprocess.Popen(
            [str(app)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=no_window_flags(), close_fds=True,
        )
        logger.info("[tailscale] started its app")
        return True
    except Exception as exc:
        logger.info("[tailscale] could not start its app: %s", type(exc).__name__)
        return False


# ── The steps ───────────────────────────────────────────────────────────
def install() -> str:
    """Install Tailscale with winget; "" when it's there afterwards, else what went wrong. Blocking.

    It installs for the whole PC, so Windows asks for permission there.
    """
    from pocket_desk_agent.remote.tunnel import TailscaleMissingError, resolve_tailscale

    if platform.system() != "Windows":
        return "I can install Tailscale on Windows only. Install it from tailscale.com, then tap Check again."
    if not winget_available():
        return (
            "This PC doesn't have winget, Windows' own installer. Download Tailscale from tailscale.com on the PC "
            "and run it, then tap Check again."
        )
    code, _output, _errors = _run(
        ["winget", "install", "--id", "Tailscale.Tailscale", "-e", "--silent",
         "--accept-source-agreements", "--accept-package-agreements"],
        _INSTALL_TIMEOUT_SECS,
    )
    logger.info("[tailscale] winget finished (exit %s)", code)
    try:
        # winget can report an error although the program is there, so look.
        resolve_tailscale()
        return ""
    except TailscaleMissingError:
        pass
    if code is None:
        return (
            "The install didn't finish in 10 minutes. Windows is probably still asking for permission on the PC's "
            "screen. Press Yes there, then tap Check again."
        )
    return (
        f"Windows didn't install Tailscale (winget code {code}). Usually nobody pressed Yes on the PC's screen in "
        "time. Try again when someone is at the PC, or install it there from tailscale.com."
    )


async def _follow(args: list[str], on_link: OnLink, timeout: float, done: Optional[Callable[[str], bool]] = None) -> tuple[bool, bool]:
    """Run a Tailscale command that may print a page to open; (it ended well, it ran out of time).

    Its output isn't logged. ``done`` ends it early at a line that says it worked.
    """
    from pocket_desk_agent.remote.tunnel import _child_env

    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env=_child_env(), creationflags=no_window_flags(),
    )
    shown: set[str] = set()

    async def read() -> bool:
        assert proc.stdout is not None
        while True:
            line = (await proc.stdout.readline()).decode("utf-8", errors="replace")
            if not line:
                return await proc.wait() == 0
            if done is not None and done(line):
                return True
            for link in _LINK.findall(line):
                if link not in shown:
                    shown.add(link)
                    await on_link(link)

    try:
        return await asyncio.wait_for(read(), timeout), False
    except asyncio.TimeoutError:
        return False, True
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


async def _settled(wanted: Callable[[State], bool]) -> State:
    """Tailscale's news reaches the PC a moment after the page says it's done."""
    end = time.monotonic() + _SETTLE_SECS
    while True:
        state = await asyncio.to_thread(look)
        if wanted(state) or time.monotonic() >= end:
            return state
        await asyncio.sleep(_POLL_SECS)


async def sign_in(on_link: OnLink) -> State:
    """Sign this PC in, or turn Tailscale on again. ``on_link`` gets the page the user opens."""
    from pocket_desk_agent.remote.tunnel import resolve_tailscale

    binary = resolve_tailscale()
    await asyncio.to_thread(start_app, binary)
    # No options: any option makes Tailscale compare all of its settings and refuse when one was changed.
    ended_well, _late = await _follow([binary, "up"], on_link, _LINK_WAIT_SECS)
    if not ended_well:
        return await asyncio.to_thread(look)
    return await _settled(lambda state: state.step not in (SIGNED_OUT, CONNECTING, NOT_RUNNING, TURNED_OFF))


async def turn_on_https(on_link: OnLink) -> State:
    """Let Tailscale turn on secure links for the account; ``on_link`` gets its approval page.

    ``tailscale serve`` prints that page and waits. Nothing is behind the port,
    and the command is ended as soon as it says that it's serving.
    """
    from pocket_desk_agent.remote.tunnel import resolve_tailscale, serve_address

    binary = resolve_tailscale()
    await _follow([binary, "serve", "9"], on_link, _LINK_WAIT_SECS, done=lambda line: bool(serve_address(line)))
    return await _settled(lambda state: state.step in (READY, NO_DEVICE))


def rename(name: str) -> bool:
    """Give the PC another name inside Tailscale. Blocking."""
    from pocket_desk_agent.remote.tunnel import resolve_tailscale

    return _run([resolve_tailscale(), "set", f"--hostname={name}"], _STATUS_TIMEOUT_SECS)[0] == 0


def sign_out() -> bool:
    """Take the PC out of the account it is in. Blocking."""
    from pocket_desk_agent.remote.tunnel import resolve_tailscale

    return _run([resolve_tailscale(), "logout"], 20.0)[0] == 0
