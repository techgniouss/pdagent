"""/appbuttons — tap a desktop app's buttons from Telegram (via agent-desktop).

``/appbuttons Claude`` lists the buttons agent-desktop can see in that app as
inline buttons. Tapping one clicks it through UI Automation, without moving
the mouse or bringing the window to the front. Each list works once per
button and expires after a few minutes, because the app's screen changes.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.handlers.setup import offer_agent_desktop

APPBUTTON_PREFIX = "apb"
_LIST_TTL_SECS = 300
_MAX_BUTTONS = 24
# Window title-bar buttons as agent-desktop names them on Windows.
_WINDOW_CHROME = frozenset({"minimize", "maximize", "restore", "close"})


@dataclass
class _PendingClick:
    user_id: int
    app: str
    ref: str
    name: str
    expires_at: float


_pending: dict[str, _PendingClick] = {}


def _purge() -> None:
    now = time.time()
    for key in [k for k, v in _pending.items() if v.expires_at < now]:
        _pending.pop(key, None)


async def appbuttons_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/appbuttons <app>`` — list an app's buttons to tap."""
    from pocket_desk_agent import agent_desktop

    if not update.message or not update.effective_user:
        return
    app = " ".join(context.args or []).strip()
    if not app:
        await update.message.reply_text("Usage: /appbuttons <app name>\nExample: /appbuttons Claude")
        return
    if not await asyncio.to_thread(agent_desktop.is_available):
        await offer_agent_desktop(update.message)
        return

    elements = await asyncio.to_thread(
        agent_desktop.find_elements, app, role="button", limit=_MAX_BUTTONS + len(_WINDOW_CHROME)
    )
    # The title-bar buttons come first in every window and would take four of
    # the slots; "Close" would also quit the app from a single tap.
    named = [
        element
        for element in elements
        if element.name.strip() and element.name.strip().lower() not in _WINDOW_CHROME
    ][:_MAX_BUTTONS]
    if not named:
        await update.message.reply_text(
            f"No buttons found in '{app}'. Check the app is open and the name matches its window "
            "(for example Claude, Antigravity, Notepad)."
        )
        return

    _purge()
    rows = []
    for element in named:
        key = secrets.token_urlsafe(8)
        _pending[key] = _PendingClick(
            user_id=update.effective_user.id,
            app=app,
            ref=element.ref,
            name=element.name.strip(),
            expires_at=time.time() + _LIST_TTL_SECS,
        )
        rows.append([InlineKeyboardButton(element.name.strip()[:40], callback_data=f"{APPBUTTON_PREFIX}:{key}")])
    await update.message.reply_text(
        f"Buttons in {app}. Tapping one clicks it on the PC. This list works for 5 minutes.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


def is_appbutton_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(f"{APPBUTTON_PREFIX}:")


async def handle_appbutton_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    from pocket_desk_agent import agent_desktop

    query = update.callback_query
    if not query or not is_appbutton_callback(query.data):
        return False
    _purge()
    key = query.data.partition(":")[2]
    pending = _pending.pop(key, None)
    if pending is None or pending.user_id != update.effective_user.id:
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="That button list expired. Send /appbuttons again for a fresh one.",
        )
        return True
    ok, error = await asyncio.to_thread(agent_desktop.click, pending.ref)
    if ok:
        text = f"Clicked '{pending.name}' in {pending.app}."
    elif "STALE_REF" in error or "AMBIGUOUS" in error:
        text = f"'{pending.name}' changed on screen since the list was made. Send /appbuttons {pending.app} again."
    else:
        text = f"Could not click '{pending.name}': {error}"
    await context.bot.send_message(chat_id=query.message.chat_id, text=text)
    return True


async def appread_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/appread <app>`` — the latest text an app shows, e.g. Claude's last reply."""
    from pocket_desk_agent import agent_desktop

    if not update.message:
        return
    app = " ".join(context.args or []).strip()
    if not app:
        await update.message.reply_text("Usage: /appread <app name>\nExample: /appread Claude")
        return
    if not await asyncio.to_thread(agent_desktop.is_available):
        await offer_agent_desktop(update.message)
        return
    try:
        text = await asyncio.to_thread(agent_desktop.last_text, app, strict=True)
    except agent_desktop.SearchFailed:
        await update.message.reply_text(
            f"{app} is open, but it took too long to read. Long chats and a busy PC cause this. "
            f"Try again, or open a shorter chat in {app}. /screenshot shows the screen meanwhile."
        )
        return
    if not text:
        await update.message.reply_text(
            f"I couldn't read any text in {app}. Check that it's open; Antigravity needs to be opened with /openantigravity."
        )
        return
    await update.message.reply_text(f"Latest text in {app}:\n\n{text}")
