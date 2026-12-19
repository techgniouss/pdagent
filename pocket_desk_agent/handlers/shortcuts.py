"""Merged commands: one easy name in front of several existing commands.

The original commands all keep working; these just route to them:

- ``/scroll up|down [amount]``  -> /scrollup, /scrolldown
- ``/watch`` (no args)          -> /watchstatus
  ``/watch screen ...``          -> /watchscreen ...
  ``/watch notify ...``          -> /watchnotify ...
  ``/watch perm ...``            -> /watchperm ...
- ``/schedules``                 -> /listschedules, then /watchstatus
- ``/restart``                   -> asks, then restarts the bot process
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
