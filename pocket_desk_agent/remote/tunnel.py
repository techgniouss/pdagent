"""Tunnel supervisor: how the phone reaches the viewer on this PC.

The default spawns ``cloudflared tunnel --url http://127.0.0.1:<port>
--no-autoupdate`` and captures the ``trycloudflare.com`` URL from its output.
Free, no account, HTTPS, supports WebSocket upgrades.

Two opt-in modes give a fixed address that opens faster, using the user's
own free account (``REMOTE_TUNNEL``):

* ``cloudflare`` runs the user's Cloudflare Tunnel (``cloudflared tunnel run``
  with the tunnel token passed in the environment, never on the command line)
  and uses the hostname they set up for it (``REMOTE_PUBLIC_URL``).
* ``tailscale`` / ``tailscale-private`` run ``tailscale funnel <port>`` or
  ``tailscale serve <port>`` in the foreground, so stopping the process takes
  the address down again; the address is the PC's ``*.ts.net`` name.

Every mode keeps the same one-time link codes and cookie, so a fixed address
is no easier to open for someone else than the random one.

The binary itself is NOT bundled or downloaded. Users install it once
via ``winget install Cloudflare.cloudflared`` or point ``CLOUDFLARED_PATH``
at an existing install. See ``docs/REMOTE.md``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Optional

from pocket_desk_agent.config import Config

logger = logging.getLogger(__name__)

_URL_PATTERN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
# Hostnames cloudflared mentions in its own log/error lines (e.g. the
# "Post https://api.trycloudflare.com/tunnel" failure) that are not tunnels.
_NON_TUNNEL_HOSTS = frozenset({"api"})


def _extract_tunnel_url(line: str) -> Optional[str]:
    """Return the quick-tunnel URL in ``line``, ignoring cloudflared's API host."""
    for match in _URL_PATTERN.finditer(line):
        host = match.group(0).split("//", 1)[1].split(".", 1)[0]
        if host not in _NON_TUNNEL_HOSTS:
            return match.group(0)
    return None
_URL_WAIT_SECS = 25.0
_READY_WAIT_SECS = 8.0
_START_MAX_ATTEMPTS = 2
_START_RETRY_BACKOFF_SECS = 1.0
_READY_PATTERNS = (
    re.compile(r"registered tunnel connection", re.IGNORECASE),
    re.compile(r"connection .* registered", re.IGNORECASE),
    re.compile(r"connected to .*cloudflare", re.IGNORECASE),
)
_CANDIDATE_PATHS = (
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
)
_LOG_DRAIN_TASKS: dict[int, asyncio.Task[None]] = {}


class CloudflaredMissingError(RuntimeError):
    """Raised when the cloudflared binary cannot be found."""


class TunnelSetupError(RuntimeError):
    """A fixed-address mode is chosen but not set up; the text says what to do."""


class TailscaleMissingError(TunnelSetupError):
    """Raised when the tailscale command cannot be found."""


_TS_URL_PATTERN = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net", re.IGNORECASE)
_TS_ADMIN_PATTERN = re.compile(r"https://login\.tailscale\.com/[^\s\"'<>]+")
_TS_CANDIDATE_PATHS = (
    r"C:\Program Files\Tailscale\tailscale.exe",
    r"C:\Program Files (x86)\Tailscale\tailscale.exe",
)
_FIXED_WAIT_SECS = 20.0
CLOUDFLARE_DEFAULT_PORT = 8765


def tunnel_mode() -> str:
    return Config.REMOTE_TUNNEL if Config.REMOTE_TUNNEL in ("cloudflare", "tailscale", "tailscale-private") else "quick"


def local_port_for_mode() -> int:
    """The port to listen on: a Cloudflare Tunnel points at a fixed one."""
    if Config.REMOTE_PORT:
        return Config.REMOTE_PORT
    if tunnel_mode() == "cloudflare":
        return CLOUDFLARE_DEFAULT_PORT
    return 0


