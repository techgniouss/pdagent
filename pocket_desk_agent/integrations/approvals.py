"""Approve / Decline buttons in Telegram for agent approval requests.

Two ways to use it:

* ``await ask(...)`` — for agents that wait for an answer (Codex app-server,
  the Claude Agent SDK). Returns the chosen option key, or ``None`` when the
  request expired without an answer (callers treat that as a decline).
* ``await offer(...)`` — for prompts found on screen by a watcher, which
  can't block. The tap runs ``on_choice(key)`` later and its return text is
  shown on the message.

A tap is only accepted from the user the request was sent to, once. The
message is edited to show the choice, so the chat keeps a record.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

APPROVAL_PREFIX = "apv"
DEFAULT_TIMEOUT_SECS = 15 * 60
_SUMMARY_LIMIT = 1500

APPROVE = "accept"
DECLINE = "decline"
DEFAULT_OPTIONS: tuple[tuple[str, str], ...] = ((APPROVE, "✅ Approve"), (DECLINE, "❌ Decline"))

OnChoice = Callable[[str], Awaitable[str]]


@dataclass
class _Pending:
    user_id: int
    chat_id: int
    header: str
    options: dict[str, str]
    expires_at: float
    future: Optional["asyncio.Future[Optional[str]]"] = None
    on_choice: Optional[OnChoice] = None
    message_id: Optional[int] = None


_pending: dict[str, _Pending] = {}


def is_approval_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(APPROVAL_PREFIX + ":")


def pending_count() -> int:
    return len(_pending)


def _clip(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _header(app: str, summary: str) -> str:
    return f"🔐 {app} is asking for approval\n\n{_clip(summary)}"


def _markup(request_id: str, options: dict[str, str]) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(label, callback_data=f"{APPROVAL_PREFIX}:{request_id}:{key}")
        for key, label in options.items()
    ]
    return InlineKeyboardMarkup([row])


async def _send(bot, pending: _Pending, request_id: str) -> None:
    message = await bot.send_message(
        chat_id=pending.chat_id,
        text=pending.header,
        reply_markup=_markup(request_id, pending.options),
    )
    pending.message_id = getattr(message, "message_id", None)


async def _edit(bot, pending: _Pending, footer: str) -> None:
    if pending.message_id is None:
        return
    try:
        await bot.edit_message_text(
            chat_id=pending.chat_id,
            message_id=pending.message_id,
            text=f"{pending.header}\n\n{footer}",
        )
    except Exception as exc:  # message deleted, too old, unchanged…
        logger.debug("Could not edit approval message: %s", exc)


def _validate_options(options: Sequence[tuple[str, str]]) -> dict[str, str]:
    result = {}
    for key, label in options:
        if not key or ":" in key or len(key) > 24:
            raise ValueError(f"Bad approval option key: {key!r}")
        result[key] = label
    if not result:
        raise ValueError("An approval needs at least one option")
    return result


async def ask(
    bot,
    *,
    user_id: int,
    chat_id: int,
    app: str,
    summary: str,
    options: Sequence[tuple[str, str]] = DEFAULT_OPTIONS,
    timeout: float = DEFAULT_TIMEOUT_SECS,
) -> Optional[str]:
    """Send Approve/Decline buttons and wait for the tap.

    Returns the chosen option key, or ``None`` when nobody answered in time.
    Callers treat ``None`` as a decline.
    """
    request_id = secrets.token_urlsafe(6)
    loop = asyncio.get_running_loop()
    pending = _Pending(
        user_id=user_id,
        chat_id=chat_id,
        header=_header(app, summary),
        options=_validate_options(options),
        expires_at=time.time() + timeout,
        future=loop.create_future(),
    )
    _pending[request_id] = pending
    try:
        await _send(bot, pending, request_id)
        return await asyncio.wait_for(asyncio.shield(pending.future), timeout)
    except asyncio.TimeoutError:
        await _edit(bot, pending, "⌛ No answer in time, so it was declined.")
        return None
    finally:
        _pending.pop(request_id, None)


async def offer(
    bot,
    *,
    user_id: int,
    chat_id: int,
    app: str,
    summary: str,
    on_choice: OnChoice,
    options: Sequence[tuple[str, str]] = DEFAULT_OPTIONS,
    ttl: float = DEFAULT_TIMEOUT_SECS,
) -> str:
    """Send buttons that run ``on_choice(key)`` when tapped. Returns the request id."""
    request_id = secrets.token_urlsafe(6)
    pending = _Pending(
        user_id=user_id,
        chat_id=chat_id,
        header=_header(app, summary),
        options=_validate_options(options),
        expires_at=time.time() + ttl,
        on_choice=on_choice,
    )
    _pending[request_id] = pending
    try:
        await _send(bot, pending, request_id)
    except Exception:
        _pending.pop(request_id, None)
        raise
    return request_id


def withdraw(request_id: str, bot=None, note: str = "") -> None:
    """Drop an offer that no longer applies (e.g. the prompt went away)."""
    pending = _pending.pop(request_id, None)
    if pending and pending.future and not pending.future.done():
        pending.future.set_result(None)
    if pending and bot is not None and note:
        asyncio.get_running_loop().create_task(_edit(bot, pending, note))


def is_open(request_id: str) -> bool:
    pending = _pending.get(request_id)
    return bool(pending) and pending.expires_at > time.time()


async def handle_approval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_approval_callback(query.data):
        return False
    parts = query.data.split(":")
    if len(parts) != 3:
        return True
    _, request_id, key = parts
    pending = _pending.get(request_id)
    user = update.effective_user
    if pending is None or pending.expires_at < time.time():
        _pending.pop(request_id, None)
        try:
            await query.edit_message_text((query.message.text or "") + "\n\n⌛ This request is no longer open.")
        except Exception:
            pass
        return True
    if user is None or user.id != pending.user_id or key not in pending.options:
        return True
    # One answer per request: remove it before acting so a double tap does nothing.
    _pending.pop(request_id, None)
    label = pending.options[key]
    if pending.future is not None:
        if not pending.future.done():
            pending.future.set_result(key)
        await _edit(context.bot, pending, f"You chose: {label}")
        return True
    result = ""
    if pending.on_choice is not None:
        try:
            result = await pending.on_choice(key)
        except Exception as exc:
            logger.exception("Approval action failed")
            result = f"Could not do that: {exc}"
    await _edit(context.bot, pending, f"You chose: {label}" + (f"\n{result}" if result else ""))
    return True
