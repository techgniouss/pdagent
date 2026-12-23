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

The binary itself is NOT bundled. ``install.py`` installs it with winget after
the user agrees, or they point ``CLOUDFLARED_PATH`` at an existing copy. See
``docs/REMOTE.md``.

A PC that already has its own Cloudflare settings (``config.yml`` or
``TUNNEL_*`` variables) would apply them to the quick link too: its rules
replace ``--url``, and the link answers with an empty "not found" page. The
quick link therefore always runs with a settings file of its own.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from collections import deque
from pathlib import Path
from typing import Optional

from pocket_desk_agent.app_paths import app_path, ensure_app_dir
from pocket_desk_agent.config import Config
from pocket_desk_agent.remote.install import find_installed_binary, no_window_flags

logger = logging.getLogger(__name__)

# Cloudflare can put another part between the words and the domain
# (words.something.trycloudflare.com); newer cloudflared versions get those.
_URL_PATTERN = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.trycloudflare\.com")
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
_READY_WAIT_SECS = 10.0
# The last try uses HTTP/2 and gets longer: there is no other try after it.
_READY_WAIT_LAST_SECS = 20.0
_START_MAX_ATTEMPTS = 2
_START_RETRY_BACKOFF_SECS = 1.0
_READY_PATTERNS = (
    re.compile(r"registered tunnel connection", re.IGNORECASE),
    re.compile(r"connection .* registered", re.IGNORECASE),
    re.compile(r"connected to .*cloudflare", re.IGNORECASE),
)
_LOG_DRAIN_TASKS: dict[int, asyncio.Task[None]] = {}
# What each tunnel process printed last, to explain a failure.
_OUTPUT_TAILS: dict[int, deque[str]] = {}
# Processes whose connection to Cloudflare was confirmed.
_CONFIRMED: set[int] = set()
_QUICK_CONFIG_NAME = "cloudflared-quick.yml"
_QUICK_CONFIG_TEXT = (
    "# Written by Pocket Desk Agent. The /remote quick link uses this empty file so that\n"
    "# other Cloudflare tunnel settings on this PC don't change where the link goes.\n"
    "{}\n"
)


class CloudflaredMissingError(RuntimeError):
    """Raised when the cloudflared binary cannot be found."""


class TunnelSetupError(RuntimeError):
    """A fixed-address mode is chosen but not set up; the text says what to do."""


class TailscaleMissingError(TunnelSetupError):
    """Raised when the tailscale command cannot be found."""


_TS_URL_PATTERN = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net(?::\d+)?", re.IGNORECASE)
_TS_ADMIN_PATTERN = re.compile(r"https://login\.tailscale\.com/[^\s\"'<>]+")
_TS_CANDIDATE_PATHS = (
    r"C:\Program Files\Tailscale\tailscale.exe",
    r"C:\Program Files (x86)\Tailscale\tailscale.exe",
)
_FIXED_WAIT_SECS = 20.0
# Used when something else on this PC already uses the PC's usual Tailscale address.
_TS_OTHER_PORT = 8443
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
        "Tailscale isn't installed on this PC. Tap Set up Tailscale in /remote setup, "
        "or switch back to the quick link there."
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


def _quick_env() -> dict[str, str]:
    """No ``TUNNEL_*`` variables: cloudflared reads each as a setting."""
    return {name: value for name, value in _child_env().items() if not name.upper().startswith("TUNNEL_")}


def _quick_config_path() -> str:
    ensure_app_dir()
    path = app_path(_QUICK_CONFIG_NAME)
    try:
        current = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        current = ""
    if current != _QUICK_CONFIG_TEXT:
        path.write_text(_QUICK_CONFIG_TEXT, encoding="utf-8")
    return str(path)


def connection_confirmed(proc: asyncio.subprocess.Process) -> bool:
    """True when the tunnel program said it is connected to Cloudflare."""
    return id(proc) in _CONFIRMED


def _is_limited(lines: list[str]) -> bool:
    """Cloudflare refused another quick link because this network asked for many."""
    text = "\n".join(lines).lower()
    return any(mark in text for mark in ("status 429", "status_code=429", "too many requests", "error code: 1015"))


