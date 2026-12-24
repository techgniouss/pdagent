"""File system command handlers."""

import asyncio
import logging
import os
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.async_utils import reply_long_text
from pocket_desk_agent.handlers._shared import (
    file_manager,
    getfile_retrieval_state,
    reset_selection_workflows,
)
from pocket_desk_agent.handlers.build import send_document_with_upload_fallback

logger = logging.getLogger(__name__)
GETFILE_STATE_TIMEOUT_SECS = 600
# Keeps the browser message under Telegram's 4096-character limit.
_GETFILE_MAX_LISTED_ITEMS = 60
_GETFILE_MAX_LIST_CHARS = 3300


def _format_blocked_file_message(path: Path) -> str:
    """Render a consistent refusal for blocked file types."""
    suffix = path.suffix.lower() or "unknown"
    return (
        f"❌ Download blocked for `{path.name}`.\n\n"
        f"Blocked extension: `{suffix}`\n"
        "Blocked types: .exe, .msi, .bat, .cmd, .ps1, .com, .scr"
    )


def _list_getfile_items(folder_path: Path) -> list[Path]:
    """Return visible child items with folders first."""
    items = [
        item
        for item in folder_path.iterdir()
        if not item.name.startswith(".")
    ]
    return sorted(items, key=lambda item: (not item.is_dir(), item.name.lower()))


def _render_getfile_browser(folder_path: Path) -> tuple[str, list[Path]]:
    """The folder browser message for /getfile, and the items its numbers stand for."""
    try:
        items = _list_getfile_items(folder_path)
    except Exception as exc:
        logger.error("Error reading /getfile folder %s: %s", folder_path, exc, exc_info=True)
        return f"❌ Error reading folder: {exc}", []

    message = f"📂 /getfile browser\n\nCurrent path:\n{folder_path}\n\n"

    shown: list[Path] = []
    if not items:
        message += "(empty folder)\n\n"
    else:
        for index, item in enumerate(items[:_GETFILE_MAX_LISTED_ITEMS], 1):
            if len(message) + len(item.name) > _GETFILE_MAX_LIST_CHARS:
                break
            shown.append(item)
            if item.is_dir():
                message += f"{index}. 📁 {item.name}/\n"
                continue

            try:
                item_stat = item.stat()
                size_str = file_manager._format_size(item_stat.st_size)
                mtime_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(item_stat.st_mtime))
            except Exception:
                size_str = "unknown size"
                mtime_str = "unknown date"

            label = "🚫" if file_manager.is_blocked_download_file(item) else "📄"
            message += f"{index}. {label} {item.name} ({size_str}, modified {mtime_str})\n"

    hidden = len(items) - len(shown)
    if hidden > 0:
        message += (
            f"\n... {hidden} more item(s) not shown. "
            "Use /cd to move into a subfolder or /getfile <path> for a specific file.\n"
        )

    message += (
        "\nReply with:\n"
        "- A number to open a folder or send a file\n"
        "- `back` to go up one folder\n"
        "- `cancel` to exit"
    )
    return message, shown


async def _show_getfile_folder(update: Update, user_id: int, folder_path: Path) -> None:
    """Show a folder and keep what each number means until the next one is shown."""
    text, shown = _render_getfile_browser(folder_path)
    getfile_retrieval_state[user_id] = {
        "current_path": folder_path,
        "timestamp": time.time(),
        "items": shown,
    }
    await update.message.reply_text(text)


async def _send_requested_file(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    file_path: Path,
) -> None:
    """Send a requested file using the shared Telegram or fallback upload flow."""
    file_stat = file_path.stat()
    file_size_mb = file_stat.st_size / (1024 * 1024)
    modified_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(file_stat.st_mtime))
    await update.message.reply_text(
        f"📦 Found file!\n\n"
        f"File: {file_path.name}\n"
        f"Size: {file_size_mb:.2f} MB\n"
        f"Modified: {modified_str}\n"
        f"Path: {file_path}\n\n"
        f"Preparing to send..."
    )

    await send_document_with_upload_fallback(
        update,
        context,
        str(file_path),
        caption=f"📄 {file_path.name}",
        kind_label="file",
        source="getfile",
        success_message="✅ File sent successfully!",
    )


async def pwd_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /pwd command - show current directory."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    current_dir = file_manager.get_current_dir(user_id)

    await update.message.reply_text(f"📂 Current directory:\n{current_dir}")


async def cd_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /cd command - change directory."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text("Usage: /cd <path>\nExample: /cd MyProject")
        return

    path = " ".join(context.args)
    success, message = file_manager.set_current_dir(user_id, path)

    if success:
        await update.message.reply_text(f"✅ Changed directory to:\n{message}")
    else:
        await update.message.reply_text(f"❌ {message}")


