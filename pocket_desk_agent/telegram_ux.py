"""Small Telegram usability helpers built only on free, standard Bot API features.

Nothing here needs Telegram Premium: reactions use the standard emoji every
account can see, the command list uses per-chat command scopes, deep links are
plain ``t.me/<bot>?start=<payload>`` links, and progress is ordinary message
editing.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Standard reactions that bots may set (no custom or paid emoji).
REACTION_RECEIVED = "👀"
REACTION_FAILED = "👎"


def reactions_enabled() -> bool:
    return os.getenv("REACTIONS_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


async def react(bot: Any, chat_id: int, message_id: int, emoji: Optional[str]) -> None:
    """Set (or clear, with ``emoji=None``) the bot's reaction on a message. Never raises."""
    if not reactions_enabled():
        return
    try:
        from telegram import ReactionTypeEmoji

        reaction = [ReactionTypeEmoji(emoji)] if emoji else []
        await bot.set_message_reaction(chat_id=chat_id, message_id=message_id, reaction=reaction)
    except Exception as exc:  # reactions are a nicety; never break a command
        logger.debug("Could not set reaction: %s", exc)


async def sync_command_menu(bot: Any, commands: list, user_ids: list[int]) -> None:
    """Show the slash-command list only in the allowed users' own chats.

    Strangers who find the bot see no command list (and every command still
    ignores them). Each allowed user gets the full list in their private chat.
    """
    from telegram import BotCommandScopeChat, BotCommandScopeDefault

    synced = 0
    for user_id in user_ids:
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=user_id))
            synced += 1
        except Exception as exc:
            # A user who never opened a chat with the bot can't be targeted yet.
            logger.info("Could not set the command list for user %s: %s", user_id, exc)
    if synced == 0:
        # Nobody could be targeted: keep a public list so the bot stays usable.
        await bot.set_my_commands(commands)
        return
    try:
        await bot.delete_my_commands(scope=BotCommandScopeDefault())
    except Exception as exc:
        logger.debug("Could not clear the default command list: %s", exc)


def deep_link(bot_username: str, payload: str) -> str:
    """``https://t.me/<bot>?start=<payload>``; payload is [A-Za-z0-9_-], ≤ 64 chars."""
    safe = "".join(ch for ch in payload if ch.isalnum() or ch in "_-")[:64]
    return f"https://t.me/{bot_username.lstrip('@')}?start={safe}"


class ProgressMessage:
    """One message that is edited as work moves on, instead of a new message per step."""

    def __init__(self, bot: Any, chat_id: int) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._message: Any = None
        self._last_text = ""

    async def update(self, text: str, **kwargs: Any) -> None:
        if text == self._last_text and not kwargs:
            return
        try:
            if self._message is None:
                self._message = await self._bot.send_message(chat_id=self._chat_id, text=text, **kwargs)
            else:
                await self._message.edit_text(text, **kwargs)
            self._last_text = text
        except Exception as exc:
            # An edit can fail (message too old, identical text, parse error):
            # fall back to a new message so the user still sees the step.
            logger.debug("Progress edit failed, sending a new message: %s", exc)
            try:
                self._message = await self._bot.send_message(chat_id=self._chat_id, text=text)
                self._last_text = text
            except Exception as send_exc:
                logger.warning("Could not send progress message: %s", send_exc)
