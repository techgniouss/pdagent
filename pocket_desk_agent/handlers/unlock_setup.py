"""The Telegram pages of the unlock helper (the ``rmt:pin`` buttons).

They put the helper on the PC (one Yes there), say whether it's ready, and turn
it off. A PIN is never taken in the chat, because Telegram's servers would see
and keep it: that happens in the viewer, over the private Tailscale link only.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.async_utils import spawn_background_task
from pocket_desk_agent.remote import unlock

logger = logging.getLogger(__name__)

PREFIX = "rmt:pin"
LABEL = "🔓 Unlock with PIN"

_ABOUT = (
    "🔓 When the PC is locked, /remote can show its lock screen, and you enter your Windows PIN there. The PIN goes only "
    "to your PC, over your private Tailscale link, and is never saved. After two wrong tries it stops until someone "
    "unlocks the PC there."
)
_NOT_HERE = "I can't take a PIN in this chat, because Telegram would keep it."

# An installation waits for somebody at the PC, so only one runs at a time.
_installing = False


def _button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=f"{PREFIX}:{action}")


def setup_row() -> list[list[InlineKeyboardButton]]:
    """The row in /remote setup, or nothing where unlocking isn't available. Blocking for a moment."""
    return [[InlineKeyboardButton(LABEL, callback_data=PREFIX)]] if unlock.offered() else []


def _page() -> tuple[str, InlineKeyboardMarkup]:
    """How it stands. Blocking."""
    if not unlock.installed():
        if unlock.RELEASE is None:
            return "Unlocking the PC from the phone isn't available on this PC.", InlineKeyboardMarkup([])
        return (
            f"{_ABOUT}\n\nIt needs a small helper program on the PC. Windows asks for permission on the PC's screen, so "
            "someone has to be there and press Yes. You can remove it later in Windows' list of installed apps.",
            InlineKeyboardMarkup([[_button("⬇️ Install it on the PC", "install")]]),
        )
    screen = unlock.LockScreen()
    try:
        status = screen.status()
    except unlock.HelperError as exc:
        return f"The unlock helper is on this PC, but it can't be used right now.\n\n{exc}", InlineKeyboardMarkup(
            [[_button("🔄 Check again", "show")]])
    finally:
        screen.close()
    again = _button("🔄 Check again", "show")
    if status.answer == unlock.TURNED_OFF:
        text = "Unlocking from the phone is turned off on this PC. Turning it on again needs a Yes at the PC, so nobody can do it from afar."
        rows = [[_button("▶️ Turn it on at the PC", "install")]] if unlock.RELEASE is not None else []
        return text, InlineKeyboardMarkup(rows + [[again]])
    if status.answer == unlock.OTHER_USER:
        return (
            "The unlock helper on this PC was set up for another Windows user, or another one is at the PC's screen now.",
            InlineKeyboardMarkup([[again]]),
        )
    lines = [_ABOUT, "✅ It's ready. Send /remote with Tailscale private chosen in /remote setup. When the PC is locked, "
             "the page that opens has a box for the PIN."]
    if status.tries_left == 0:
        lines[1] = "⚠️ Two PINs didn't work, so it's stopped. Unlock the PC once at the PC itself, then it works again."
    return "\n\n".join(lines), InlineKeyboardMarkup([[_button("⏹ Turn it off", "off")], [again]])


def _turn_off() -> str:
    screen = unlock.LockScreen()
    try:
        return "✅ Turned off." if screen.turn_off() else "❌ The helper didn't turn off. Remove it in Windows' list of installed apps."
    except unlock.HelperError as exc:
        return f"❌ {exc}"
    finally:
        screen.close()


async def handle(action: str, *, chat_id: int, bot: Any) -> None:
    """One tap on a ``rmt:pin`` button."""
    global _installing

    async def send(text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)

    async def show(note: str = "") -> None:
        text, markup = await asyncio.to_thread(_page)
        await send(f"{note}\n\n{text}" if note else text, markup)

    async def install() -> None:
        global _installing
        try:
            await asyncio.to_thread(unlock.install)
        except unlock.HelperError as exc:
            await send(f"❌ {exc}", InlineKeyboardMarkup([[_button("⬇️ Try again", "install")]]))
        except Exception as exc:
            logger.exception("[unlock] installing failed")
            await send(f"❌ The installation didn't work ({type(exc).__name__}).",
                       InlineKeyboardMarkup([[_button("⬇️ Try again", "install")]]))
        else:
            await show("✅ The unlock helper is on the PC.")
        finally:
            _installing = False

    if action == "install":
        if _installing:
            await send("I'm still installing it. Look at the PC's screen: Windows waits for a Yes there.")
            return
        _installing = True
        spawn_background_task(install())
        await send("⬇️ Getting the helper. Someone has to press Yes on the PC's screen when Windows asks. "
                   "I'll write here when it's done.")
        return
    if action == "off":
        await show(await asyncio.to_thread(_turn_off))
        return
    await show()


async def unlock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/unlock`` - people try it with their PIN, so take the message away and say where it works."""
    if not update.message or not update.effective_chat:
        return
    from pocket_desk_agent.handlers.remote import _delete_message

    gone = ""
    if context.args:
        await _delete_message(context, update.effective_chat.id, update.message.message_id)
        gone = "I deleted your message. If it held your PIN, change the PIN in Windows to be safe.\n\n"
    text, markup = await asyncio.to_thread(_page)
    await context.bot.send_message(
        chat_id=update.effective_chat.id, text=f"{gone}{_NOT_HERE}\n\n{text}",
        reply_markup=markup if markup.inline_keyboard else None)
