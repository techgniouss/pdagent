"""Telegram handlers for the live remote-desktop feature.

Exposes:

* ``remote_command``       — ``/remote`` — start or re-fetch a session.
* ``stopremote_command``   — ``/stopremote`` — stop the caller's session.
* ``start_remote_session`` — internal coroutine used by both the command
  and the Gemini confirmation flow. Guarantees rollback: if any step
  fails the partially-built state is torn down and nothing is added to
  ``ACTIVE_SESSIONS``.
* ``stop_remote_session`` — internal coroutine used by both the command,
  the Gemini confirmation flow, and the bot-shutdown hook.
* ``teardown_all_sessions`` — called from ``main.py`` on shutdown.
* ``handle_remote_callback`` — the ``rmt:`` buttons: open, new link, status,
  stop, and ``/remote setup`` (which link the phone uses). The ``rmt:ts``
  buttons set up Tailscale (``handlers/tailscale_setup.py``), the ``rmt:pin``
  ones the unlock helper (``handlers/unlock_setup.py``).

With the quick link, Tailscale is the second way in when it's set up on this
PC: ``_open_backup`` gives a private Tailscale link when Cloudflare's is late or
fails, and ``_keep_opened_link`` closes the link that wasn't opened.

All heavy imports (aiohttp, qrcode, mss, xxhash) are deferred so the
idle bot never pays for them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import re
import logging
import socket
import threading
import time
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.config import Config
from pocket_desk_agent.remote.session import (
    ACTIVE_SESSIONS,
    RemoteSession,
    get_for_user,
    teardown,
)

logger = logging.getLogger(__name__)

_WATCHDOG_INTERVAL_SECS = 10
# A quick link whose address starts late: how often to look, how often to ask a
# second place, when a different fault counts as real, and when to give up.
_LINK_LOOK_SECS = 5
_LINK_SECOND_OPINION_SECS = 60
_LINK_FAULT_SECS = 180
_LINK_WAIT_SECS = 45 * 60
_CLOUDFLARED_INSTALL_HINT = (
    "cloudflared is required for the remote tunnel, and this PC doesn't have it yet.\n\n"
    "Send /remote and tap Install cloudflared, or run this on the PC:\n"
    "winget install Cloudflare.cloudflared"
)
_CLOUDFLARED_BROKEN_PREFIX = "cloudflared is on this PC but doesn't start: "


def _failed(step: str, what: str) -> str:
    """One shape for every failure: which step broke, what happened, what to do."""
    return f"❌ Remote desktop didn't start.\n\n{_failed_at(step)}\n\n{what}"


def _failed_at(step: str) -> str:
    return f"Step that failed: {step}"


def _tunnel_mode() -> str:
    from pocket_desk_agent.remote.tunnel import tunnel_mode

    return tunnel_mode()


def _wait_words(seconds: float) -> str:
    minutes = int(seconds // 60)
    return "less than a minute" if minutes < 1 else "1 minute" if minutes == 1 else f"{minutes} minutes"


def _waiting_text(session: RemoteSession) -> str:
    """The link exists but Cloudflare hasn't put its address online yet."""
    waited = time.time() - session.waiting_since
    text = (
        "⏳ Your link isn't online yet. I'll message you here as soon as it opens.\n\n"
        "Cloudflare made the link, but its address starts late. That happens at Cloudflare's end at times and can "
        "take from a few minutes to about 20. Nothing is wrong with your PC or phone.\n\n"
        "Leave it running: a new link would start the wait over."
    )
    if waited >= 60:
        text += f" Waiting for {_wait_words(waited)} so far."
    return f"{text}\n\n" + (
        session.backup_note or "If you need it sooner, Tailscale doesn't use these links: tap Set up Tailscale."
    )


def _gave_up_text() -> str:
    return (
        f"❌ The remote link never came online. Cloudflare didn't start its address in "
        f"{_LINK_WAIT_SECS // 60} minutes, so I closed it.\n\n"
        "Send /remote to try with a new link, or use Tailscale, which doesn't depend on these links: tap Set up Tailscale."
    )


def _link_problem(status: str, mode: str, port: int, confirmed: bool) -> tuple[bool, str]:
    """(stop, text) for a failed link check.

    ``stop`` means the link can't work on the phone either; otherwise the text
    is a warning to send along with it.
    """
    from pocket_desk_agent.remote import health

    own = mode == "cloudflare"
    if status == health.NO_VIEWER:
        if own:
            return True, (
                f"Your Cloudflare tunnel is connected, but it doesn't find the viewer on this PC. In the Cloudflare "
                f"dashboard, set the tunnel's public hostname to the service http://localhost:{port}."
            )
        return True, (
            "The link reached this PC, but cloudflared couldn't open the viewer on it. A security program or VPN "
            "may be blocking connections inside the PC. Allow cloudflared and python in it, or turn it off for a "
            "moment to check, then send /remote again."
        )
    if status == health.OTHER_SERVER:
        if own:
            return True, (
                f"Your Cloudflare address opens something other than the viewer. In the Cloudflare dashboard, set the "
                f"tunnel's public hostname to the service http://localhost:{port}, and check the address in /remote setup."
            )
        return True, (
            "The link opens, but something other than the viewer answers, so the phone would show an empty page. "
            "Send /remote again for a new link. If it stays, Tailscale in /remote setup is the other way in."
        )
    if status in (health.NOT_CONNECTED, health.NO_ADDRESS) or not confirmed:
        return True, (
            "Cloudflare made the link, but this PC never connected to it. The PC's network, firewall or VPN is "
            "probably blocking it (it uses port 7844). Allow cloudflared in the firewall or security program, turn "
            "off the VPN, or try another network. Tailscale in /remote setup is the other way in."
        )
    if status == health.SIGN_IN and own:
        return False, "A sign-in page is in front of your address, so the phone will ask you to sign in first."
    if status == health.DNS:
        return False, (
            "The link is up, but this PC can't find its address yet. If your phone shows an empty page or "
            "\"site can't be reached\", Cloudflare may still be starting the address, which can take from a few "
            "minutes to about 20. Refresh it now and then, or switch between Wi-Fi and mobile data."
        )
    return False, (
        "The link is up, but this PC couldn't open it to check it. If your phone shows an empty page, switch "
        "between Wi-Fi and mobile data, or try Tailscale in /remote setup."
    )


# Pending auto-install approval: {user_id: {"chat_id": int, "created_at": float}}
# Populated when /remote detects a missing cloudflared binary and asks the
# user for install approval. Consumed by the callback handler.
pending_cloudflared_install: dict[int, dict] = {}
_INSTALL_PROMPT_TTL_SECS = 600


def _is_missing_cloudflared_message(message: str) -> bool:
    """Best-effort classifier for missing-cloudflared user-facing errors."""
    text = message.lower()
    return "cloudflared" in text and (
        "not found" in text
        or "could not locate" in text
        or "required for the remote tunnel" in text
        or "set `cloudflared_path`" in text
    )


def _hydrate_cloudflared_path_from_installs() -> bool:
    """Try to discover an existing cloudflared install and cache it in Config."""
    try:
        from pocket_desk_agent.remote.install import find_installed_binary

        resolved = find_installed_binary()
        if not resolved:
            return False
        Config.CLOUDFLARED_PATH = resolved
        return True
    except Exception:
        return False