async def ls_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /ls command - list directory."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    path = " ".join(context.args) if context.args else None
    success, message = file_manager.list_directory(user_id, path)

    if success:
        # 50 entries with long names can exceed Telegram's 4096-character limit.
        await reply_long_text(update.message, message)
    else:
        await update.message.reply_text(f"❌ {message}")


async def cat_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /cat command - read file."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text("Usage: /cat <file>\nExample: /cat README.md")
        return

    path = " ".join(context.args)
    success, message = file_manager.read_file(user_id, path)

    if success:
        if len(message) > 4000:
            await update.message.reply_text(message[:4000] + "\n\n... (truncated, file too long)")
        else:
            await update.message.reply_text(message)
    else:
        await update.message.reply_text(f"❌ {message}")


async def getfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /getfile command - send a file directly or start the browser."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    if context.args:
        path = " ".join(context.args)
        success, resolved = file_manager.resolve_downloadable_file(user_id, path)
        if not success:
            await update.message.reply_text(f"❌ {resolved}")
            return

        if file_manager.is_blocked_download_file(resolved):
            await update.message.reply_text(_format_blocked_file_message(resolved))
            return

        await _send_requested_file(update, context, resolved)
        return

    current_path = file_manager.get_current_dir(user_id)
    reset_selection_workflows(user_id, keep="getfile")
    await _show_getfile_folder(update, user_id, current_path)


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /find command - search files."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text("Usage: /find <pattern>\nExample: /find .py")
        return

    pattern = " ".join(context.args)
    # A walk of a big folder can take seconds; keep it off the event loop.
    success, message = await asyncio.to_thread(file_manager.search_files, user_id, pattern)

    if success:
        await reply_long_text(update.message, message)
    else:
        await update.message.reply_text(f"❌ {message}")


async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /info command - get file info."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text("Usage: /info <path>\nExample: /info README.md")
        return

    path = " ".join(context.args)
    success, message = file_manager.get_file_info(user_id, path)

    if success:
        await update.message.reply_text(message)
    else:
        await update.message.reply_text(f"❌ {message}")


