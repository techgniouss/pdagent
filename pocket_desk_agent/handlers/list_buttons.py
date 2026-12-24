"""Buttons under /listcommands (run or delete a saved command) and /listschedules (cancel a task).

Each list is remembered for a short while, so a button carries only a short
index and the list's id. Running and deleting route to the existing commands.
"""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.handlers._shared import RememberedLists

LIST_PREFIX = "lst"
_MAX_ITEMS = 30
_lists = RememberedLists()


def saved_commands_markup(user_id: int, names: list[str]) -> InlineKeyboardMarkup:
    list_id = _lists.add(user_id, names[:_MAX_ITEMS])
    rows = [
        [
            InlineKeyboardButton(f"▶️ /{name}"[:40], callback_data=f"{LIST_PREFIX}:cr:{index}:{list_id}"),
            InlineKeyboardButton("🗑", callback_data=f"{LIST_PREFIX}:cd:{index}:{list_id}"),
        ]
        for index, name in enumerate(names[:_MAX_ITEMS])
    ]
    return InlineKeyboardMarkup(rows)


def scheduled_tasks_markup(user_id: int, task_ids: list[str], labels: list[str]) -> InlineKeyboardMarkup:
    list_id = _lists.add(user_id, task_ids[:_MAX_ITEMS])
    rows = [
        [InlineKeyboardButton(f"✖️ Cancel {label}"[:40], callback_data=f"{LIST_PREFIX}:tc:{index}:{list_id}")]
        for index, label in enumerate(labels[:_MAX_ITEMS])
    ]
    return InlineKeyboardMarkup(rows)


def is_list_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(f"{LIST_PREFIX}:")


async def handle_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    from pocket_desk_agent.handlers.menu import _run_command

    query = update.callback_query
    if not query or not is_list_callback(query.data):
        return False
    parts = query.data.split(":")
    if len(parts) < 3:
        return True
    action, raw_index = parts[1], parts[2]
    user_id = update.effective_user.id
    item = _lists.item(user_id, parts[3] if len(parts) > 3 else "", raw_index)
    if item is None:
        await context.bot.send_message(chat_id=query.message.chat_id, text="This list expired. Ask for it again.")
        return True

    async def run(command: str, args: list[str]) -> None:
        await _run_command(
            command, args, message=query.message, user=update.effective_user,
            chat=query.message.chat, context=context,
        )

    if action == "cr":
        from pocket_desk_agent.rate_limiter import rate_limiter

        if not rate_limiter.check(user_id, item):
            await context.bot.send_message(chat_id=query.message.chat_id, text=f"⏳ Rate limited — please wait before using /{item} again.")
            return True
        from pocket_desk_agent.handlers.custom_commands import execute_custom_command
        from pocket_desk_agent.handlers.menu import _MessageProxy
        from types import SimpleNamespace

        proxy = SimpleNamespace(
            message=_MessageProxy(query.message, f"/{item}"),
            effective_message=_MessageProxy(query.message, f"/{item}"),
            effective_user=update.effective_user,
            effective_chat=query.message.chat,
            callback_query=None,
        )
        await execute_custom_command(proxy, context, item)
    elif action in ("cd", "cy"):
        # /deletecommand asks for confirmation itself; asking here too meant
        # two questions, and the list stopped working even after a Cancel.
        await run("deletecommand", [item])
    elif action == "cn":
        await query.edit_message_text(f"Kept /{item}.")
    elif action == "tc":
        await run("cancelschedule", [item])
    return True
