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
  stop, and ``/remote setup`` (which link the phone uses).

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

_WATCHDOG_INTERVAL_SECS = 30
_CLOUDFLARED_INSTALL_HINT = (
    "cloudflared is required for the remote tunnel.\n\n"
    "Install it once with:\n"
    "`winget install Cloudflare.cloudflared`\n\n"
    "Or download from https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/\n"
    "and set `CLOUDFLARED_PATH` in `~/.pdagent/config` to the binary path.\n\n"
    "See docs/REMOTE.md for details."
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


def _build_viewer_url(tunnel_url: str, token: str) -> str:
    """Return ``tunnel_url`` with the required ``t=<token>`` query parameter."""
    parts = urlsplit(tunnel_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["t"] = token
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _extract_link_token(url: str) -> str:
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True)).get("t", "")


REMOTE_PREFIX = "rmt"


def session_markup(user_id: int, private: bool = True):
    """Buttons under a remote message: open, new link, status, stop.

    "Open inside Telegram" is a Web App button (a Mini App): it works in
    private chats with any bot and needs no BotFather setup or Telegram
    Premium. It gets its own one-time link code.
    """
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

    session = get_for_user(user_id)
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

    async def _put_back() -> None:
        await bot.set_chat_menu_button(chat_id=session.chat_id, menu_button=MenuButtonDefault())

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
        "url": redact_viewer_url(session.tunnel_url),
        "idle_seconds": int(session.idle_seconds()),
        "fps": session.fps,
        "quality": session.quality,
        "max_width": session.max_width,
        "started_at": int(session.started_at),
    }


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
        if _session_is_healthy(existing):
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
        logger.info("[remote] existing session for user %s is stale; recycling", user_id)
        await _rollback_partial_start(existing)

    try:
        from pocket_desk_agent.remote import tunnel as _tunnel_mod
        from pocket_desk_agent.remote import web_server as _web_server_mod
    except ImportError as exc:
        logger.warning("[remote] missing dependency: %s", exc)
        return (
            False,
            "Remote feature is missing a required Python package. "
            "Run `pip install --upgrade pocket-desk-agent` and try again.",
        )

    mode = _tunnel_mod.tunnel_mode()
    try:
        if mode in ("quick", "cloudflare"):
            _tunnel_mod.resolve_binary()
        else:
            _tunnel_mod.resolve_tailscale()
    except _tunnel_mod.CloudflaredMissingError:
        return False, _CLOUDFLARED_INSTALL_HINT
    except _tunnel_mod.TunnelSetupError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[remote] tunnel preflight failed")
        return False, f"Could not find the tunnel program: {exc}"

    fixed_port = _tunnel_mod.local_port_for_mode()
    try:
        port = fixed_port or _pick_free_port()
    except OSError as exc:
        logger.exception("[remote] port allocation failed")
        return False, f"Could not allocate a local port: {exc}. Check firewall/AV."

    session = RemoteSession.create(
        user_id=user_id,
        chat_id=chat_id,
        port=port,
        fps=Config.REMOTE_DEFAULT_FPS,
        quality=Config.REMOTE_JPEG_QUALITY,
        max_width=Config.REMOTE_MAX_WIDTH,
    )

    try:
        try:
            runner, site = await _web_server_mod.start(session, Config.REMOTE_BIND_HOST)
        except OSError as exc:
            logger.exception("[remote] aiohttp server failed to start")
            await _rollback_partial_start(session)
            if fixed_port:
                return False, (
                    f"Port {port} on this PC is taken by another program, so the remote viewer can't use it. "
                    "Close that program, or set another port in the [remote] part of the config file "
                    "(and point your tunnel at it)."
                )
            return False, f"Remote server failed to start: {exc}"
        except Exception as exc:
            logger.exception("[remote] aiohttp server failed to start")
            await _rollback_partial_start(session)
            return False, f"Remote server failed to start: {exc}"
        session.server_runner = runner
        session.server_site = site
        session.bot = bot

        try:
            proc, url = await _tunnel_mod.start_tunnel(port)
        except _tunnel_mod.CloudflaredMissingError:
            await _rollback_partial_start(session)
            return False, _CLOUDFLARED_INSTALL_HINT
        except _tunnel_mod.TunnelSetupError as exc:
            await _rollback_partial_start(session)
            return False, str(exc)
        except asyncio.TimeoutError:
            await _rollback_partial_start(session)
            return False, "Tunnel did not open in time. Retry or check your outbound network access."
        except Exception as exc:
            logger.exception("[remote] cloudflared failed")
            await _rollback_partial_start(session)
            return False, f"Tunnel process failed: {exc}"

        session.tunnel_proc = proc
        session.base_url = url
        viewer_url = _build_viewer_url(url, session.link_token)
        session.tunnel_url = viewer_url

        session.watchdog_task = asyncio.create_task(_idle_watchdog(session, bot))
        await _show_menu_button(session, bot)

        # The QR code goes to another device, so it gets its own one-time code.
        qr_url = _build_viewer_url(url, session.new_link_token())
        qr_png = await asyncio.to_thread(_build_qr_png, qr_url)
        if qr_png is not None:
            try:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=io.BytesIO(qr_png),
                    caption="Scan to open the remote viewer on your phone.",
                )
            except Exception as exc:
                logger.debug("[remote] QR send failed: %s", exc)

        logger.info("[remote] session started for user %s on port %d (%s link)", user_id, port, mode)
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
        if Config.REMOTE_MENU_BUTTON and chat_id == user_id:
            lines.append("- While it runs, the Remote button next to the message box opens it too.")
        if mode == "quick":
            lines.append("- If the page does not open instantly, wait 2-3 seconds and refresh once.")
        return True, "\n".join(lines)
    except Exception as exc:
        logger.exception("[remote] unexpected start failure")
        await _rollback_partial_start(session)
        return False, f"Failed to start remote session: {exc}. Everything cleaned up."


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
    """Tear down the session when it has been idle longer than the limit."""
    try:
        while not session.torn_down:
            await asyncio.sleep(_WATCHDOG_INTERVAL_SECS)
            if session.torn_down:
                return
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