def _needs_cloudflared_install() -> bool:
    """True when the chosen link needs cloudflared and this PC doesn't have it."""
    from pocket_desk_agent.remote import tunnel

    if tunnel.tunnel_mode() not in ("quick", "cloudflare"):
        return False
    for look_for_it in (True, False):
        try:
            tunnel.resolve_binary()
            return False
        except Exception as exc:
            if not isinstance(exc, tunnel.CloudflaredMissingError) and not _is_missing_cloudflared_message(str(exc)):
                # start_remote_session says what is wrong.
                logger.debug("[remote] looking for cloudflared failed: %s", exc)
                return False
        if not look_for_it or not _hydrate_cloudflared_path_from_installs():
            return True
        logger.info("[remote] recovered cloudflared path from local install")
    return True


def _build_viewer_url(tunnel_url: str, token: str) -> str:
    """Return ``tunnel_url`` with the required ``t=<token>`` query parameter."""
    parts = urlsplit(tunnel_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["t"] = token
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _extract_link_token(url: str) -> str:
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True)).get("t", "")


REMOTE_PREFIX = "rmt"


def _tailscale_button() -> InlineKeyboardButton:
    from pocket_desk_agent.handlers.tailscale_setup import setup_button

    return setup_button()


def failure_markup(message: str) -> Optional[InlineKeyboardMarkup]:
    """Under a failed start: the second way in, when the link was the problem."""
    if _tunnel_mode() == "cloudflare" or not Config.REMOTE_ENABLED:
        return None
    if "Tailscale" in message or any(_failed_at(step) in message for step in ("opening the link", "checking the link")):
        return InlineKeyboardMarkup([[_tailscale_button()]])
    return None


def session_markup(user_id: int, private: bool = True):
    """Buttons under a remote message: open, new link, status, stop.

    "Open inside Telegram" is a Web App button (a Mini App): it works in
    private chats with any bot and needs no BotFather setup or Telegram
    Premium. It gets its own one-time link code.
    """
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

    session = get_for_user(user_id)
    if session and session.waiting:
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("ℹ️ Status", callback_data=f"{REMOTE_PREFIX}:status"),
                InlineKeyboardButton("⏹ Stop", callback_data=f"{REMOTE_PREFIX}:stop"),
            ],
            [
                _tailscale_button(),
                InlineKeyboardButton("🔀 Other ways in", callback_data=f"{REMOTE_PREFIX}:setup"),
            ],
        ])
    base = (session.base_url or redact_viewer_url(session.tunnel_url)) if session else ""
    if not session or not base:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Start remote desktop", callback_data=f"{REMOTE_PREFIX}:start")]])
    rows = []
    if private:
        url = _build_viewer_url(base, session.new_link_token())
        rows.append([InlineKeyboardButton("🖥️ Open inside Telegram", web_app=WebAppInfo(url=url))])
    rows.append([
        InlineKeyboardButton("🔗 New link", callback_data=f"{REMOTE_PREFIX}:new"),
        InlineKeyboardButton("ℹ️ Status", callback_data=f"{REMOTE_PREFIX}:status"),
    ])
    rows.append([InlineKeyboardButton("⏹ Stop", callback_data=f"{REMOTE_PREFIX}:stop")])
    return InlineKeyboardMarkup(rows)


def mini_app_markup(user_id: int):
    """Kept for callers of the older name: the session buttons, or None."""
    session = get_for_user(user_id)
    if not session or not session.base_url:
        return None
    return session_markup(user_id, private=True)


async def _show_menu_button(session: RemoteSession, bot) -> None:
    """Put a Remote button by the chat box while the session runs.

    The button opens the viewer as a Mini App with no code in its address:
    the page signs in with the launch data Telegram signs for this user
    (see web_server.check_telegram_init_data). It is a per-chat menu button
    (setChatMenuButton), available to every bot and user without Premium,
    and it is put back to the bot's usual button when the session ends.
    """
    if not Config.REMOTE_MENU_BUTTON or bot is None or not session.base_url:
        return
    if session.chat_id != session.user_id:
        return  # only a private chat has the menu button
    try:
        from telegram import MenuButtonDefault, MenuButtonWebApp, WebAppInfo

        await bot.set_chat_menu_button(
            chat_id=session.chat_id,
            menu_button=MenuButtonWebApp(text="Remote", web_app=WebAppInfo(url=f"{session.base_url}/?tg=1")),
        )
    except Exception as exc:
        logger.info("[remote] could not add the Remote button by the chat box: %s", exc)
        return

    if session.menu_button_shown:
        return  # only its address changed
    session.menu_button_shown = True

    async def _put_back() -> None:
        await bot.set_chat_menu_button(chat_id=session.chat_id, menu_button=MenuButtonDefault())

    if session.torn_down:
        await _put_back()  # it ended while Telegram was putting the button there
        return
    session.on_teardown.append(_put_back)


async def clear_stale_menu_buttons(bot, user_ids) -> None:
    """Put back the usual button where our Remote button was left behind."""
    from telegram import MenuButtonDefault, MenuButtonWebApp

    for user_id in user_ids:
        if get_for_user(user_id):
            continue
        try:
            current = await bot.get_chat_menu_button(chat_id=user_id)
        except Exception:
            continue
        if isinstance(current, MenuButtonWebApp) and current.text == "Remote" and current.web_app.url.endswith("/?tg=1"):
            try:
                await bot.set_chat_menu_button(chat_id=user_id, menu_button=MenuButtonDefault())
            except Exception as exc:
                logger.debug("[remote] could not put back the chat button for %s: %s", user_id, exc)


def _has_viewer_token(url: str) -> bool:
    """Return True when ``url`` already includes a ``t`` query parameter."""
    return "t" in dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


def redact_viewer_url(url: str) -> str:
    """Return ``url`` without its secret ``t`` token (safe to show an AI provider)."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "t"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _session_is_healthy(session: RemoteSession) -> bool:
    """Return True if an existing session still has a live tunnel process."""
    if session.torn_down:
        return False
    if session.tunnel_proc is None:
        return False
    return session.tunnel_proc.returncode is None


def _pick_free_port() -> int:
    """Ask the OS for a free localhost port. Small race is acceptable."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_qr_png(url: str) -> Optional[bytes]:
    """Render a PNG QR code for ``url``. Returns None on any failure."""
    try:
        import qrcode  # type: ignore

        img = qrcode.make(url)
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception as exc:
        logger.info("[remote] qrcode generation failed: %s", exc)
        return None


def sanitized_status(user_id: int) -> dict:
    """Safe status dict for the Gemini ``get_remote_session_status`` tool.

    Never includes the raw token: the result is sent to the AI provider, and
    the viewer URL's ``t`` parameter is the session secret.
    """
    session = get_for_user(user_id)
    if not session:
        return {"active": False}
    return {
        "active": True,
        "link_online": not session.waiting,
        "url": "" if session.waiting else session.base_url or redact_viewer_url(session.tunnel_url),
        "idle_seconds": int(session.idle_seconds()),
        "fps": session.fps,
        "quality": session.quality,
        "max_width": session.max_width,
        "started_at": int(session.started_at),
    }


# Taking one picture is quick; longer means it's stuck.
_SCREEN_CHECK_SECS = 15


