"""Merged commands: one easy name in front of several existing commands.

The original commands all keep working; these just route to them:

- ``/scroll up|down [amount]``  -> /scrollup, /scrolldown
- ``/watch`` (no args)          -> /watchstatus
  ``/watch screen ...``          -> /watchscreen ...
  ``/watch notify ...``          -> /watchnotify ...
  ``/watch perm ...``            -> /watchperm ...
- ``/schedules``                 -> /listschedules, then /watchstatus
- ``/restart``                   -> asks, then restarts the bot process
- ``/recipe <sub> ...``          -> /recipecreate, /recipeadd…, /recipelist,
                                    /recipeshow, /reciperun, /recipedelete

The routed-to names are retired from the command list (see
``command_map.RETIRED_COMMANDS``) but keep working for one release.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

_WATCH_KINDS = {
    "screen": "watchscreen",
    "notify": "watchnotify",
    "perm": "watchperm",
    "permission": "watchperm",
    "permissions": "watchperm",
    "status": "watchstatus",
    "stop": "stopscreenwatch",
}


async def _route(update: Update, context: ContextTypes.DEFAULT_TYPE, command: str, args: list[str]) -> None:
    from pocket_desk_agent.handlers.menu import _run_command

    await _run_command(
        command,
        args,
        message=update.message,
        user=update.effective_user,
        chat=update.effective_chat,
        context=context,
    )


async def scroll_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/scroll up|down [amount]``."""
    if not update.message:
        return
    args = list(context.args or [])
    direction = args[0].lower() if args else ""
    if direction not in {"up", "down"}:
        await update.message.reply_text("Usage: /scroll up|down [amount]\nExample: /scroll down 5")
        return
    await _route(update, context, "scrollup" if direction == "up" else "scrolldown", args[1:])


async def watch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/watch [screen|notify|perm|status|stop] ...``."""
    if not update.message:
        return
    args = list(context.args or [])
    if not args:
        await _route(update, context, "watchstatus", [])
        return
    command = _WATCH_KINDS.get(args[0].lower())
    if command is None:
        await update.message.reply_text(
            "Usage:\n"
            "/watch — show active watchers\n"
            "/watch screen <text> every <interval> press <hotkey>\n"
            "/watch notify <text> every <interval>\n"
            "/watch perm <claude|antigravity|codex> every <interval> for <duration>\n"
            "/watch stop [task id]"
        )
        return
    await _route(update, context, command, args[1:])


async def schedules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/schedules`` — scheduled tasks and active watchers in one go."""
    if not update.message:
        return
    await _route(update, context, "listschedules", [])
    await _route(update, context, "watchstatus", [])


async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/restart`` — confirm, then restart the bot process."""
    from pocket_desk_agent.confirmations import confirm_keyboard

    if not update.message or not update.effective_user:
        return
    await update.message.reply_text(
        "♻️ Restart the bot? It will be back in a few seconds and say so here.",
        reply_markup=confirm_keyboard("restart", update.effective_user.id, "♻️ Yes, restart"),
    )


_RECIPE_SUBS = {
    "create": "recipecreate",
    "new": "recipecreate",
    "list": "recipelist",
    "show": "recipeshow",
    "run": "reciperun",
    "delete": "recipedelete",
    "remove": "recipedelete",
}
_RECIPE_ADD_KINDS = {
    "command": "recipeaddcommand",
    "claude": "recipeaddclaude",
    "wait": "recipeaddwait",
    "waittext": "recipeaddwaittext",
    "notify": "recipeaddnotify",
}
RECIPE_USAGE = (
    "Usage:\n"
    "/recipe — list your recipes\n"
    "/recipe create <name>\n"
    "/recipe add command|claude|wait|waittext|notify <recipe> <value>\n"
    "/recipe show <name>\n"
    "/recipe run <name>\n"
    "/recipe delete <name>"
)


async def recipe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/recipe [create|add <kind>|list|show|run|delete] ...``."""
    if not update.message:
        return
    args = list(context.args or [])
    if not args:
        await _route(update, context, "recipelist", [])
        return
    sub = args[0].lower()
    if sub == "add":
        kind = args[1].lower() if len(args) > 1 else ""
        command = _RECIPE_ADD_KINDS.get(kind)
        if command is None:
            await update.message.reply_text(RECIPE_USAGE)
            return
        await _route(update, context, command, args[2:])
        return
    command = _RECIPE_SUBS.get(sub)
    if command is None:
        await update.message.reply_text(RECIPE_USAGE)
        return
    await _route(update, context, command, args[1:])


def retired(name: str, replacement: str, handler):
    """Wrap a retired command: say what replaced it, then run it as before."""
    import functools

    @functools.wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = getattr(update, "message", None)
        if message is not None:
            try:
                await message.reply_text(
                    f"/{name} is now {replacement}. The old name still works until the next release."
                )
            except Exception:
                pass
        await handler(update, context)

    return wrapper