def explain_output(lines: list[str]) -> str:
    """What went wrong and what to do, from what cloudflared printed."""
    text = "\n".join(lines).lower()
    if _is_limited(lines):
        return (
            "Cloudflare isn't giving your network another quick link right now, because it asked for many in a "
            "short time (error 429). That can last an hour or more. Wait, then send /remote once: each new try can "
            "make the wait longer. A fixed address of your own doesn't have this limit: /remote setup."
        )
    # Not just "certificate": every start prints a harmless line about a
    # missing origin certificate.
    if "x509" in text or "failed to verify certificate" in text:
        return (
            "The PC couldn't trust the connection to Cloudflare. Check that the PC's date and time are right. "
            "A security program or company network that checks secure traffic also causes this; "
            "try another network, or allow cloudflared in that program."
        )
    if "no such host" in text or "server misbehaving" in text or "getaddrinfow" in text:
        return (
            "The PC couldn't look up Cloudflare's address. Check its internet connection, "
            "and turn off any VPN, ad blocker or DNS filter for a moment to see if that's it."
        )
    if (
        "7844" in text or "failed to dial" in text or "i/o timeout" in text or "handshake did not complete" in text
        or "no recent network activity" in text or "actively refused" in text or "context deadline exceeded" in text
        or "client.timeout" in text or "forbidden by its access permissions" in text
    ):
        return (
            "The PC's network, firewall or VPN blocks the connection to Cloudflare (it uses port 7844). "
            "Allow cloudflared in the firewall or security program, turn off the VPN, or try another network. "
            "Tailscale in /remote setup is the other way in."
        )
    for line in reversed(lines):
        if "origin cert" in line.lower():
            continue
        if re.search(r"\bERR\b", line) or "error" in line.lower() or "failed" in line.lower():
            return f"cloudflared said: {line[:300]}"
    return "cloudflared gave no reason. Check the PC's internet connection, then send /remote again."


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
        creationflags=no_window_flags(),
    )
    try:
        ready = await _wait_for(proc, _line_has_ready_signal, _FIXED_WAIT_SECS)
    except Exception:
        await stop_tunnel(proc)
        raise
    if proc.returncode is not None:
        await stop_tunnel(proc)
        raise RuntimeError("cloudflared stopped at once. Check the tunnel token in /remote setup.")
    if ready:
        _CONFIRMED.add(id(proc))
    else:
        logger.warning("[remote] named tunnel did not confirm a connection in time; continuing")
    _start_log_drain(proc)
    return proc, url


def serve_address(line: str) -> str:
    """The address in a line of ``tailscale serve`` or ``funnel``, or ""."""
    match = _TS_URL_PATTERN.search(line)
    return match.group(0).lower() if match else ""


async def start_tailscale(port: int, public: bool) -> tuple[asyncio.subprocess.Process, str]:
    """Run ``tailscale funnel|serve <port>`` in the foreground and return its address.

    When the user already serves something of their own at the PC's address,
    the viewer goes next to it, on another port of the same address.
    """
    try:
        return await _start_tailscale(port, public)
    except _TailscalePortTaken:
        logger.info("[remote] the PC's Tailscale address is in use; using port %d there", _TS_OTHER_PORT)
        return await _start_tailscale(port, public, _TS_OTHER_PORT)


class _TailscalePortTaken(RuntimeError):
    """Something else is already served at this port of the PC's Tailscale address."""