async def check_getfile_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle reply-based navigation for the /getfile browser."""
    if not update.effective_user or not update.message or not update.message.text:
        return False

    user_id = update.effective_user.id
    state = getfile_retrieval_state.get(user_id)
    if not state:
        return False

    if time.time() - state["timestamp"] > GETFILE_STATE_TIMEOUT_SECS:
        getfile_retrieval_state.pop(user_id, None)
        await update.message.reply_text("❌ /getfile session expired. Run /getfile again.")
        return True

    selection = update.message.text.strip()
    current_path = state["current_path"]

    if selection.lower() == "cancel":
        getfile_retrieval_state.pop(user_id, None)
        await update.message.reply_text("❌ /getfile cancelled.")
        return True

    if selection.lower() == "back":
        parent = current_path.parent
        if not file_manager._is_safe_path(parent):
            await update.message.reply_text(
                "⚠️ Already at the top allowed level for this browser.\nUse `cancel` to exit.",
                parse_mode="Markdown",
            )
            return True

        await _show_getfile_folder(update, user_id, parent)
        return True

    if not selection.isdigit():
        await update.message.reply_text("❌ Please reply with a number, `back`, or `cancel`.", parse_mode="Markdown")
        return True

    # The items as they were shown: the folder may have changed since.
    items = state["items"]
    index = int(selection)
    if index < 1 or index > len(items):
        await update.message.reply_text(
            f"❌ Invalid selection. Please choose 1-{len(items)}." if items
            else "❌ There's nothing to pick here. Reply `back` or `cancel`."
        )
        return True

    selected_item = items[index - 1]
    state["timestamp"] = time.time()

    # A symlink/junction inside an approved folder can point outside the
    # sandbox; the direct /getfile <path> form validates this, so must we.
    if not file_manager._is_safe_path(selected_item):
        await update.message.reply_text("❌ Access denied: that item resolves outside the approved directories.")
        return True

    if not selected_item.exists():
        await update.message.reply_text(f"❌ {selected_item.name} isn't there any more. Send /getfile for a fresh list.")
        return True

    if selected_item.is_dir():
        await _show_getfile_folder(update, user_id, selected_item)
        return True

    if file_manager.is_blocked_download_file(selected_item):
        await update.message.reply_text(_format_blocked_file_message(selected_item))
        return True

    getfile_retrieval_state.pop(user_id, None)
    await _send_requested_file(update, context, selected_item)
    return True


def approvedirs_list_text() -> str:
    """Render the current approved-directory list, noting the implicit repo path."""
    from pocket_desk_agent.config import Config

    dirs = Config.APPROVED_DIRECTORIES or [Path.home()]
    lines = [f"  {i}. {d}" for i, d in enumerate(dirs, 1)]
    text = "Approved directories:\n" + "\n".join(lines)
    repo_path_raw = Config.CLAUDE_DEFAULT_REPO_PATH
    if repo_path_raw and Path(repo_path_raw) not in dirs:
        text += f"\n\nℹ️ Also implicitly allowed (Default Projects Directory): {repo_path_raw}"
    return text


def apply_approved_dirs(new_dirs: list[Path]) -> None:
    """Apply a new approved-directory list at runtime and persist it to disk."""
    from pocket_desk_agent.config import Config
    from pocket_desk_agent.configure import persist_approved_directories, set_saved_env

    raw = ",".join(str(d) for d in new_dirs)
    set_saved_env(APPROVED_DIRECTORIES=raw)
    Config.APPROVED_DIRECTORIES = new_dirs

    # Mirror FileManager.__init__'s implicit-append logic so the live
    # sandbox never silently loses access to the default repo path
    # (used by /getapk, /build, /claudecli) after an add/remove/reset.
    effective_dirs = list(new_dirs)
    if Config.CLAUDE_DEFAULT_REPO_PATH:
        repo_path = Path(Config.CLAUDE_DEFAULT_REPO_PATH)
        if repo_path not in effective_dirs:
            effective_dirs.append(repo_path)
    if not effective_dirs:
        effective_dirs = [Path.home()]
    file_manager.approved_dirs = effective_dirs

    # Drop any cached current-directory that now falls outside the sandbox,
    # so /pwd doesn't keep showing a path that's no longer accessible.
    # get_current_dir() re-derives a safe default the next time it's called.
    for user_id, current_dir in list(file_manager.current_dirs.items()):
        if not file_manager._is_safe_path(current_dir):
            file_manager.current_dirs.pop(user_id, None)

    persist_approved_directories(new_dirs)


async def approvedirs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manage approved (sandbox) directories from Telegram.

    Usage:
      /approvedirs              — list current directories
      /approvedirs add <path>   — add a directory
      /approvedirs remove <n>   — remove directory by 1-based index
      /approvedirs reset        — reset to home directory only (asks for confirmation)
    """
    if not update.message or not update.effective_user:
        return

    from pocket_desk_agent.config import Config

    args = context.args or []
    subcommand = args[0].lower() if args else ""

    if not subcommand:
        await update.message.reply_text(approvedirs_list_text())
        return

    if subcommand == "add":
        if len(args) < 2:
            await update.message.reply_text("Usage: /approvedirs add <path>")
            return
        raw_path = " ".join(args[1:]).strip()
        try:
            new_dir = Path(os.path.expandvars(raw_path)).expanduser().resolve()
        except Exception as exc:
            await update.message.reply_text(f"❌ Invalid path: {exc}")
            return
        if not new_dir.exists():
            await update.message.reply_text(f"❌ Path does not exist: {new_dir}")
            return
        if not new_dir.is_dir():
            await update.message.reply_text(f"❌ Not a directory: {new_dir}")
            return
        if "," in str(new_dir):
            # The list is saved with commas between the folders.
            await update.message.reply_text(
                f"❌ I can't add a folder with a comma in its name:\n{new_dir}\n\nRename it, or add the folder above it."
            )
            return
        current = list(Config.APPROVED_DIRECTORIES) or [Path.home()]
        if new_dir in current:
            await update.message.reply_text(f"Already in approved list:\n{new_dir}")
            return
        current.append(new_dir)
        apply_approved_dirs(current)
        await update.message.reply_text(f"✅ Added:\n{new_dir}\n\n{approvedirs_list_text()}")
        return

    if subcommand == "remove":
        if len(args) < 2:
            await update.message.reply_text("Usage: /approvedirs remove <index>\nRun /approvedirs to see indexes.")
            return
        try:
            idx = int(args[1])
        except ValueError:
            await update.message.reply_text("❌ Index must be a number.")
            return
        current = list(Config.APPROVED_DIRECTORIES) or [Path.home()]
        if idx < 1 or idx > len(current):
            await update.message.reply_text(f"❌ Index out of range. Valid: 1–{len(current)}")
            return
        if len(current) == 1:
            await update.message.reply_text("❌ Cannot remove the last approved directory. Use /approvedirs reset to switch to home.")
            return
        removed = current.pop(idx - 1)
        apply_approved_dirs(current)
        await update.message.reply_text(f"✅ Removed:\n{removed}\n\n{approvedirs_list_text()}")
        return

    if subcommand == "reset":
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Yes, reset to home", callback_data="confirm_approvedirs_reset"),
                    InlineKeyboardButton("❌ Cancel", callback_data="cancel_approvedirs_reset"),
                ]
            ]
        )
        await update.message.reply_text(
            "⚠️ Reset approved directories to your home folder only?\n\n"
            f"This replaces your current list:\n{approvedirs_list_text()}",
            reply_markup=keyboard,
        )
        return

    await update.message.reply_text(
        "Unknown subcommand. Usage:\n"
        "  /approvedirs               — list current directories\n"
        "  /approvedirs add <path>    — add a directory\n"
        "  /approvedirs remove <n>    — remove by index\n"
        "  /approvedirs reset         — reset to home directory"
    )