async def teardown_all_sessions(bot=None) -> None:
    """Called from ``main.py`` on shutdown. Tears down every active session."""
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


async def _prompt_cloudflared_install(update: Update, user_id: int, chat_id: int) -> None:
    """Ask the user for approval to auto-install cloudflared via winget."""
    pending_cloudflared_install[user_id] = {
        "chat_id": chat_id,
        "created_at": time.time(),
    }
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Install cloudflared", callback_data="install_cf_yes"),
                InlineKeyboardButton("Cancel", callback_data="install_cf_no"),
            ]
        ]
    )
    text = (
        "cloudflared is not installed - the remote tunnel needs it.\n\n"
        "I can install it for you by running:\n"
        "`winget install Cloudflare.cloudflared`\n\n"
        "Windows may show a UAC prompt on your PC. Proceed?"
    )
    try:
        await update.message.reply_text(text, parse_mode="Markdown", reply_markup=keyboard)
    except Exception:
        await update.message.reply_text(text, reply_markup=keyboard)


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
        await query.edit_message_text("Install cancelled. Remote tunnel not started.")
        return

    from pocket_desk_agent.remote.install import winget_install_cloudflared

    await query.edit_message_text("Installing cloudflared via winget... this can take 1-2 minutes.")
    ok, detail = await winget_install_cloudflared()
    if not ok:
        await context.bot.send_message(chat_id=chat_id, text=f"Install failed.\n\n{detail}")
        logger.info("[remote] cloudflared auto-install failed for user %s: %s", user_id, detail)
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"cloudflared installed at: {detail}\nStarting remote tunnel...",
    )

    success, message = await start_remote_session(user_id, chat_id, context.bot)
    # Telegram accepts Web App buttons in private chats only.
    chat = getattr(query.message, "chat", None) if query.message else None
    is_private = getattr(chat, "type", "private") == "private"
    await context.bot.send_message(
        chat_id=chat_id,
        text=message,
        reply_markup=session_markup(user_id, private=is_private) if success else None,
    )
    if not success:
        logger.info(
            "[remote] post-install /remote start failed for user %s: %s",
            user_id,
            message.splitlines()[0],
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

    from pocket_desk_agent.remote import tunnel as _tunnel_mod

    try:
        if _tunnel_mod.tunnel_mode() in ("quick", "cloudflare"):
            _tunnel_mod.resolve_binary()
    except _tunnel_mod.CloudflaredMissingError:
        if _hydrate_cloudflared_path_from_installs():
            logger.info("[remote] recovered cloudflared path from local install")
        else:
            await _prompt_cloudflared_install(update, user_id, chat_id)
            return
    except Exception as exc:
        # Older environments may not raise CloudflaredMissingError consistently.
        if _is_missing_cloudflared_message(str(exc)) and _hydrate_cloudflared_path_from_installs():
            logger.info("[remote] recovered cloudflared path after preflight error")
        elif _is_missing_cloudflared_message(str(exc)):
            await _prompt_cloudflared_install(update, user_id, chat_id)
            return
        else:
            # Non-missing errors fall through to start_remote_session's own handling.
            logger.debug("[remote] preflight resolve_binary raised non-missing error: %s", exc)
    # Re-validate if we populated Config.CLOUDFLARED_PATH from local install.
    try:
        if _tunnel_mod.tunnel_mode() in ("quick", "cloudflare"):
            _tunnel_mod.resolve_binary()
    except _tunnel_mod.CloudflaredMissingError:
        await _prompt_cloudflared_install(update, user_id, chat_id)
        return
    except Exception as exc:
        logger.debug("[remote] preflight re-validation raised: %s", exc)

    wait_hint = "this usually takes 5-10 seconds" if _tunnel_mod.tunnel_mode() == "quick" else "a few seconds"
    progress = await update.message.reply_text(f"Opening remote tunnel... {wait_hint}.")

    success, message = await start_remote_session(user_id, chat_id, context.bot)
    if not success and _is_missing_cloudflared_message(message):
        await _prompt_cloudflared_install(update, user_id, chat_id)
        return
    markup = session_markup(user_id, private=update.effective_chat.type == "private") if success else None
    try:
        # Edit the "Opening..." message into the result instead of adding one.
        await progress.edit_text(message, reply_markup=markup)
    except Exception:
        await update.message.reply_text(message, reply_markup=markup)
    if not success:
        logger.info("[remote] /remote start failed for user %s: %s", user_id, message.splitlines()[0])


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
    started_at = status.get("started_at")
    started_text = "unknown"
    if isinstance(started_at, int) and started_at > 0:
        started_text = dt.datetime.fromtimestamp(started_at).strftime("%Y-%m-%d %H:%M:%S")
    from pocket_desk_agent.remote.tunnel import tunnel_mode

    viewing = any(not getattr(ws, "closed", False) for ws in (session.active_ws if session else ()))
    lines = [
        "Remote session status:",
        "",
        f"Address: {(session.base_url or redact_viewer_url(session.tunnel_url)) if session else 'unknown'}",
        f"Link: {_MODE_LABELS.get(tunnel_mode(), 'quick link')}",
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
        "No account needed; it takes a few seconds longer to open."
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
        "Install Tailscale on the PC and sign in; the first time, Tailscale may ask you to turn on Funnel."
    ),
    "tailscale-private": (
        "Tailscale, your devices only: a fixed *.ts.net address that works only on phones signed in to "
        "the same Tailscale account with the Tailscale app on. Install Tailscale on the PC and sign in."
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
    return InlineKeyboardMarkup(rows)


def _save_remote_setting(key: str, env_name: str, value: str) -> None:
    import configparser
    import os

    from pocket_desk_agent import configure

    configure.ensure_app_dir()
    path = configure.config_path()
    parser = configparser.ConfigParser(interpolation=None)
    if path.exists():
        parser.read(path, encoding="utf-8")
    if not parser.has_section("remote"):
        parser["remote"] = {}
    parser["remote"][key] = value
    configure.write_config_file(path, parser)
    os.environ[env_name] = value
    Config.load()


def _save_tunnel_token(token: str) -> None:
    import os

    from pocket_desk_agent import configure
    from pocket_desk_agent.ai_providers import _read, _write_credentials

    configure.ensure_app_dir()
    path = configure.credentials_path()
    parser = _read(path)
    if not parser.has_section("default"):
        parser["default"] = {}
    parser["default"]["cloudflare_tunnel_token"] = token
    _write_credentials(path, parser)
    os.environ["PDAGENT_CLOUDFLARE_TUNNEL_TOKEN"] = token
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
        await send(text, session_markup(user_id, private=private) if success else None)
        return True

    if action in {"new", "status", "stop"}:
        session = get_for_user(user_id)
        if session is None:
            await send("No remote session is running.", session_markup(user_id))
            return True
        if action == "new":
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

    if action == "mode" and len(parts) == 3:
        from pocket_desk_agent.config import REMOTE_TUNNEL_MODES

        mode = parts[2]
        if mode not in REMOTE_TUNNEL_MODES:
            return True
        await asyncio.to_thread(_save_remote_setting, "tunnel", "REMOTE_TUNNEL", mode)
        note = f"✅ Using {_MODE_LABELS[mode]} from the next session."
        if get_for_user(user_id):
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