async def _start_tailscale(
    port: int, public: bool, at: Optional[int] = None
) -> tuple[asyncio.subprocess.Process, str]:
    binary = resolve_tailscale()
    verb = "funnel" if public else "serve"
    proc = await asyncio.create_subprocess_exec(
        binary,
        verb,
        *([f"--https={at}"] if at else []),
        str(int(port)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_child_env(),
        creationflags=no_window_flags(),
    )
    found: dict[str, str] = {}

    def _scan(line: str) -> bool:
        admin = _TS_ADMIN_PATTERN.search(line)
        if admin:
            found["admin"] = admin.group(0)
            return True
        address = serve_address(line)
        if address:
            found["url"] = address
            return True
        return False

    try:
        await _wait_for(proc, _scan, _FIXED_WAIT_SECS)
    except BaseException:
        await stop_tunnel(proc)
        raise
    if "admin" in found and "url" not in found:
        await stop_tunnel(proc)
        what = "Funnel" if public else "HTTPS"
        raise TunnelSetupError(
            f"Tailscale asks you to turn on {what} for this PC first. Open this page, "
            f"turn it on, then send /remote again:\n{found['admin']}"
        )
    if "url" not in found or proc.returncode is not None:
        # Older versions say "foreground already exists under this port", newer ones "listener already exists".
        taken = any("already exists" in line or "already serving" in line for line in output_tail(proc))
        await stop_tunnel(proc)
        if taken and at is None:
            raise _TailscalePortTaken()
        raise RuntimeError(
            f"tailscale {verb} didn't start. Check that Tailscale is running and signed in on this PC: "
            "tap Set up Tailscale in /remote setup."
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

    found = find_installed_binary()
    if found:
        Config.CLOUDFLARED_PATH = found
        return found

    raise CloudflaredMissingError(
        "cloudflared binary not found. Install it with "
        "`winget install Cloudflare.cloudflared` or set CLOUDFLARED_PATH."
    )


async def start_quick_tunnel(port: int) -> tuple[asyncio.subprocess.Process, str]:
    """Spawn cloudflared and return (process, public_url).

    cloudflared's usual connection (QUIC) needs UDP, which some home routers,
    offices and VPNs block; the second try uses HTTP/2 over TCP instead. A
    link whose connection was never confirmed is still returned, since a new
    cloudflared may word its messages differently: the caller checks it
    (:func:`connection_confirmed`, ``health.check_link``) before it shows it.

    Caller is responsible for ``await stop_tunnel(proc)`` on teardown or
    on any failure further along the start path.
    """
    binary = resolve_binary()
    for attempt in range(1, _START_MAX_ATTEMPTS + 1):
        last = attempt >= _START_MAX_ATTEMPTS
        proc = await _spawn_tunnel_process(binary, port, protocol="http2" if attempt > 1 else None)
        ready = False
        problem = ""
        url = ""
        try:
            url, ready = await _read_url_and_ready(
                proc, _URL_WAIT_SECS, _READY_WAIT_LAST_SECS if last else _READY_WAIT_SECS
            )
        except asyncio.CancelledError:
            await stop_tunnel(proc)
            raise
        except Exception as exc:
            problem = str(exc)
        if not problem and proc.returncode is not None:
            problem = "cloudflared exited before the link was ready."
        if not problem and (ready or last):
            if ready:
                _CONFIRMED.add(id(proc))
            else:
                logger.warning("[remote] quick tunnel connection not confirmed; checking the link itself")
            _start_log_drain(proc)
            return proc, url

        lines = output_tail(proc)
        await stop_tunnel(proc)
        logger.warning(
            "[remote] cloudflared start attempt %d/%d failed (%s). Last output: %s",
            attempt, _START_MAX_ATTEMPTS, problem or "no connection to Cloudflare confirmed", " | ".join(lines[-5:]),
        )
        # After a "too many" answer, asking again at once only makes it worse.
        if last or _is_limited(lines):
            raise RuntimeError(explain_output(lines))
        await asyncio.sleep(_START_RETRY_BACKOFF_SECS * attempt)

    raise RuntimeError("cloudflared failed to initialize quick tunnel.")


async def _spawn_tunnel_process(
    binary: str, port: int, protocol: Optional[str] = None
) -> asyncio.subprocess.Process:
    """Spawn the cloudflared subprocess for a local HTTP target."""
    args = [
        "tunnel",
        "--config",
        await asyncio.to_thread(_quick_config_path),
        "--url",
        f"http://127.0.0.1:{port}",
        "--no-autoupdate",
    ]
    if protocol:
        args += ["--protocol", protocol]
    return await asyncio.create_subprocess_exec(
        binary,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_quick_env(),
        creationflags=no_window_flags(),
    )


def output_tail(proc: asyncio.subprocess.Process) -> list[str]:
    """The last lines the tunnel program printed."""
    return list(_OUTPUT_TAILS.get(id(proc), ()))


def _remember_output(proc: asyncio.subprocess.Process, line: str) -> None:
    _OUTPUT_TAILS.setdefault(id(proc), deque(maxlen=40)).append(line)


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
    _remember_output(proc, line)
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
                    _remember_output(proc, line)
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
    _OUTPUT_TAILS.pop(id(proc), None)
    _CONFIRMED.discard(id(proc))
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
