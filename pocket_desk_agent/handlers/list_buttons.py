"""Buttons under /listcommands (run or delete a saved command) and /listschedules (cancel a task).

Each list is remembered per user for a short while, so a button carries only
a short index. Running and deleting route to the existing commands.
"""

from __future__ import annotations

import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

LIST_PREFIX = "lst"
_TTL_SECS = 1800
_MAX_ITEMS = 30

# (user_id, kind) -> (items, created_at); kind is "cmd" or "task"
_lists: dict[tuple[int, str], tuple[list[str], float]] = {}


def _remember(user_id: int, kind: str, items: list[str]) -> None:
    _lists[(user_id, kind)] = (list(items[:_MAX_ITEMS]), time.time())


def _item(user_id: int, kind: str, raw_index: str) -> str | None:
    state = _lists.get((user_id, kind))
    if not state or time.time() - state[1] > _TTL_SECS:
        return None
    try:
        return state[0][int(raw_index)]
    except (ValueError, IndexError):
        return None


def saved_commands_markup(user_id: int, names: list[str]) -> InlineKeyboardMarkup:
    _remember(user_id, "cmd", names)
    rows = [
        [
            InlineKeyboardButton(f"▶️ /{name}"[:40], callback_data=f"{LIST_PREFIX}:cr:{index}"),
            InlineKeyboardButton("🗑", callback_data=f"{LIST_PREFIX}:cd:{index}"),
        ]
        for index, name in enumerate(names[:_MAX_ITEMS])
    ]
    return InlineKeyboardMarkup(rows)


def scheduled_tasks_markup(user_id: int, task_ids: list[str], labels: list[str]) -> InlineKeyboardMarkup:
    _remember(user_id, "task", task_ids)
    rows = [
        [InlineKeyboardButton(f"✖️ Cancel {label}"[:40], callback_data=f"{LIST_PREFIX}:tc:{index}")]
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
    if len(parts) != 3:
        return True
    _, action, raw_index = parts
    user_id = update.effective_user.id
    kind = "task" if action == "tc" else "cmd"
    item = _item(user_id, kind, raw_index)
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
    elif action == "cd":
        await query.edit_message_text(
            f"Delete the saved command /{item}? This can't be undone.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Yes, delete", callback_data=f"{LIST_PREFIX}:cy:{raw_index}"),
                InlineKeyboardButton("❌ Keep it", callback_data=f"{LIST_PREFIX}:cn:{raw_index}"),
            ]]),
        )
    elif action == "cy":
        await run("deletecommand", [item])
        _lists.pop((user_id, "cmd"), None)
    elif action == "cn":
        await query.edit_message_text(f"Kept /{item}.")
    elif action == "tc":
        await run("cancelschedule", [item])
    return True