def _missing_package_text(exc: ImportError) -> str:
    name = (getattr(exc, "name", None) or "").split(".")[0] or "a package"
    return (
        f"A part of the bot is missing or blocked on the PC ({name}). On the PC run:\n"
        "python -m pip install --upgrade --force-reinstall pocket-desk-agent\n"
        "Then send /restart and /remote."
    )


async def _rollback_partial_start(session: Optional[RemoteSession]) -> None:
    """Best-effort cleanup after a failed ``start_remote_session``."""
    if session is None:
        return
    try:
        await teardown(session)
    except Exception as exc:
        logger.debug("[remote] rollback teardown raised: %s", exc)


_start_locks: dict[int, asyncio.Lock] = {}


async def start_remote_session(user_id: int, chat_id: int, bot) -> tuple[bool, str]:
    """Serialize concurrent starts per user, then run :func:`_start_remote_session`.

    Without the lock two quick /remote calls both pass the "no existing
    session" check, and the second RemoteSession overwrites the first in
    ACTIVE_SESSIONS, orphaning its server and tunnel process.
    """
    lock = _start_locks.setdefault(user_id, asyncio.Lock())
    async with lock:
        return await _start_remote_session(user_id, chat_id, bot)


async def _start_remote_session(user_id: int, chat_id: int, bot) -> tuple[bool, str]:
    """Create and fully wire up a remote session for ``user_id``.

    Returns ``(success, message)``. On success, ``message`` contains the
    public URL. On failure, ``message`` is a user-facing explanation. A
    QR-code PNG is sent as a separate photo when possible.
    """
    if not Config.REMOTE_ENABLED:
        return False, "Remote desktop feature is disabled by configuration (REMOTE_ENABLED=false)."

    existing = get_for_user(user_id)
    if existing:
        from pocket_desk_agent.remote.tunnel import tunnel_mode

        if existing.waiting and existing.link_mode != tunnel_mode():
            logger.info("[remote] another kind of link was chosen; dropping the one that isn't online yet")
            await _rollback_partial_start(existing)
        elif existing.waiting and _session_is_healthy(existing):
            # A new link would start the wait at Cloudflare over.
            return True, await _backup_or_wait(existing, bot)
        elif _session_is_healthy(existing):
            # Each link works for one browser load, so hand out a fresh one.
            existing.new_link_token()
            existing.tunnel_url = _build_viewer_url(
                existing.base_url or redact_viewer_url(existing.tunnel_url),
                existing.link_token,
            )
            return (
                True,
                f"A remote session is already running.\n\nOpen: {existing.tunnel_url}\n\n"
                "This new link works once. Use /remote stop to end the session.",
            )
        else:
            logger.info("[remote] existing session for user %s is stale; recycling", user_id)
            await _rollback_partial_start(existing)

    try:
        from pocket_desk_agent.remote import tunnel as _tunnel_mod
        from pocket_desk_agent.remote import web_server as _web_server_mod
    except ImportError as exc:
        logger.warning("[remote] missing dependency: %s", exc)
        return False, _failed("loading the viewer", _missing_package_text(exc))

    mode = _tunnel_mod.tunnel_mode()
    # What is wrong with cloudflared itself, when it can't make a link at all.
    no_cloudflared = ""
    try:
        if mode in ("quick", "cloudflare"):
            from pocket_desk_agent.remote.install import pick_working_binary

            working, problem = await asyncio.to_thread(pick_working_binary, _tunnel_mod.resolve_binary())
            if working is None:
                no_cloudflared = f"{_CLOUDFLARED_BROKEN_PREFIX}{problem}."
            else:
                Config.CLOUDFLARED_PATH = working
        else:
            _tunnel_mod.resolve_tailscale()
    except _tunnel_mod.CloudflaredMissingError:
        no_cloudflared = _CLOUDFLARED_INSTALL_HINT
    except _tunnel_mod.TunnelSetupError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[remote] tunnel preflight failed")
        return False, _failed("finding cloudflared", str(exc))
    if no_cloudflared and not await _backup_ready():
        return False, no_cloudflared

    fixed_port = _tunnel_mod.local_port_for_mode()
    try:
        port = fixed_port or _pick_free_port()
    except OSError as exc:
        logger.exception("[remote] port allocation failed")
        return False, _failed("starting the viewer on the PC", f"Windows gave it no network port ({exc}). A security program may be blocking it.")

    session = RemoteSession.create(
        user_id=user_id,
        chat_id=chat_id,
        port=port,
        fps=Config.REMOTE_DEFAULT_FPS,
        quality=Config.REMOTE_JPEG_QUALITY,
        max_width=Config.REMOTE_MAX_WIDTH,
    )

    try:
        # Look at the screen first: a link to a picture that can't be taken
        # would only show a black page.
        from pocket_desk_agent.remote import capture as _capture_mod

        try:
            screen_problem = await asyncio.wait_for(
                asyncio.to_thread(_capture_mod.check_screen, session), timeout=_SCREEN_CHECK_SECS
            )
        except asyncio.TimeoutError:
            screen_problem = _capture_mod.FAILED_TEXT
        session.picture_problem = screen_problem

        try:
            runner, site = await _web_server_mod.start(session, Config.REMOTE_BIND_HOST)
        except OSError as exc:
            logger.exception("[remote] aiohttp server failed to start")
            await _rollback_partial_start(session)
            if fixed_port:
                if any(other.port == port and other is not session for other in ACTIVE_SESSIONS.values()):
                    return False, (
                        "Someone else is using remote desktop on this PC right now, and a fixed port takes one "
                        "session at a time. Try again when they're done."
                    )
                return False, (
                    f"Port {port} on this PC is taken by another program, so the remote viewer can't use it. "
                    "Close that program, or set another port in the [remote] part of the config file "
                    "(and point your tunnel at it)."
                )
            return False, _failed(
                "starting the viewer on the PC", f"{exc}\n\nA security program may be blocking it. Try /restart, then /remote."
            )
        except ImportError as exc:
            logger.exception("[remote] aiohttp server failed to start")
            await _rollback_partial_start(session)
            return False, _failed("starting the viewer on the PC", _missing_package_text(exc))
        except Exception as exc:
            logger.exception("[remote] aiohttp server failed to start")
            await _rollback_partial_start(session)
            return False, _failed("starting the viewer on the PC", f"{exc}\n\nTry /restart, then /remote.")
        session.server_runner = runner
        session.server_site = site
        session.bot = bot

        if no_cloudflared:
            return await _backup_without_cloudflared(session, bot, no_cloudflared)
        try:
            proc, url = await _tunnel_mod.start_tunnel(port)
        except _tunnel_mod.CloudflaredMissingError:
            return await _backup_without_cloudflared(session, bot, _CLOUDFLARED_INSTALL_HINT)
        except _tunnel_mod.TunnelSetupError as exc:
            await _rollback_partial_start(session)
            return False, str(exc)
        except asyncio.TimeoutError:
            return await _backup_or_fail(
                session, bot, mode, "opening the link",
                "It didn't open in time. Check the PC's internet connection, then send /remote again.",
            )
        except Exception as exc:
            logger.exception("[remote] tunnel failed")
            return await _backup_or_fail(session, bot, mode, "opening the link", str(exc))

        session.tunnel_proc = proc
        session.link_mode = mode
        link_warning = ""
        if mode in ("quick", "cloudflare"):
            from pocket_desk_agent.remote import health as _health_mod

            check = await asyncio.to_thread(_health_mod.check_link, url, session.probe_id)
            confirmed = _tunnel_mod.connection_confirmed(proc)
            if check.status == _health_mod.NO_ADDRESS and mode == "quick" and confirmed:
                session.waiting_url = url
                session.waiting_since = time.time()
                session.watchdog_task = asyncio.create_task(_idle_watchdog(session, bot))
                session.link_task = asyncio.create_task(_wait_for_link(session, bot))
                logger.info("[remote] link for user %s isn't online yet; waiting for it", user_id)
                return True, await _backup_or_wait(session, bot)
            if not check.ok:
                stop, text = _link_problem(check.status, mode, port, confirmed)
                if stop:
                    return await _backup_or_fail(session, bot, mode, "checking the link", text)
                link_warning = text
        text = await _open_session(session, url, bot, link_warning)
        session.watchdog_task = asyncio.create_task(_idle_watchdog(session, bot))
        return True, text
    except Exception as exc:
        logger.exception("[remote] unexpected start failure")
        await _rollback_partial_start(session)
        return False, _failed("starting the session", f"{exc}\n\nTry /restart, then /remote.")


