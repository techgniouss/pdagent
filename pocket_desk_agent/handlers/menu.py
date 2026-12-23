"""Button menu: every common command reachable without typing a slash command.

/start and /menu show the areas as inline buttons. Tapping an area edits the
same message into that area's buttons (no chat clutter). A button either runs
a command that needs no input, or asks for the input with a reply prompt and
then runs the command with what the user typed. Slash commands keep working.

Only standard Bot API features are used (inline keyboards, callback queries,
ForceReply, message editing, chat actions), so nothing needs Telegram Premium.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

MENU_PREFIX = "mn"
# Commands whose typed reply can carry a key or a sign-in code.
_TAKES_SECRETS = {"aimodel", "authcode", "setnvidiakey", "remote"}
_INPUT_TTL_SECS = 600


@dataclass(frozen=True)
class MenuItem:
    label: str
    command: str
    # When set, tapping asks for input with this prompt before running.
    ask: Optional[str] = None
    # Arguments placed before what the user types (or used alone).
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class MenuArea:
    key: str
    label: str
    items: tuple[MenuItem, ...]


AREAS: tuple[MenuArea, ...] = (
    MenuArea("screen", "🖥️ Screen", (
        MenuItem("📸 Screenshot", "screenshot"),
        MenuItem("🪟 Windows", "windows"),
        MenuItem("🎯 Focus window #", "focuswindow", ask="Send the window number from Windows"),
        MenuItem("🌐 Remote desktop", "remote"),
        MenuItem("ℹ️ Remote info", "remote", args=("status",)),
        MenuItem("⏹ Stop remote", "remote", args=("stop",)),
        MenuItem("🔗 Remote link setup", "remote", args=("setup",)),
        MenuItem("⌨️ Hotkey", "hotkey", ask="Send the keys, e.g. ctrl+c or win+d"),
        MenuItem("✍️ Type + Enter", "typeenter", ask="Send the text to type"),
        MenuItem("📋 Paste + Enter", "pasteenter"),
        MenuItem("📋 Set clipboard", "clipboard", ask="Send the text for the PC clipboard"),
        MenuItem("👀 View clipboard", "viewclipboard"),
        MenuItem("🔎 Find text on screen", "findtext", ask="Send the text to look for"),
        MenuItem("🖱 Smart click", "smartclick", ask="Send the text to click"),
        MenuItem("📍 Click at x y", "clicktext", ask="Send the x and y position, e.g. 640 400"),
        MenuItem("⬆️ Scroll up", "scroll", args=("up",)),
        MenuItem("⬇️ Scroll down", "scroll", args=("down",)),
        MenuItem("🌅 Wake display", "wakeup"),
        MenuItem("🔒 Privacy screen", "privacy", ask="Send on, off or status"),
        MenuItem("🎵 Media and lock", "media"),
    )),
    MenuArea("apps", "🧩 Apps", (
        MenuItem("🚀 Open app", "openapp"),
        MenuItem("✖️ Close app", "closeapp", ask="Send the app name to close"),
        MenuItem("🌍 Open browser", "openbrowser"),
        MenuItem("💬 Open Claude", "openclaude"),
        MenuItem("📷 Claude screenshot", "claudescreen"),
        MenuItem("🔘 App buttons", "appbuttons", ask="Send the app name, e.g. Claude"),
        MenuItem("📖 Read an app", "appread", ask="Send the app name, e.g. Codex"),
        MenuItem("⌨️ Type into an app", "appsend", ask="Send the app name, then the text, e.g. Notepad hello"),
        MenuItem("🧰 What works here", "agents"),
    )),
    MenuArea("agents", "🤖 Coding agents", (
        # Claude
        MenuItem("🟠 Ask Claude Code", "claudecode", ask="Send your message for Claude Code"),
        MenuItem("🟠 Claude Code sessions", "claudecode"),
        MenuItem("🟠 Message the Claude app", "appsend", args=("claude",), ask="Send your message for the Claude app"),
        MenuItem("🟠 Remote Control link", "claudecode", args=("remote",)),
        MenuItem("🟠 Claude CLI window", "claudecli"),
        MenuItem("🟠 Send to Claude CLI", "claudeclisend", ask="Send the prompt for Claude CLI"),
        MenuItem("🟠 Claude Code in VS Code", "openclaudeinvscode"),
        MenuItem("🟠 Sign in to Claude Code", "claudecode", args=("login",)),
        MenuItem("🟠 Stop Claude Code", "claudecode", args=("stop",)),
        # Codex
        MenuItem("⚫ Ask Codex", "codex", ask="Send your message for Codex"),
        MenuItem("⚫ Codex threads", "codex"),
        MenuItem("⚫ Message the Codex app", "appsend", args=("codex",), ask="Send your message for the Codex app"),
        MenuItem("⚫ Sign in to Codex", "codex", args=("login",)),
        MenuItem("⚫ Stop Codex", "codex", args=("stop",)),
        # Antigravity
        MenuItem("🪐 Ask Antigravity", "agy", ask="Send your message for Antigravity"),
        MenuItem("🪐 Message the Antigravity app", "appsend", args=("antigravity",), ask="Send your message for the Antigravity app"),
        MenuItem("🪐 Open Antigravity", "openantigravity"),
        MenuItem("🪐 Folder in Antigravity", "antigravityopenfolder"),
        MenuItem("🪐 Stop Antigravity", "agy", args=("stop",)),
        # Any agent
        MenuItem("🛂 Approvals from app windows", "watchperm", ask="Send: claude every 1m for 30m (or codex, antigravity …)"),
        MenuItem("📖 Read app text", "appread", ask="Send the app name, e.g. Claude"),
        MenuItem("🖱 DeskDive task", "deskdive", ask="Describe what DeskDive should do on screen"),
        MenuItem("🪂 Freefall", "freefall"),
        MenuItem("🏠 localdive (offline)", "localdive"),
        MenuItem("🧵 T3 Code", "t3", ask="Send your message for T3 Code"),
        MenuItem("🔨 Build", "build"),
        MenuItem("📦 Get APK", "getapk"),
        MenuItem("🛑 Stop build screenshots", "stopbuildscreenshot"),
        MenuItem("📊 Agent status", "agents"),
    )),
    MenuArea("files", "📁 Files", (
        MenuItem("📍 Where am I", "pwd"),
        MenuItem("📂 List files", "ls"),
        MenuItem("↪️ Change folder", "cd", ask="Send the folder name or path"),
        MenuItem("📄 Show file", "cat", ask="Send the file name"),
        MenuItem("🔍 Find file", "find", ask="Send part of the file name"),
        MenuItem("🧾 File info", "info", ask="Send the file name"),
        MenuItem("⬇️ Download file", "getfile"),
        MenuItem("⬆️ Upload to PC", "file", args=("upload",)),
        MenuItem("📁 New folder", "file", args=("new",), ask="Send the new folder's name"),
        MenuItem("✏️ Rename", "file", args=("rename",), ask="Send: old name -> new name"),
        MenuItem("📦 Move", "file", args=("move",), ask="Send: name -> folder"),
        MenuItem("🗑 Delete", "file", args=("delete",), ask="Send the name to delete (you'll confirm)"),
        MenuItem("🛡 Approved folders", "approvedirs"),
    )),
    MenuArea("schedules", "⏰ Schedules", (
        MenuItem("🗓 Tasks and watchers", "schedules"),
        MenuItem("🗑 Cancel a task", "cancelschedule", ask="Send the task ID (see Tasks and watchers)"),
        MenuItem("⏹ Stop all watchers", "watch", args=("stop",)),
        MenuItem("💬 Claude prompt later", "claudeschedule", ask="Send the time and prompt, e.g. 18:30 run the tests"),
        MenuItem("⏻ Shutdown later", "scheduleshutdown", ask="Send the time, HH:MM"),
        MenuItem("⏰ Schedule actions", "schedule", ask="Send the time, HH:MM, then the actions, then /done"),
        MenuItem("🔁 Repeat actions", "repeatschedule", ask="Send e.g. every 10m for 2h, then the actions, then /done"),
        MenuItem("👁 Watch screen", "watch", args=("screen",), ask="Send e.g. Allow every 1m press enter in claude"),
        MenuItem("🔔 Notify on text", "watch", args=("notify",), ask="Send e.g. Build finished every 1m"),
        MenuItem("✅ Approve prompts", "watchperm", ask="Send e.g. claude every 1m for 15m"),
        MenuItem("🎬 Saved commands", "listcommands"),
        MenuItem("⏺ Record command", "savecommand", ask="Send a name for the new command"),
        MenuItem("✔️ Finish recording", "done"),
        MenuItem("✖️ Cancel recording", "cancelrecord"),
        MenuItem("🗑 Delete saved command", "deletecommand", ask="Send the saved command's name"),
        MenuItem("📜 Recipes", "recipe"),
    )),
    MenuArea("system", "⚙️ System", (
        MenuItem("ℹ️ Status", "status"),
        MenuItem("🩺 PC health", "sysinfo"),
        MenuItem("⚙️ Settings and log", "settings"),
        MenuItem("🔋 Battery", "battery"),
        MenuItem("🔌 Smart plug", "smartplug"),
        MenuItem("🔋 Auto battery", "autobattery"),
        MenuItem("💤 Sleep", "sleep"),
        MenuItem("⏻ Shutdown", "shutdown"),
        MenuItem("🔧 Finish setup", "setup"),
        MenuItem("⬆️ Update", "update"),
        MenuItem("♻️ Restart bot", "restart"),
        MenuItem("🧪 Self-test", "selftest"),
        MenuItem("🔄 Sync command list", "sync"),
        MenuItem("🛑 Stop bot", "stopbot"),
        MenuItem("❓ Help", "help"),
    )),
    MenuArea("account", "🔐 AI & account", (
        MenuItem("🆕 New AI chat", "new"),
        MenuItem("✨ Improve a prompt", "enhance", ask="Send the prompt to improve"),
        MenuItem("🧠 AI models and keys", "aimodel"),
        MenuItem("🔀 AI provider order", "aiprovider"),
        MenuItem("🔑 Sign in", "login"),
        MenuItem("✅ Sign-in status", "checkauth"),
        MenuItem("🚪 Sign out", "logout"),
    )),
)

_AREAS_BY_KEY = {area.key: area for area in AREAS}

# user_id -> (command, asked_at, args placed before what the user types)
pending_menu_input: dict[int, tuple] = {}
# user_id -> (chat_id, message_id) of the reply prompt still in the chat.
# Telegram keeps showing a prompt's reply bar until that message is gone, so
# a prompt that was cancelled, replaced or left to expire is deleted.
_menu_prompts: dict[int, tuple[int, int]] = {}


async def clear_menu_prompt(bot: Any, user_id: int) -> None:
    """Delete the user's open reply prompt, if any (best effort)."""
    ref = _menu_prompts.pop(user_id, None)
    if ref is None or bot is None:
        return
    try:
        await bot.delete_message(chat_id=ref[0], message_id=ref[1])
    except Exception as exc:  # already gone, too old to delete, offline
        logger.info("Could not remove a menu reply prompt (non-fatal): %s", exc)