def resolve_tailscale() -> str:
    """Return the path to the tailscale command or raise."""
    configured = Config.TAILSCALE_PATH
    if configured and (Path(configured).is_file() or shutil.which(configured)):
        return configured
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in _TS_CANDIDATE_PATHS:
        if Path(candidate).is_file():
            return candidate
    raise TailscaleMissingError(
        "Tailscale isn't installed on this PC. Install it from tailscale.com, sign in, "
        "then try again, or switch back to the quick link with /remote setup."
    )


def _child_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The tunnel process gets none of the bot's own keys."""
    try:
        from pocket_desk_agent.integrations.tools import child_env

        return child_env(extra)
    except Exception:
        env = dict(os.environ)
        env.update(extra or {})
        return env


async def start_tunnel(port: int) -> tuple[asyncio.subprocess.Process, str]:
    """Open the tunnel the user chose and return (process, public https URL)."""
    mode = tunnel_mode()
    if mode == "cloudflare":
        return await start_named_cloudflare_tunnel(port)
    if mode in ("tailscale", "tailscale-private"):
        return await start_tailscale(port, public=(mode == "tailscale"))
    return await start_quick_tunnel(port)


def _check_public_url(url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(url or "")
    if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/") or parts.query:
        raise TunnelSetupError(
            "Your Cloudflare address isn't set. Send /remote setup and add the address "
            "you gave the tunnel, like https://remote.example.com."
        )
    return f"https://{parts.netloc}"


async def start_named_cloudflare_tunnel(port: int) -> tuple[asyncio.subprocess.Process, str]:
    """Run the user's own Cloudflare Tunnel; its public hostname must point at ``port``."""
    if not Config.CLOUDFLARE_TUNNEL_TOKEN:
        raise TunnelSetupError(
            "Your Cloudflare tunnel token isn't saved. Send /remote setup to add it, "
            "or switch back to the quick link there."
        )
    url = _check_public_url(Config.REMOTE_PUBLIC_URL)
    binary = resolve_binary()
    proc = await asyncio.create_subprocess_exec(
        binary,
        "tunnel",
        "--no-autoupdate",
        "run",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        # cloudflared reads TUNNEL_TOKEN itself; on the command line the
        # token would show in every process list.
        env=_child_env({"TUNNEL_TOKEN": Config.CLOUDFLARE_TUNNEL_TOKEN}),
    )
    try:
        ready = await _wait_for(proc, _line_has_ready_signal, _FIXED_WAIT_SECS)
    except Exception:
        await stop_tunnel(proc)
        raise
    if proc.returncode is not None:
        await stop_tunnel(proc)
        raise RuntimeError("cloudflared stopped at once. Check the tunnel token in /remote setup.")
    if not ready:
        logger.warning("[remote] named tunnel did not confirm a connection in time; continuing")
    _start_log_drain(proc)
    return proc, url


async def start_tailscale(port: int, public: bool) -> tuple[asyncio.subprocess.Process, str]:
    """Run ``tailscale funnel|serve <port>`` in the foreground and return its address."""
    binary = resolve_tailscale()
    verb = "funnel" if public else "serve"
    proc = await asyncio.create_subprocess_exec(
        binary,
        verb,
        str(int(port)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_child_env(),
    )
    found: dict[str, str] = {}

    def _scan(line: str) -> bool:
        admin = _TS_ADMIN_PATTERN.search(line)
        if admin:
            found["admin"] = admin.group(0)
            return True
        match = _TS_URL_PATTERN.search(line)
        if match:
            found["url"] = match.group(0).lower()
            return True
        return False

    try:
        await _wait_for(proc, _scan, _FIXED_WAIT_SECS)
    except Exception:
        await stop_tunnel(proc)
        raise
    if "admin" in found and "url" not in found:
        await stop_tunnel(proc)
        what = "Funnel" if public else "HTTPS"
        raise TunnelSetupError(
            f"Tailscale asks you to turn on {what} for this PC first. Open this page, "
            f"turn it on, then send /remote again:\n{found['admin']}"
        )
    if proc.returncode is not None or "url" not in found:
        await stop_tunnel(proc)
        raise RuntimeError(
            f"tailscale {verb} didn't start. Check that Tailscale is running and signed in on this PC."
        )
    _start_log_drain(proc)
    return proc, found["url"]


async def _wait_for(proc: asyncio.subprocess.Process, match, timeout_secs: float) -> bool:
    """Read output lines until ``match(line)`` is true; False on timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_secs
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        line = await _read_output_line(proc, max(0.1, remaining))
        if line is None:
            continue
        if line == "":
            return False
        if match(line):
            return True


def _discover_binary() -> Optional[str]:
    """Find cloudflared from PATH or common Windows install locations."""
    found = shutil.which("cloudflared")
    if found:
        return found

    search = list(_CANDIDATE_PATHS)
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        search.append(
            str(Path(local_appdata) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe")
        )

    for candidate in search:
        if Path(candidate).is_file():
            return candidate
    return None


def resolve_binary() -> str:
    """Return the path to the cloudflared binary or raise."""
    if Config.CLOUDFLARED_PATH:
        configured = Config.CLOUDFLARED_PATH
        if Path(configured).is_file():
            return configured
        if shutil.which(configured):
            return configured
        logger.warning(
            "[remote] CLOUDFLARED_PATH='%s' is not executable; trying PATH.",
            configured,
        )

    found = _discover_binary()
    if found:
        Config.CLOUDFLARED_PATH = found
        return found

    raise CloudflaredMissingError(
        "cloudflared binary not found. Install it with "
        "`winget install Cloudflare.cloudflared` or set CLOUDFLARED_PATH."
    )


async def start_quick_tunnel(port: int) -> tuple[asyncio.subprocess.Process, str]:
    """Spawn cloudflared and return (process, public_url).

    Caller is responsible for ``await stop_tunnel(proc)`` on teardown or
    on any failure further along the start path.
    """
    binary = resolve_binary()
    for attempt in range(1, _START_MAX_ATTEMPTS + 1):
        proc = await _spawn_tunnel_process(binary, port)
        try:
            url, ready = await _read_url_and_ready(proc, _URL_WAIT_SECS, _READY_WAIT_SECS)
        except Exception as exc:
            await stop_tunnel(proc)
            if attempt >= _START_MAX_ATTEMPTS:
                raise RuntimeError(
                    f"cloudflared failed to initialize quick tunnel: {exc}"
                ) from exc
            logger.warning(
                "[remote] cloudflared start attempt %d/%d failed (%s); retrying",
                attempt,
                _START_MAX_ATTEMPTS,
                exc,
            )
            await asyncio.sleep(_START_RETRY_BACKOFF_SECS * attempt)
            continue

        if proc.returncode is not None:
            await stop_tunnel(proc)
            if attempt >= _START_MAX_ATTEMPTS:
                raise RuntimeError("cloudflared exited before tunnel became stable.")
            logger.warning(
                "[remote] cloudflared exited early on attempt %d/%d; retrying",
                attempt,
                _START_MAX_ATTEMPTS,
            )
            await asyncio.sleep(_START_RETRY_BACKOFF_SECS * attempt)
            continue

        if not ready and attempt < _START_MAX_ATTEMPTS:
            logger.warning(
                "[remote] quick tunnel URL was created but edge readiness was not confirmed "
                "on attempt %d/%d; restarting tunnel",
                attempt,
                _START_MAX_ATTEMPTS,
            )
            await stop_tunnel(proc)
            await asyncio.sleep(_START_RETRY_BACKOFF_SECS * attempt)
            continue

        if not ready:
            logger.warning(
                "[remote] quick tunnel readiness signal missing on final attempt; "
                "continuing with URL anyway"
            )
        _start_log_drain(proc)
        return proc, url

    raise RuntimeError("cloudflared failed to initialize quick tunnel.")


async def _spawn_tunnel_process(binary: str, port: int) -> asyncio.subprocess.Process:
    """Spawn the cloudflared subprocess for a local HTTP target."""
    return await asyncio.create_subprocess_exec(
        binary,
        "tunnel",
        "--url",
        f"http://127.0.0.1:{port}",
        "--no-autoupdate",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_child_env(),
    )


def _line_has_ready_signal(line: str) -> bool:
    """Return True when a cloudflared output line indicates edge readiness."""
    return any(pattern.search(line) for pattern in _READY_PATTERNS)


async def _read_output_line(proc: asyncio.subprocess.Process, timeout_secs: float) -> Optional[str]:
    """Read and decode one cloudflared output line with timeout.

    Returns:
    - ``None`` on timeout
    - ``""`` on EOF
    - ``" "`` for a blank line
    - decoded line otherwise
    """
    assert proc.stdout is not None
    try:
        line_bytes = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_secs)
    except asyncio.TimeoutError:
        return None
    if not line_bytes:
        return ""
    line = line_bytes.decode("utf-8", errors="replace").strip()
    if not line:
        # A blank line (tailscale prints some) is not the end of output.
        return " "
    logger.debug("[remote][tunnel] %s", line)
    return line


async def _read_url_and_ready(
    proc: asyncio.subprocess.Process, url_timeout_secs: float, ready_timeout_secs: float
) -> tuple[str, bool]:
    """Read cloudflared output until URL is found, then wait briefly for readiness."""
    loop = asyncio.get_running_loop()
    url_deadline = loop.time() + url_timeout_secs
    url: Optional[str] = None
    ready = False

    while url is None:
        remaining = url_deadline - loop.time()
        if remaining <= 0:
            raise RuntimeError(
                f"cloudflared did not produce a tunnel URL within {url_timeout_secs:.0f}s."
            )
        line = await _read_output_line(proc, max(0.1, remaining))
        if line is None:
            continue
        if line == "":
            raise RuntimeError("cloudflared closed output without producing a URL.")

        if _line_has_ready_signal(line):
            ready = True
        found_url = _extract_tunnel_url(line)
        if found_url:
            url = found_url

    if ready:
        return url, True

    ready_deadline = loop.time() + ready_timeout_secs
    while loop.time() < ready_deadline:
        remaining = ready_deadline - loop.time()
        line = await _read_output_line(proc, max(0.1, remaining))
        if line is None:
            continue
        if line == "":
            break
        if _line_has_ready_signal(line):
            return url, True
        # cloudflared may print a newer URL line in rare retries; keep the latest one.
        found_url = _extract_tunnel_url(line)
        if found_url:
            url = found_url

    return url, False


def _start_log_drain(proc: asyncio.subprocess.Process) -> None:
    """Drain cloudflared stdout in the background after URL capture."""
    if proc.stdout is None:
        return
    key = id(proc)
    if key in _LOG_DRAIN_TASKS:
        return

    async def _drain() -> None:
        try:
            while True:
                line_bytes = await proc.stdout.readline()
                if not line_bytes:
                    return
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if line:
                    logger.debug("[remote][cloudflared] %s", line)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("[remote] cloudflared log drain stopped: %s", exc)
        finally:
            _LOG_DRAIN_TASKS.pop(key, None)

    _LOG_DRAIN_TASKS[key] = asyncio.create_task(_drain())


async def _stop_log_drain(proc: asyncio.subprocess.Process) -> None:
    """Cancel and await the per-process log-drain task, if any."""
    task = _LOG_DRAIN_TASKS.pop(id(proc), None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


async def stop_tunnel(proc: asyncio.subprocess.Process) -> None:
    """Gracefully stop cloudflared. Force-kills after a timeout."""
    await _stop_log_drain(proc)
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    except Exception as exc:
        logger.debug("[remote] terminate raised: %s", exc)

    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception as exc:
            logger.debug("[remote] kill raised: %s", exc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            logger.warning("[remote] cloudflared did not exit after kill.")
