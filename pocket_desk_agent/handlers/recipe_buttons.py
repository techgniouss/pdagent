"""Buttons for workflow recipes, on top of the existing /recipe* commands.

``/recipelist`` shows each recipe as a button. A recipe's buttons run it, add
a step (each step type asks for its text), or delete it after a second tap.
Everything routes to the original commands, which keep working as typed.
"""

from __future__ import annotations

import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

RECIPE_PREFIX = "rcp"
_STATE_TTL_SECS = 1800

# (label, command, prompt)
STEP_TYPES: tuple[tuple[str, str, str], ...] = (
    ("🎬 Saved command", "recipeaddcommand", "Send the saved custom command's name"),
    ("💬 Claude prompt", "recipeaddclaude", "Send the prompt for Claude"),
    ("⏱ Wait", "recipeaddwait", "Send how long to wait, e.g. 15s or 2m"),
    ("👁 Wait for text", "recipeaddwaittext", "Send the text, optionally with | timeout=2m scope=claude"),
    ("🔔 Notify me", "recipeaddnotify", "Send the message to send you"),
)

# user_id -> (recipe names in button order, created_at)
_recipe_index: dict[int, tuple[list[str], float]] = {}


def _remember(user_id: int, names: list[str]) -> None:
    _recipe_index[user_id] = (list(names), time.time())


def _name_at(user_id: int, raw_index: str) -> str | None:
    state = _recipe_index.get(user_id)
    if not state or time.time() - state[1] > _STATE_TTL_SECS:
        return None
    try:
        return state[0][int(raw_index)]
    except (ValueError, IndexError):
        return None


def recipe_list_markup(user_id: int, names: list[str]) -> InlineKeyboardMarkup:
    _remember(user_id, names)
    rows = [
        [InlineKeyboardButton(f"📜 {name}"[:60], callback_data=f"{RECIPE_PREFIX}:s:{index}")]
        for index, name in enumerate(names[:40])
    ]
    rows.append([InlineKeyboardButton("➕ New recipe", callback_data=f"{RECIPE_PREFIX}:new")])
    return InlineKeyboardMarkup(rows)


def recipe_actions_markup(index: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("▶️ Run", callback_data=f"{RECIPE_PREFIX}:run:{index}"),
            InlineKeyboardButton("➕ Add step", callback_data=f"{RECIPE_PREFIX}:add:{index}"),
        ],
        [
            InlineKeyboardButton("🗑 Delete", callback_data=f"{RECIPE_PREFIX}:del:{index}"),
            InlineKeyboardButton("⬅️ All recipes", callback_data=f"{RECIPE_PREFIX}:list"),
        ],
    ])


def step_types_markup(index: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"{RECIPE_PREFIX}:step:{index}:{kind}")]
        for kind, (label, _cmd, _prompt) in enumerate(STEP_TYPES)
    ]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"{RECIPE_PREFIX}:s:{index}")])
    return InlineKeyboardMarkup(rows)


def is_recipe_callback(data: str | None) -> bool:
    return bool(data) and data.startswith(f"{RECIPE_PREFIX}:")


async def handle_recipe_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    from pocket_desk_agent.handlers.menu import _run_command, ask_for_input
    from pocket_desk_agent.recipe_registry import get_recipe_registry

    query = update.callback_query
    if not query or not is_recipe_callback(query.data):
        return False
    user_id = update.effective_user.id
    chat_id = query.message.chat_id
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    async def run(command: str, args: list[str]) -> None:
        await _run_command(
            command, args, message=query.message, user=update.effective_user,
            chat=query.message.chat, context=context,
        )

    if action == "list":
        names = [recipe.name for recipe in get_recipe_registry().list_recipes()]
        if not names:
            await query.edit_message_text("No recipes yet.", reply_markup=recipe_list_markup(user_id, []))
        else:
            await query.edit_message_text("Workflow recipes:", reply_markup=recipe_list_markup(user_id, names))
        return True
    if action == "new":
        await ask_for_input(context, chat_id, user_id, "recipecreate", "New recipe: send a short name, e.g. claude_fix")
        return True

    name = _name_at(user_id, parts[2]) if len(parts) > 2 else None
    if name is None:
        await query.edit_message_text("This recipe list expired. Send /recipelist again.")
        return True
    index = int(parts[2])

    if action == "s":
        recipe = get_recipe_registry().get_recipe(name)
        steps = len(recipe.steps) if recipe else 0
        await query.edit_message_text(
            f"Recipe {name}: {steps} step(s). /recipeshow {name} lists them.",
            reply_markup=recipe_actions_markup(index),
        )
    elif action == "run":
        await run("reciperun", [name])
    elif action == "add":
        await query.edit_message_text(f"Add which step to {name}?", reply_markup=step_types_markup(index))
    elif action == "step":
        try:
            label, command, prompt = STEP_TYPES[int(parts[3])]
        except (IndexError, ValueError):
            return True
        await ask_for_input(context, chat_id, user_id, command, f"{label} for {name}: {prompt}", (name,))
    elif action == "del":
        await query.edit_message_text(
            f"Delete the recipe {name}? This can't be undone.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Yes, delete", callback_data=f"{RECIPE_PREFIX}:dy:{index}"),
                InlineKeyboardButton("❌ Keep it", callback_data=f"{RECIPE_PREFIX}:s:{index}"),
            ]]),
        )
    elif action == "dy":
        await run("recipedelete", [name])
        state = _recipe_index.get(user_id)
        if state:
            # Stale indexes would now point at other recipes.
            _recipe_index.pop(user_id, None)
    return True