async def drop_menu_input(bot: Any, user_id: int) -> bool:
    """Stop waiting for typed input and remove its prompt. True if one was waiting."""
    was_waiting = pending_menu_input.pop(user_id, None) is not None
    await clear_menu_prompt(bot, user_id)
    return was_waiting


async def ask_for_input(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    command: str,
    prompt: str,
    prefix_args: tuple[str, ...] = (),
) -> None:
    """Ask for text with a reply prompt; the reply runs ``/command *prefix_args <text>``."""
    # Only one prompt at a time: an older one would keep its reply bar.
    await clear_menu_prompt(context.bot, user_id)
    pending_menu_input[user_id] = (command, time.time(), tuple(prefix_args))
    sent = await context.bot.send_message(
        chat_id=chat_id,
        text=f"{prompt}. Send /cancel to stop.",
        reply_markup=ForceReply(input_field_placeholder=prompt[:64]),
    )
    message_id = getattr(sent, "message_id", None)
    if isinstance(message_id, int):
        _menu_prompts[user_id] = (chat_id, message_id)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/cancel — stop whatever the bot is waiting for you to type."""
    if not update.effective_user or not update.message:
        return
    user_id = update.effective_user.id
    stopped = await drop_menu_input(context.bot, user_id)
    # Step-by-step pickers that wait for a typed number or name.
    from pocket_desk_agent.handlers._shared import (
        apk_retrieval_state,
        build_state,
        getfile_retrieval_state,
    )

    for state in (build_state, apk_retrieval_state, getfile_retrieval_state):
        if state.pop(user_id, None) is not None:
            stopped = True
    # Removing the keyboard also clears a reply bar left by a prompt from
    # before a restart, which the bot no longer knows about.
    await update.message.reply_text(
        "Cancelled." if stopped else "Nothing was waiting for your reply.",
        reply_markup=ReplyKeyboardRemove(),
    )


def main_menu_markup() -> InlineKeyboardMarkup:
    rows, row = [], []
    for area in AREAS:
        row.append(InlineKeyboardButton(area.label, callback_data=f"{MENU_PREFIX}:a:{area.key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("📖 Guide", callback_data="gd:g")])
    return InlineKeyboardMarkup(rows)


def area_markup(area: MenuArea) -> InlineKeyboardMarkup:
    rows, row = [], []
    for index, item in enumerate(area.items):
        kind = "i" if item.ask else "r"
        row.append(InlineKeyboardButton(item.label, callback_data=f"{MENU_PREFIX}:{kind}:{area.key}:{index}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"{MENU_PREFIX}:m")])
    return InlineKeyboardMarkup(rows)


MAIN_MENU_TEXT = "Pick an area. Every button also has a slash command; /help lists them."


def area_for_payload(payload: str) -> Optional[MenuArea]:
    """Menu area for ``/menu <area>`` or a ``t.me/<bot>?start=menu_<area>`` deep link."""
    key = (payload or "").strip().lower()
    if key.startswith("menu_"):
        key = key[len("menu_"):]
    key = {"coding": "agents"}.get(key, key)  # the AI coding menu merged into Coding agents
    return _AREAS_BY_KEY.get(key)


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/menu [area]`` — show the button menu, or one area of it."""
    if not update.message:
        return
    area = area_for_payload(context.args[0]) if context.args else None
    if area is not None:
        await update.message.reply_text(area.label, reply_markup=area_markup(area))
        return
    lines = [MAIN_MENU_TEXT]
    username = getattr(context.bot, "username", None)
    if username:
        from pocket_desk_agent.telegram_ux import deep_link

        lines.append(
            "\nTip: these links open an area directly (pin one, or save it in your phone's notes):\n"
            + "\n".join(f"{a.label}: {deep_link(username, 'menu_' + a.key)}" for a in AREAS)
        )
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_markup())