# ── Tailscale as the second way in ──────────────────────────────────────
_LATE_TEXT = (
    "⏳ Cloudflare's link isn't online yet, so here is your Tailscale link. I'll send you Cloudflare's too if it "
    "comes online before you open this one. The link you open first stays, and the other one is closed."
)
_FAILED_TEXT = (
    "Cloudflare's link didn't work this time, so this one goes through Tailscale. To try Cloudflare again, tap Stop "
    "and send /remote."
)
_NO_CLOUDFLARED_TEXT = "This link goes through Tailscale, because cloudflared, which makes the usual one, "
_BACKUP_FAILED_TEXT = (
    "Tailscale is set up on this PC, but it couldn't open a link just now. Restart Tailscale on the PC, then send "
    "/remote again."
)


async def _backup_ready() -> bool:
    """A Tailscale link would work here right now, and the user wants it as the backup."""
    if not Config.REMOTE_TAILSCALE_BACKUP or _tunnel_mode() != "quick":
        return False
    from pocket_desk_agent.remote import tailscale

    try:
        return (await asyncio.to_thread(tailscale.look, False)).usable
    except Exception as exc:
        logger.warning("[remote] could not look at Tailscale: %s", type(exc).__name__)
        return False


async def _open_backup(session: RemoteSession, bot, why: str) -> Optional[str]:
    """Give the session a private Tailscale link; the text for it, or None when Tailscale isn't ready here.

    A link of Cloudflare's that the session still waits for goes on waiting as
    the spare one.
    """
    if not Config.REMOTE_TAILSCALE_BACKUP or session.link_mode == "tailscale-private":
        return None
    from pocket_desk_agent.handlers import tailscale_setup
    from pocket_desk_agent.remote import tailscale, tunnel

    session.backup_note = ""
    try:
        # Only looks: starting or changing something on the PC takes a tap in the setup.
        state = await asyncio.to_thread(tailscale.look, False)
        if not state.usable or session.torn_down:
            return None
        waited_for = session.waiting_url
        proc, url = await tunnel.start_tailscale(session.port, public=False)
    except Exception as exc:
        logger.warning("[remote] no Tailscale link as a backup: %s", type(exc).__name__)
        session.backup_note = _BACKUP_FAILED_TEXT
        return None
    if session.torn_down or session.waiting_url != waited_for or session.link_mode == "tailscale-private":
        # Meanwhile the session ended, or its own link came online.
        await tunnel.stop_tunnel(proc)
        return None
    if session.tunnel_proc is not None:
        session.set_spare(session.tunnel_proc, waited_for, session.link_mode, False)
    session.tunnel_proc, session.link_mode = proc, "tailscale-private"
    logger.info("[remote] using Tailscale for user %s", session.user_id)
    notes = [why]
    if not state.has_phone:
        notes.append("It opens on your devices with Tailscale on. I don't see a phone in your Tailscale account yet.")
    elif not state.phone_on:
        notes.append("⚠️ Tailscale looks off on your phone right now. Turn it on there first.")
    else:
        notes.append("It opens only on your own devices, with Tailscale on.")
    if state.account and session.chat_id == session.user_id:
        notes.append(f"The PC's Tailscale account: {state.account}")
    expiry = tailscale_setup.expiry_note(state)
    if expiry:
        notes.append(f"⚠️ {expiry}")
    text = await _open_session(session, url, bot)
    if session.torn_down:
        return None  # stopped while the link was on its way out
    _fetch_certificate(session, url)
    return "\n\n".join(notes + [text])


def _fetch_certificate(session: RemoteSession, url: str) -> None:
    """The first visit to a Tailscale address waits for its certificate, so make it from here."""
    from pocket_desk_agent.async_utils import spawn_background_task
    from pocket_desk_agent.remote import health

    spawn_background_task(asyncio.to_thread(health.probe, url, session.probe_id))


async def _backup_or_wait(session: RemoteSession, bot) -> str:
    """Cloudflare's link is late: the Tailscale link when it's ready here, else how the wait stands."""
    text = await _open_backup(session, bot, _LATE_TEXT)
    if session.torn_down:
        return "The session ended meanwhile. Send /remote to start again."
    if text or session.waiting:
        return text or _waiting_text(session)
    return "Your link just came online. It's in my other message here."


async def _backup_or_fail(session: RemoteSession, bot, mode: str, step: str, what: str) -> tuple[bool, str]:
    """The quick link failed for good: go on with Tailscale if it's ready here, else say what failed."""
    if mode == "quick":
        failed, session.tunnel_proc = session.tunnel_proc, None
        if failed is not None:
            from pocket_desk_agent.remote.tunnel import stop_tunnel

            await stop_tunnel(failed)
        text = await _open_backup(session, bot, f"{_FAILED_TEXT}\n\nWhat went wrong: {_reason_only(what)}")
        if text:
            session.watchdog_task = asyncio.create_task(_idle_watchdog(session, bot))
            return True, text
    await _rollback_partial_start(session)
    return False, _failed(step, f"{what}\n\n{session.backup_note}" if session.backup_note else what)


def _reason_only(what: str) -> str:
    """A failure's text without its advice about /remote, which doesn't fit beside a link that works."""
    kept = [part for part in re.split(r"(?<=[.!?])\s+", what.strip()) if "/remote" not in part]
    return " ".join(kept) or what


async def _backup_without_cloudflared(session: RemoteSession, bot, problem: str) -> tuple[bool, str]:
    """cloudflared is missing or doesn't start: go on with Tailscale and offer the install beside it."""
    broken = _is_broken_cloudflared_message(problem)
    text = None
    if _tunnel_mode() == "quick":
        text = await _open_backup(
            session, bot, _NO_CLOUDFLARED_TEXT + ("doesn't start on this PC." if broken else "isn't on this PC."))
    if not text:
        await _rollback_partial_start(session)
        return False, problem
    session.watchdog_task = asyncio.create_task(_idle_watchdog(session, bot))
    try:
        await _offer_install_if_needed(bot, session.user_id, session.chat_id, problem)
    except Exception as exc:
        logger.info("[remote] could not offer the cloudflared install: %s", type(exc).__name__)
    return True, text


