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

Requests can be tagged with a ``group`` (one agent turn, say) and withdrawn
together when that turn ends, so no button is left that would answer nothing.
Requests that expire, and all open requests when the bot stops, are edited to
say so.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.async_utils import spawn_background_task, split_message

logger = logging.getLogger(__name__)

APPROVAL_PREFIX = "apv"


def _timeout_from_env() -> int:
    """APPROVAL_TIMEOUT_MINUTES (default 15, 1 to 720): how long a request waits."""
    try:
        minutes = int(os.getenv("APPROVAL_TIMEOUT_MINUTES", "15"))
    except ValueError:
        minutes = 15
    return max(1, min(720, minutes)) * 60


def turn_timeout(work_secs: float) -> float:
    """How long one agent turn may take: its work, plus one full wait for a tap."""
    return work_secs + _timeout_from_env()


_SUMMARY_LIMIT = 3400
_FULL_TEXT_LIMIT = 20000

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
    group: Optional[str] = None
    # Set when the request is too long for one message.
    full_text: str = ""


_pending: dict[str, _Pending] = {}
_background: set["asyncio.Task[None]"] = set()
# Requests that were answered lately: a double tap must not change their message.
_answered: deque[str] = deque(maxlen=200)


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def is_approval_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(APPROVAL_PREFIX + ":")


def pending_count() -> int:
    return len(_pending)


def _clip(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…\n\n✂️ This is only the start. Read all of it in the messages above before you approve."


def _full_text(summary: str) -> str:
    """The whole request when the message with the buttons can't hold it."""
    text = (summary or "").strip()
    if len(text) <= _SUMMARY_LIMIT:
        return ""
    if len(text) > _FULL_TEXT_LIMIT:
        text = text[:_FULL_TEXT_LIMIT] + f"\n\n✂️ {len(text) - _FULL_TEXT_LIMIT} more characters aren't shown."
    return text


def _header(app: str, summary: str) -> str:
    return f"🔐 {app} is asking for approval\n\n{_clip(summary)}"


def _markup(request_id: str, options: dict[str, str]) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(label, callback_data=f"{APPROVAL_PREFIX}:{request_id}:{key}")
        for key, label in options.items()
    ]
    return InlineKeyboardMarkup([row])


async def _send(bot, pending: _Pending, request_id: str) -> None:
    if pending.full_text:
        for chunk in split_message(pending.full_text):
            await bot.send_message(chat_id=pending.chat_id, text=chunk)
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


def _sweep_expired(bot) -> None:
    """Mark offers nobody answered in time, so their buttons stop looking live."""
    now = time.time()
    for request_id, pending in list(_pending.items()):
        if pending.future is None and pending.expires_at < now:
            _pending.pop(request_id, None)
            _spawn(_edit(bot, pending, "⌛ No answer in time, so nothing was done."))


async def ask(
    bot,
    *,
    user_id: int,
    chat_id: int,
    app: str,
    summary: str,
    options: Sequence[tuple[str, str]] = DEFAULT_OPTIONS,
    timeout: Optional[float] = None,
    group: Optional[str] = None,
) -> Optional[str]:
    """Send Approve/Decline buttons and wait for the tap.

    Returns the chosen option key, or ``None`` when nobody answered in time.
    Callers treat ``None`` as a decline.
    """
    if timeout is None:
        timeout = _timeout_from_env()  # read each time: /settings can change it
    _sweep_expired(bot)
    request_id = secrets.token_urlsafe(6)
    loop = asyncio.get_running_loop()
    pending = _Pending(
        user_id=user_id,
        chat_id=chat_id,
        header=_header(app, summary),
        options=_validate_options(options),
        expires_at=time.time() + timeout,
        future=loop.create_future(),
        group=group,
        full_text=_full_text(summary),
    )
    _pending[request_id] = pending
    try:
        await _send(bot, pending, request_id)
        return await asyncio.wait_for(asyncio.shield(pending.future), timeout)
    except asyncio.TimeoutError:
        if _pending.get(request_id) is pending:
            await _edit(bot, pending, "⌛ No answer in time, so it was declined.")
        return None
    except asyncio.CancelledError:
        # The agent was stopped while it waited: don't leave live buttons.
        if _pending.get(request_id) is pending:
            _spawn(_edit(bot, pending, "⏹ Stopped before an answer, so nothing was done."))
        raise
    except Exception:
        # Couldn't send the buttons (no network, chat blocked…): never approve.
        logger.warning("Approval request could not be sent; treating it as declined", exc_info=True)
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
    ttl: Optional[float] = None,
    group: Optional[str] = None,
) -> str:
    """Send buttons that run ``on_choice(key)`` when tapped. Returns the request id."""
    if ttl is None:
        ttl = _timeout_from_env()
    _sweep_expired(bot)
    request_id = secrets.token_urlsafe(6)
    pending = _Pending(
        user_id=user_id,
        chat_id=chat_id,
        header=_header(app, summary),
        options=_validate_options(options),
        expires_at=time.time() + ttl,
        on_choice=on_choice,
        group=group,
        full_text=_full_text(summary),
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
        _spawn(_edit(bot, pending, note))


def withdraw_group(group: str, bot=None, note: str = "") -> int:
    """Withdraw every open request tagged ``group``. Returns how many."""
    ids = [rid for rid, p in _pending.items() if p.group == group]
    for request_id in ids:
        withdraw(request_id, bot, note)
    return len(ids)


async def close_all(bot, note: str = "⏹ The bot stopped before an answer, so nothing was done.") -> None:
    """On shutdown: answer every waiting agent with a decline and mark the messages."""
    pendings = list(_pending.values())
    _pending.clear()
    for pending in pendings:
        if pending.future is not None and not pending.future.done():
            pending.future.set_result(None)
    await asyncio.gather(*(_edit(bot, p, note) for p in pendings), return_exceptions=True)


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
    if pending is not None and (user is None or user.id != pending.user_id):
        return True  # someone else's request: leave it untouched
    if pending is None and request_id in _answered:
        return True  # a second tap on a request that was just answered
    if pending is None or pending.expires_at < time.time():
        _pending.pop(request_id, None)
        try:
            await query.edit_message_text((query.message.text or "") + "\n\n⌛ This request is no longer open.")
        except Exception:
            pass
        return True
    if key not in pending.options:
        return True
    # One answer per request: remove it before acting so a double tap does nothing.
    _pending.pop(request_id, None)
    _answered.append(request_id)
    label = pending.options[key]
    if pending.future is not None:
        if not pending.future.done():
            pending.future.set_result(key)
        await _edit(context.bot, pending, f"You chose: {label}")
        return True
    # Finding and pressing a button in a long chat can take half a minute, and
    # the bot handles updates one at a time.
    spawn_background_task(_act_on_choice(context.bot, pending, key, label))
    return True


async def _act_on_choice(bot: Any, pending: _Pending, key: str, label: str) -> None:
    result = ""
    if pending.on_choice is not None:
        await _edit(bot, pending, f"You chose: {label}\n⏳ Doing it on the PC…")
        try:
            result = await pending.on_choice(key)
        except Exception as exc:
            logger.exception("Approval action failed")
            result = f"Could not do that: {exc}"
    await _edit(bot, pending, f"You chose: {label}" + (f"\n{result}" if result else ""))