def is_menu_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(f"{MENU_PREFIX}:")


def _handler_for(command: str):
    from pocket_desk_agent.command_map import find_handler

    return find_handler(command)


class _MessageProxy:
    """A message whose ``text`` is the command line, delegating everything else."""

    def __init__(self, message: Any, text: str) -> None:
        self._message = message
        self.text = text

    def __getattr__(self, name: str) -> Any:
        return getattr(self._message, name)


async def _run_command(
    command: str,
    args: list[str],
    *,
    message: Any,
    user: Any,
    chat: Any,
    context: ContextTypes.DEFAULT_TYPE,
    raw_args: Optional[str] = None,
) -> None:
    """Run a registered command as if the user had typed ``/command args``.

    ``raw_args`` is the argument text exactly as typed; commands that read the
    message text (not ``context.args``) then keep newlines and spacing.
    """
    from pocket_desk_agent.rate_limiter import rate_limiter

    handler = _handler_for(command)
    if handler is None:
        await message.reply_text(f"/{command} is not available in this version.")
        return
    if not rate_limiter.check(user.id, command):
        if command in _TAKES_SECRETS:
            # The reply may hold a key or sign-in code: don't leave it in the chat.
            try:
                await context.bot.delete_message(chat_id=chat.id, message_id=message.message_id)
            except Exception:
                pass
        await message.reply_text(f"⏳ Rate limited — please wait before using /{command} again.")
        return

    arg_text = raw_args if raw_args is not None else " ".join(args)
    line = "/" + command + (" " + arg_text if arg_text else "")
    proxy_update = SimpleNamespace(
        message=_MessageProxy(message, line),
        effective_message=_MessageProxy(message, line),
        effective_user=user,
        effective_chat=chat,
        callback_query=None,
    )
    previous_args = getattr(context, "args", None)
    context.args = args
    try:
        try:
            await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
        except Exception:
            pass
        await handler(proxy_update, context)
    finally:
        context.args = previous_args