async def use_backup_now(user_id: int, bot) -> None:
    """Tailscale was just set up: a session that still waits for Cloudflare gets its link now."""
    session = get_for_user(user_id)
    if session is None or not session.waiting:
        return
    text = await _open_backup(session, bot, _LATE_TEXT)
    if text:
        await bot.send_message(
            chat_id=session.chat_id, text=text,
            reply_markup=session_markup(user_id, private=session.chat_id == session.user_id),
        )


def _drop_spare(session: RemoteSession) -> None:
    """Close the second way in, and stop waiting for it."""
    from pocket_desk_agent.async_utils import spawn_background_task
    from pocket_desk_agent.remote.tunnel import stop_tunnel

    task = session.link_task
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()
    proc = session.take_spare()
    if proc is not None:
        logger.info("[remote] closed the second link of user %s", session.user_id)
        spawn_background_task(stop_tunnel(proc))


def _keep_opened_link(session: RemoteSession, host: str) -> None:
    """The viewer was opened: the link it was opened with stays, the other one is closed."""
    if session.spare_proc is None:
        return
    spare = (urlsplit(session.spare_url).netloc or "").lower()
    current = (urlsplit(session.base_url).netloc or "").lower()
    if session.spare_ready and host == spare:
        session.swap_ways_in()
    elif host != current:
        return  # not one of our two addresses, so don't guess
    _drop_spare(session)
    if session.bot is not None:
        from pocket_desk_agent.async_utils import spawn_background_task

        spawn_background_task(_show_menu_button(session, session.bot))


async def _open_session(session: RemoteSession, url: str, bot, link_warning: str = "") -> str:
    """Hand the working link out: QR code, Remote button, and the text with the link."""
    session.opened(url)
    session.on_entry = lambda host: _keep_opened_link(session, host)
    viewer_url = _build_viewer_url(url, session.new_link_token())
    session.tunnel_url = viewer_url
    await _show_menu_button(session, bot)

    # The QR code goes to another device, so it gets its own one-time code.
    qr_url = _build_viewer_url(url, session.new_link_token())
    qr_png = await asyncio.to_thread(_build_qr_png, qr_url)
    if qr_png is not None:
        try:
            await bot.send_photo(
                chat_id=session.chat_id,
                photo=io.BytesIO(qr_png),
                caption="Scan to open the remote viewer on your phone.",
            )
        except Exception as exc:
            logger.debug("[remote] QR send failed: %s", exc)

    logger.info("[remote] session open for user %s on port %d (%s link)", session.user_id, session.port, session.link_mode)
    lines = [
        "Remote desktop ready.",
        "",
        f"Open: {viewer_url}",
        "",
        "- Tap to click, long-press to right-click, long-press then move to drag,",
        "  two fingers to scroll, pinch to zoom. Keys, apps, files, sound and touchpad are in the bottom bar.",
        f"- Session ends after {Config.REMOTE_IDLE_TIMEOUT_SECS // 60} min idle, with End in the viewer, or /remote stop.",
        "- The link works once; the browser that opens it keeps access. Tap New link (or send /remote) for another.",
        f"- The session also ends after {Config.REMOTE_MAX_SESSION_SECS // 3600} h in total.",
    ]
    if Config.REMOTE_MENU_BUTTON and session.chat_id == session.user_id:
        lines.append("- While it runs, the Remote button next to the message box opens it too.")
    for warning in (session.picture_problem, link_warning):
        if warning:
            lines += ["", f"⚠️ {warning}"]
    return "\n".join(lines)


async def _wait_for_link(session: RemoteSession, bot) -> None:
    """Keep the tunnel open until Cloudflare puts its address online, then send the link."""
    from pocket_desk_agent.remote import health

    url = session.waiting_url
    started = asked_twice = time.monotonic()
    fault_since: Optional[float] = None

    async def say(text: str, markup=None) -> None:
        # The user waits for this one, so a short network fault mustn't lose it.
        for _ in range(5):
            try:
                await bot.send_message(chat_id=session.chat_id, text=text, reply_markup=markup)
                return
            except Exception as exc:
                logger.warning("[remote] could not send the news about the link: %s", exc)
                await asyncio.sleep(_LINK_LOOK_SECS)

    async def hand_out(waited: str, warning: str = "") -> None:
        if session.spare_proc is not None:
            # The Tailscale link is out already and nobody opened it, so
            # Tailscale may be off on the phone: the buttons give this one now.
            session.spare_url = url
            session.swap_ways_in()
            session.restart_limits()
            await _show_menu_button(session, bot)
            link = _build_viewer_url(url, session.new_link_token())
            lines = [f"✅ Cloudflare's link is online too, after {waited}.", f"Open: {link}"]
            if warning:
                lines.append(f"⚠️ {warning}")
            lines.append("Your Tailscale link still works. The one you open first stays, and the other one is closed.")
            await say("\n\n".join(lines),
                      session_markup(session.user_id, private=session.chat_id == session.user_id))
            return
        text = await _open_session(session, url, bot, warning)
        await say(f"✅ Your link is online after {waited}.\n\n{text}",
                  session_markup(session.user_id, private=session.chat_id == session.user_id))

    async def close(text: str) -> None:
        if session.spare_proc is not None:
            logger.info("[remote] Cloudflare's link failed; the Tailscale link stays")
            _drop_spare(session)
            await say("Cloudflare's link didn't come online, so I stopped waiting for it. Your Tailscale link still works.",
                      session_markup(session.user_id, private=session.chat_id == session.user_id))
            return
        await _rollback_partial_start(session)
        await say(text, failure_markup(text))

    try:
        while not session.torn_down:
            await asyncio.sleep(_LINK_LOOK_SECS)
            now = time.monotonic()
            twice = now - asked_twice >= _LINK_SECOND_OPINION_SECS
            if twice:
                asked_twice = now
            check = await asyncio.to_thread(health.look, url, session.probe_id, second_opinion=twice)
            if session.torn_down:
                return
            if check.ok:
                logger.info("[remote] the link came online after %.0f seconds", now - started)
                await hand_out(_wait_words(now - started))
                return
            if now - started >= _LINK_WAIT_SECS:
                logger.warning("[remote] the link never came online: %s", check.status)
                await close(_gave_up_text())
                return
            if check.status in (health.NO_ADDRESS, health.DNS, health.NETWORK):
                fault_since = None  # not online yet, or the PC itself is offline for a moment
                continue
            fault_since = now if fault_since is None else fault_since
            if now - fault_since >= _LINK_FAULT_SECS:
                stop, text = _link_problem(check.status, session.link_mode, session.port, True)
                if stop:
                    await close(_failed("checking the link", text))
                else:
                    await hand_out(_wait_words(now - started), text)
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("[remote] waiting for the link failed")
        await close(_failed("checking the link", "Something went wrong while waiting for it. Send /remote again."))


async def stop_remote_session(user_id: int, bot=None, reason: str = "stopped") -> tuple[bool, str]:
    """Stop a running remote session for ``user_id``. Idempotent."""
    session = get_for_user(user_id)
    if not session:
        return False, "No active remote session."

    chat_id = session.chat_id
    try:
        await teardown(session)
    except Exception as exc:
        logger.exception("[remote] stop teardown raised")
        return False, f"Remote session ended with warnings: {exc}"

    if bot is not None and reason and chat_id:
        try:
            await bot.send_message(chat_id=chat_id, text=f"Remote session ended ({reason}).")
        except Exception:
            pass
    logger.info("[remote] session stopped for user %s (reason=%s)", user_id, reason)
    return True, "Remote session ended."


async def _idle_watchdog(session: RemoteSession, bot) -> None:
    """Tear down the session when it is idle too long or its link has died."""
    try:
        while not session.torn_down:
            await asyncio.sleep(_WATCHDOG_INTERVAL_SECS)
            if session.torn_down:
                return
            if session.spare_proc is not None and session.spare_proc.returncode is not None:
                _drop_spare(session)
            if session.spare_proc is not None and session.tunnel_proc.returncode is not None:
                await _fall_back_to_spare(session, bot)
                continue
            if session.tunnel_proc is not None and session.tunnel_proc.returncode is not None:
                logger.warning("[remote] tunnel program exited for user %s", session.user_id)
                await stop_remote_session(
                    session.user_id, bot=bot, reason="the link's program stopped on the PC; send /remote for a new link"
                )
                return
            if session.waiting or session.waits_for_spare:
                continue  # nobody may be able to open it yet, so no limit runs (_wait_for_link has its own)
            if session.idle_seconds() > Config.REMOTE_IDLE_TIMEOUT_SECS:
                logger.info("[remote] idle watchdog tearing down session for user %s", session.user_id)
                await stop_remote_session(session.user_id, bot=bot, reason="idle")
                return
            if session.age_seconds() > Config.REMOTE_MAX_SESSION_SECS:
                logger.info("[remote] max session length reached for user %s", session.user_id)
                await stop_remote_session(session.user_id, bot=bot, reason="time limit")
                return
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.debug("[remote] watchdog loop exited: %s", exc)


async def _fall_back_to_spare(session: RemoteSession, bot) -> None:
    """The link in use stopped before anyone opened it, and there is a second one."""
    ready = session.spare_ready
    logger.warning("[remote] a link stopped for user %s; the other one goes on", session.user_id)
    session.swap_ways_in()
    session.take_spare()  # already stopped
    if ready:
        await _show_menu_button(session, bot)
        text = (
            f"The first link stopped, so use this one: {_MODE_LABELS.get(session.link_mode, 'the other link')}.\n\n"
            f"Open: {_build_viewer_url(session.base_url, session.new_link_token())}"
        )
    else:
        session.waiting_url, session.base_url = session.base_url, ""
        text = "The Tailscale link stopped on the PC.\n\n" + _waiting_text(session)
    try:
        await bot.send_message(
            chat_id=session.chat_id, text=text,
            reply_markup=session_markup(session.user_id, private=session.chat_id == session.user_id),
        )
    except Exception as exc:
        logger.warning("[remote] could not send the news about the link: %s", type(exc).__name__)


async def teardown_all_sessions(bot=None) -> None:
    """Called from ``main.py`` on shutdown. Tears down every active session, and a Tailscale setup under way."""
    from pocket_desk_agent.handlers import tailscale_setup

    await tailscale_setup.shutdown()
    sessions = list(ACTIVE_SESSIONS.values())
    for session in sessions:
        try:
            if bot is not None:
                try:
                    await bot.send_message(
                        chat_id=session.chat_id,
                        text="Remote session ended (bot shutdown).",
                    )
                except Exception:
                    pass
            await teardown(session)
        except Exception as exc:
            logger.debug("[remote] shutdown teardown failed for user %s: %s", session.user_id, exc)


def _is_broken_cloudflared_message(message: str) -> bool:
    return message.startswith(_CLOUDFLARED_BROKEN_PREFIX)


async def _prompt_cloudflared_install(bot, user_id: int, chat_id: int, broken: str = "") -> None:
    """Ask the user for approval to install cloudflared (again) via winget."""
    pending_cloudflared_install[user_id] = {
        "chat_id": chat_id,
        "created_at": time.time(),
        "force": bool(broken),
    }
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Install it again" if broken else "Install cloudflared", callback_data="install_cf_yes"
                ),
                InlineKeyboardButton("Cancel", callback_data="install_cf_no"),
            ]
        ]
    )
    text = (
        f"{broken}\n\nI can install a fresh copy with winget, Windows' own installer. Go ahead?"
        if broken
        else "cloudflared is not installed on the PC. It makes the link your phone opens.\n\n"
        "I can install it with winget, Windows' own installer. Go ahead?"
    )
    text += (
        "\n\nIt normally needs nothing at the PC. If Windows asks for permission there, someone has to press Yes."
    )
    await bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard)


async def _offer_install_if_needed(bot, user_id: int, chat_id: int, message: str) -> bool:
    """Show the install buttons when a start failed because of cloudflared itself."""
    if _is_broken_cloudflared_message(message):
        await _prompt_cloudflared_install(bot, user_id, chat_id, broken=message)
        return True
    if message == _CLOUDFLARED_INSTALL_HINT:
        await _prompt_cloudflared_install(bot, user_id, chat_id)
        return True
    return False


async def send_start_result(bot, user_id: int, chat_id: int, success: bool, message: str) -> None:
    """Send how a start went, with the buttons that go with it."""
    if not success and await _offer_install_if_needed(bot, user_id, chat_id, message):
        return
    # Telegram accepts Web App buttons in private chats only.
    markup = session_markup(user_id, private=chat_id == user_id) if success else failure_markup(message)
    await bot.send_message(chat_id=chat_id, text=message, reply_markup=markup)


async def handle_install_cloudflared_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback target for the Install/Cancel inline buttons."""
    query = update.callback_query
    if not query or not query.data or not update.effective_user:
        return
    user_id = update.effective_user.id

    pending = pending_cloudflared_install.pop(user_id, None)
    if not pending:
        await query.edit_message_text("This install prompt has expired. Run /remote again.")
        return
    if time.time() - pending["created_at"] > _INSTALL_PROMPT_TTL_SECS:
        await query.edit_message_text("Install prompt expired. Run /remote again.")
        return

    chat_id = pending["chat_id"]

    if query.data == "install_cf_no":
        goes_on = get_for_user(user_id) is not None
        await query.edit_message_text(
            "Install cancelled. Your Tailscale link stays." if goes_on else "Install cancelled. Remote tunnel not started.")
        return

    from pocket_desk_agent.remote.install import winget_install_cloudflared

    await query.edit_message_text("Installing cloudflared via winget... this can take 1-2 minutes.")
    ok, detail = await winget_install_cloudflared(force=bool(pending.get("force")))
    if not ok:
        await context.bot.send_message(chat_id=chat_id, text=f"Install failed.\n\n{detail}")
        logger.info("[remote] cloudflared auto-install failed for user %s: %s", user_id, detail)
        return

    running = get_for_user(user_id)
    if running is not None and running.bound_fingerprint is not None:
        # Someone is on the PC through the Tailscale link, so leave it alone.
        await context.bot.send_message(
            chat_id=chat_id,
            text="cloudflared is installed. Your session goes on over Tailscale. For Cloudflare's link, tap Stop and send /remote.",
            reply_markup=session_markup(user_id, private=chat_id == user_id),
        )
        return
    if running is not None:
        # Nobody opened the Tailscale link, maybe because it doesn't open on that phone: start again with both.
        await _rollback_partial_start(running)
    await context.bot.send_message(
        chat_id=chat_id,
        text="cloudflared is installed. Opening the remote link...",
    )

    success, message = await start_remote_session(user_id, chat_id, context.bot)
    # Telegram accepts Web App buttons in private chats only.
    chat = getattr(query.message, "chat", None) if query.message else None
    is_private = getattr(chat, "type", "private") == "private"
    await context.bot.send_message(
        chat_id=chat_id,
        text=message,
        reply_markup=session_markup(user_id, private=is_private) if success else failure_markup(message),
    )
    if not success:
        logger.info(
            "[remote] post-install /remote start failed for user %s: %s",
            user_id,
            " ".join(message.split())[:300],
        )


async def remote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/remote`` — start a live remote-desktop session and return the URL.

    ``/remote status`` shows the session, ``/remote stop`` ends it.
    """
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    sub = (context.args[0].lower() if context.args else "")
    if sub == "setup":
        await remote_setup_command(update, context)
        return
    if sub in {"stop", "end"}:
        await stopremote_command(update, context)
        return
    if sub in {"status", "info"}:
        await remoteinfo_command(update, context)
        return

    if not Config.REMOTE_ENABLED:
        await update.message.reply_text(
            "Remote desktop feature is disabled (REMOTE_ENABLED=false in config)."
        )
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if _needs_cloudflared_install() and not await _backup_ready():
        await _prompt_cloudflared_install(context.bot, user_id, chat_id)
        return

    wait_hint = "this usually takes 10-30 seconds" if _tunnel_mode() == "quick" else "a few seconds"
    progress = await update.message.reply_text(f"Opening remote tunnel... {wait_hint}.")

    success, message = await start_remote_session(user_id, chat_id, context.bot)
    if not success and await _offer_install_if_needed(context.bot, user_id, chat_id, message):
        try:
            await progress.delete()
        except Exception:
            pass
        return
    markup = session_markup(user_id, private=update.effective_chat.type == "private") if success else failure_markup(message)
    try:
        # Edit the "Opening..." message into the result instead of adding one.
        await progress.edit_text(message, reply_markup=markup)
    except Exception:
        await update.message.reply_text(message, reply_markup=markup)
    if not success:
        logger.info("[remote] /remote start failed for user %s: %s", user_id, " ".join(message.split())[:300])