async def handle_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle a ``mn:`` button. Returns True when the callback was a menu button."""
    query = update.callback_query
    if not query or not is_menu_callback(query.data):
        return False

    parts = query.data.split(":")
    kind = parts[1] if len(parts) > 1 else ""

    if kind == "m":
        await query.edit_message_text(MAIN_MENU_TEXT, reply_markup=main_menu_markup())
        return True

    area = _AREAS_BY_KEY.get(parts[2]) if len(parts) > 2 else None
    if area is None:
        await query.edit_message_text("This menu is out of date.", reply_markup=main_menu_markup())
        return True

    if kind == "a":
        await query.edit_message_text(area.label, reply_markup=area_markup(area))
        return True

    try:
        item = area.items[int(parts[3])]
    except (IndexError, ValueError):
        await query.edit_message_text("This menu is out of date.", reply_markup=main_menu_markup())
        return True

    if kind == "i" and item.ask:
        await ask_for_input(
            context,
            query.message.chat_id,
            update.effective_user.id,
            item.command,
            f"{item.label}: {item.ask}",
            prefix_args=item.args,
        )
        return True

    await _run_command(
        item.command,
        list(item.args),
        message=query.message,
        user=update.effective_user,
        chat=query.message.chat,
        context=context,
    )
    return True


async def consume_menu_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """If the user was asked for input by a menu button, run that command now."""
    if not update.effective_user or not update.message or not update.message.text:
        return False
    pending = pending_menu_input.pop(update.effective_user.id, None)
    if pending is None:
        return False
    command, asked_at = pending[0], pending[1]
    prefix_args = list(pending[2]) if len(pending) > 2 else []
    text = update.message.text.strip()
    user_id = update.effective_user.id
    if time.time() - asked_at > _INPUT_TTL_SECS:
        await clear_menu_prompt(getattr(context, "bot", None), user_id)
        return False  # too old: treat the message normally
    if text.lower() in {"/cancel", "cancel"}:
        await clear_menu_prompt(getattr(context, "bot", None), user_id)
        await update.message.reply_text("Cancelled.", reply_markup=ReplyKeyboardRemove())
        return True
    if text.startswith("/"):
        await clear_menu_prompt(getattr(context, "bot", None), user_id)
        return False  # the user moved on to another command
    # Answered: the reply itself closes the prompt's reply bar.
    _menu_prompts.pop(user_id, None)
    await _run_command(
        command,
        prefix_args + text.split(),
        message=update.message,
        user=update.effective_user,
        chat=update.effective_chat,
        context=context,
        raw_args=" ".join(prefix_args + [text]),
    )
    return True