_MODE_LABELS = {
    "quick": "quick link (a new address each time)",
    "cloudflare": "your Cloudflare tunnel",
    "tailscale": "Tailscale Funnel",
    "tailscale-private": "Tailscale, your devices only",
}


def status_text(user_id: int) -> Optional[str]:
    """The session's status for the chat, or None when none runs.

    It never repeats an earlier link: those work once and may be used up,
    so the buttons under it hand out a fresh one.
    """
    status = sanitized_status(user_id)
    if not status.get("active"):
        return None
    session = get_for_user(user_id)
    if session and session.waiting:
        return _waiting_text(session)
    started_at = status.get("started_at")
    started_text = "unknown"
    if isinstance(started_at, int) and started_at > 0:
        started_text = dt.datetime.fromtimestamp(started_at).strftime("%Y-%m-%d %H:%M:%S")
    viewing = any(not getattr(ws, "closed", False) for ws in (session.active_ws if session else ()))
    lines = [
        "Remote session status:",
        "",
        f"Address: {(session.base_url or redact_viewer_url(session.tunnel_url)) if session else 'unknown'}",
        f"Link: {_MODE_LABELS.get((session.link_mode if session else '') or _tunnel_mode(), 'quick link')}",
        *_spare_lines(session),
        f"Viewer open: {'yes' if viewing else 'no'}",
        f"Idle: {status.get('idle_seconds', 0)}s",
        f"FPS: {status.get('fps', 'unknown')}",
        f"Quality: {status.get('quality', 'unknown')}",
        f"Max width: {status.get('max_width', 'unknown')}",
        f"Started: {started_text}",
        "",
        "Each link works once, so use Open or New link below. /remote stop ends the session.",
    ]
    return "\n".join(lines)


def _spare_lines(session: Optional[RemoteSession]) -> list[str]:
    if session is None or session.spare_proc is None:
        return []
    name = _MODE_LABELS.get(session.spare_mode, "a second link")
    return [f"Also open: {name}" if session.spare_ready else f"Still waiting for: {name}"]


async def remoteinfo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/remote status`` - show status for the caller's remote session."""
    if not update.message or not update.effective_user:
        return
    user_id = update.effective_user.id
    text = status_text(user_id)
    if text is None:
        await update.message.reply_text(
            "No active remote session.\n\nUse /remote to start one.",
            reply_markup=session_markup(user_id),
        )
        return
    private = getattr(getattr(update, "effective_chat", None), "type", "private") == "private"
    await update.message.reply_text(text, reply_markup=session_markup(user_id, private=private))


async def stopremote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/stopremote`` — stop the caller's live remote-desktop session."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    success, message = await stop_remote_session(user_id, bot=context.bot, reason="stopped")
    await update.message.reply_text(message)


# ── Which link the phone uses (/remote setup) ───────────────────────────
_SETUP_HELP = {
    "quick": (
        "Quick link (the default): a new trycloudflare.com address each time. "
        "No account needed; it takes a few seconds longer to open, and at times it comes online late.\n\n"
        "Set up Tailscale once, and I use it by myself when this link is late or fails."
    ),
    "cloudflare": (
        "Your Cloudflare tunnel: a fixed address on your own domain that opens faster. "
        "It needs a free Cloudflare account and a domain on it.\n"
        "1. In the Cloudflare dashboard open Zero Trust > Networks > Tunnels and create a tunnel (Cloudflared).\n"
        "2. Copy the token from the install command it shows (the long text starting with eyJ).\n"
        "3. Add a public hostname, for example remote.yourdomain.com, with service http://localhost:{port}.\n"
        "4. Here, tap Paste token and Set address."
    ),
    "tailscale": (
        "Tailscale Funnel: a fixed *.ts.net address anyone with a link can reach (the links still work once). "
        "Tap Set up Tailscale below; the first time, Tailscale may also ask you to turn on Funnel."
    ),
    "tailscale-private": (
        "Tailscale, your devices only: a fixed *.ts.net address that works only on phones signed in to "
        "the same Tailscale account with the Tailscale app on. Tap Set up Tailscale below."
    ),
}


def _setup_text(note: str = "") -> str:
    from pocket_desk_agent.remote.tunnel import local_port_for_mode, tunnel_mode

    mode = tunnel_mode()
    lines = ["🔗 Remote link", "", f"Now using: {_MODE_LABELS.get(mode, mode)}", ""]
    lines.append(_SETUP_HELP[mode].format(port=local_port_for_mode() or 8765))
    if mode == "cloudflare":
        lines += [
            "",
            "Token: " + ("saved" if Config.CLOUDFLARE_TUNNEL_TOKEN else "not saved yet"),
            "Address: " + (Config.REMOTE_PUBLIC_URL or "not set yet"),
        ]
    if note:
        lines = [note, ""] + lines
    return "\n".join(lines)


def _setup_markup():
    from pocket_desk_agent.remote.tunnel import tunnel_mode

    mode = tunnel_mode()

    def choice(label: str, key: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(("• " if key == mode else "") + label, callback_data=f"{REMOTE_PREFIX}:mode:{key}")

    rows = [
        [choice("⚡ Quick link", "quick"), choice("☁️ My Cloudflare", "cloudflare")],
        [choice("🌐 Tailscale Funnel", "tailscale"), choice("🔒 Tailscale private", "tailscale-private")],
    ]
    if mode == "cloudflare":
        rows.append([
            InlineKeyboardButton("🔑 Paste token", callback_data=f"{REMOTE_PREFIX}:cftoken"),
            InlineKeyboardButton("🌍 Set address", callback_data=f"{REMOTE_PREFIX}:cfurl"),
        ])
    else:
        rows.append([_tailscale_button()])
    from pocket_desk_agent.handlers.unlock_setup import setup_row

    return InlineKeyboardMarkup(rows + setup_row())


# Two quick taps save from two threads, and each writes the whole file.
_save_lock = threading.Lock()


def _save_remote_setting(key: str, env_name: str, value: str) -> None:
    from pocket_desk_agent import configure

    with _save_lock:
        configure.ensure_app_dir()
        path = configure.config_path()
        parser = configure.read_ini(path)
        if not parser.has_section("remote"):
            parser["remote"] = {}
        parser["remote"][key] = value
        configure.write_config_file(path, parser)
        configure.set_saved_env(**{env_name: value})
        Config.load()


def _save_tunnel_token(token: str) -> None:
    from pocket_desk_agent import configure

    configure.ensure_app_dir()
    path = configure.credentials_path()
    parser = configure.read_ini(path)
    if not parser.has_section("default"):
        parser["default"] = {}
    parser["default"]["cloudflare_tunnel_token"] = token
    configure.write_credentials(path, parser)
    configure.set_saved_env(PDAGENT_CLOUDFLARE_TUNNEL_TOKEN=token)
    Config.load()


_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{60,}")


def extract_tunnel_token(text: str) -> Optional[str]:
    """The tunnel token from what was pasted: the token alone, or the whole
    ``cloudflared service install <token>`` command the dashboard shows."""
    found = _TOKEN_RE.findall(text or "")
    return found[-1] if found else None


def normalize_public_url(text: str) -> Optional[str]:
    """``https://host`` from what was typed (a bare host name is fine), or None."""
    raw = (text or "").strip().rstrip("/")
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = parts.hostname or ""
    if parts.scheme != "https" or "." not in host or parts.path not in ("", "/") or parts.query or parts.username:
        return None
    import re

    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    port = f":{parts.port}" if parts.port else ""
    return f"https://{host}{port}"


async def _delete_message(context, chat_id: int, message_id: int) -> None:
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def remote_setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/remote setup`` - choose the quick link or your own fixed address.

    ``/remote setup token <token>`` saves a Cloudflare tunnel token (the
    message is deleted first) and ``/remote setup address <host>`` its address.
    """
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    args = list(context.args or [])[1:]
    what = args[0].lower() if args else ""
    if what == "token":
        await _delete_message(context, update.effective_chat.id, update.message.message_id)
        token = extract_tunnel_token(" ".join(args[1:]))
        if not token:
            await update.message.reply_text(
                "That doesn't look like a tunnel token (a long text starting with eyJ). Nothing was saved.",
                reply_markup=_setup_markup(),
            )
            return
        await asyncio.to_thread(_save_tunnel_token, token)
        await update.message.reply_text(
            _setup_text("✅ Token saved. I deleted your message so it doesn't stay in the chat."),
            reply_markup=_setup_markup(),
        )
        return
    if what in {"address", "url"}:
        url = normalize_public_url(" ".join(args[1:]))
        if not url:
            await update.message.reply_text(
                "That isn't an address I can use. Send it like remote.yourdomain.com.",
                reply_markup=_setup_markup(),
            )
            return
        await asyncio.to_thread(_save_remote_setting, "public_url", "REMOTE_PUBLIC_URL", url)
        await update.message.reply_text(_setup_text(f"✅ Address set to {url}."), reply_markup=_setup_markup())
        return
    await update.message.reply_text(_setup_text(), reply_markup=_setup_markup())


# ── Buttons ─────────────────────────────────────────────────────────────
def is_remote_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(REMOTE_PREFIX + ":")


async def handle_remote_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle an ``rmt:`` button. Returns True when it was one."""
    query = update.callback_query
    if not query or not is_remote_callback(query.data) or not update.effective_user:
        return False
    user_id = update.effective_user.id
    message = query.message
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None) or user_id
    private = getattr(chat, "type", "private") == "private"
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    async def send(text: str, markup=None) -> None:
        await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)

    if action == "start":
        if not Config.REMOTE_ENABLED:
            await send("Remote desktop is turned off (REMOTE_ENABLED=false in config).")
            return True
        await send("Opening remote tunnel... this can take a few seconds.")
        success, text = await start_remote_session(user_id, chat_id, context.bot)
        if not success and await _offer_install_if_needed(context.bot, user_id, chat_id, text):
            return True
        await send(text, session_markup(user_id, private=private) if success else failure_markup(text))
        return True

    if action == "setup":
        await send(_setup_text(), _setup_markup())
        return True

    if action in {"new", "status", "stop"}:
        session = get_for_user(user_id)
        if session is None:
            await send("No remote session is running.", session_markup(user_id))
            return True
        if action == "new" and session.waiting:
            await send(_waiting_text(session), session_markup(user_id, private=private))
        elif action == "new":
            session.new_link_token()
            session.tunnel_url = _build_viewer_url(
                session.base_url or redact_viewer_url(session.tunnel_url), session.link_token
            )
            await send(
                f"New link (works once):\n{session.tunnel_url}",
                session_markup(user_id, private=private),
            )
        elif action == "status":
            await send(status_text(user_id) or "No remote session is running.", session_markup(user_id, private=private))
        else:
            ok, text = await stop_remote_session(user_id, bot=None, reason="stopped")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            await send(text)
        return True

    if action == "ts":
        from pocket_desk_agent.handlers import tailscale_setup

        await tailscale_setup.handle(
            ":".join(parts[2:]) or "show", user_id=user_id, chat_id=chat_id, private=private, bot=context.bot)
        return True

    if action == "pin":
        from pocket_desk_agent.handlers import unlock_setup

        await unlock_setup.handle(parts[2] if len(parts) > 2 else "show", chat_id=chat_id, bot=context.bot)
        return True

    if action == "mode" and len(parts) == 3:
        from pocket_desk_agent.config import REMOTE_TUNNEL_MODES

        mode = parts[2]
        if mode not in REMOTE_TUNNEL_MODES:
            return True
        await asyncio.to_thread(_save_remote_setting, "tunnel", "REMOTE_TUNNEL", mode)
        note = f"✅ Using {_MODE_LABELS[mode]} from the next session."
        running = get_for_user(user_id)
        if running and running.waiting:
            note += " Send /remote to switch to it now, or keep waiting for the link that isn't online yet."
        elif running:
            note += " The one running now keeps its address until it ends."
        try:
            await query.edit_message_text(_setup_text(note), reply_markup=_setup_markup())
        except Exception:
            await send(_setup_text(note), _setup_markup())
        return True

    if action == "cftoken":
        from pocket_desk_agent.handlers.menu import ask_for_input

        await ask_for_input(
            context, chat_id, user_id, "remote",
            "Paste your Cloudflare tunnel token (I'll delete your message after saving it)",
            prefix_args=("setup", "token"),
        )
        return True
    if action == "cfurl":
        from pocket_desk_agent.handlers.menu import ask_for_input

        await ask_for_input(
            context, chat_id, user_id, "remote",
            "Send the address you gave the tunnel, like remote.yourdomain.com",
            prefix_args=("setup", "address"),
        )
        return True
    return True
