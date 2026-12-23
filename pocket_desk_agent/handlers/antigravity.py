"""Antigravity and VS Code integration command handlers."""

import asyncio
import logging
import os
import platform
import subprocess
import time
import threading
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from pocket_desk_agent.handlers._shared import (
    PYWINAUTO_AVAILABLE,
    folder_lists,
)
from pocket_desk_agent.config import Config
from pocket_desk_agent.window_utils import title_looks_like_browser_or_terminal, window_is_from

# Lazy-loaded on first call to _load_win_deps() to avoid ~15 MB at startup.
Application = None
send_keys = None
gw = None


def _load_win_deps():
    """Load Windows UI automation modules on first use (cached after that)."""
    global Application, send_keys, gw
    if gw is not None:
        return
    from pywinauto import Application as _App
    from pywinauto.keyboard import send_keys as _sk
    import pygetwindow as _gw
    Application = _App
    send_keys = _sk
    gw = _gw


logger = logging.getLogger(__name__)

_BROWSER_PATHS = {
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ],
    "firefox": [
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    ],
    "brave": [
        os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    ],
}
_BROWSER_FALLBACK_NAMES = {
    "edge": "msedge",
    "chrome": "chrome",
    "firefox": "firefox",
    "brave": "brave",
}
_BROWSER_LABELS = {
    "edge": "Microsoft Edge",
    "chrome": "Google Chrome",
    "firefox": "Mozilla Firefox",
    "brave": "Brave",
}
_FOLDER_SCAN_LIMIT = 40


_BROWSER_TITLE_MARKERS = (
    "google chrome", "microsoft edge", "mozilla firefox", "brave", "opera",
    "visual studio code",
)


def _is_claude_cli_window(window) -> bool:
    """True for the terminal window titled "Claude CLI" (not a browser tab about it).

    The title is set by ``launch_claude_cli``; Claude Code is started with
    ``CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1`` so it does not rename the window.
    An elevated console prefixes "Administrator: ", so match after that prefix.
    """
    try:
        title = (window.title or "").strip().lower()
        visible = bool(window.visible)
    except Exception:
        return False
    if title.startswith("administrator:"):
        title = title[len("administrator:"):].strip()
    return (
        visible
        and title.startswith("claude cli")
        and not any(marker in title for marker in _BROWSER_TITLE_MARKERS)
    )


def _focus_claude_cli_window(window) -> bool:
    """Activate ``window`` and confirm it really is the foreground window.

    Keystrokes are only sent after this returns True; otherwise they would
    land in whatever application happens to be in front.
    """
    from pocket_desk_agent.window_utils import foreground_window_handle

    try:
        if window.isMinimized:
            window.restore()
        window.activate()
        time.sleep(0.5)
    except Exception:
        return False
    handle = getattr(window, "_hWnd", None)
    return handle is None or foreground_window_handle() == int(handle)


def _window_is_foreground(window) -> bool:
    """True when ``window`` is the foreground window (or has no native handle to check)."""
    from pocket_desk_agent.window_utils import foreground_window_handle

    handle = getattr(window, "_hWnd", None)
    return handle is None or foreground_window_handle() == int(handle)


def _find_vscode_window():
    """Return the first visible VS Code window, if any.

    Only a title naming "Visual Studio Code" qualifies. A looser match (any
    title containing "code") also hits "Barcode scanner", "notes.txt - source
    code" or browser tabs, and the palette/folder-open keystrokes that follow
    would be typed into that unrelated window.
    """
    try:
        import pygetwindow as _gw

        for window in _gw.getAllWindows():
            try:
                if (
                    "visual studio code" in window.title.lower() and window.visible
                    and not title_looks_like_browser_or_terminal(window.title)
                    and window_is_from(window, "code", "vscodium")
                ):
                    return window
            except Exception:
                continue
    except Exception as exc:
        logger.error(f"Error finding VS Code window: {exc}")

    return None


def _run_vscode_palette_command(command_text: str) -> tuple[bool, str]:
    """Focus VS Code and execute a command palette entry."""
    try:
        import pyautogui
    except ImportError:
        return False, "pyautogui is not installed.\n\nRun: pip install pyautogui"

    vscode_window = _find_vscode_window()
    if not vscode_window:
        return False, "Could not find VS Code window.\n\nMake sure VS Code is open and try again."

    try:
        if vscode_window.isMinimized:
            vscode_window.restore()
            time.sleep(0.5)
        vscode_window.activate()
    except Exception:
        pass

    time.sleep(0.8)
    if not _window_is_foreground(vscode_window):
        return False, "Could not bring VS Code to the foreground; nothing was typed."
    from pocket_desk_agent.automation_utils import press_key, send_hotkey, write_text

    send_hotkey(pyautogui, "ctrl", "shift", "p")
    time.sleep(0.7)
    send_hotkey(pyautogui, "ctrl", "a")
    time.sleep(0.2)
    # Ctrl+A also selects the palette's ">" prefix, and typing over it turns
    # the palette into Quick Open (file search). Type the prefix back.
    write_text(pyautogui, ">" + command_text, interval=0.04)
    time.sleep(0.5)
    if not _window_is_foreground(vscode_window):
        return False, "VS Code lost focus before the command could run; press Esc in VS Code."
    press_key(pyautogui, "enter")
    time.sleep(0.5)

    return True, ""


def _discover_candidate_folders(limit: int = _FOLDER_SCAN_LIMIT) -> list[str]:
    """Return likely workspace folders from approved roots and common dev locations."""
    from pocket_desk_agent.handlers._shared import file_manager

    seed_paths = list(getattr(Config, "APPROVED_DIRECTORIES", []))
    common = [
        str(Path.home()),
        str(Path.home() / "Downloads"),
        str(Path.home() / "Desktop"),
        str(Path.home() / "Documents"),
        os.path.expandvars(r"%USERPROFILE%\source"),
        os.path.expandvars(r"%USERPROFILE%\repos"),
    ]
    for candidate in common:
        if os.path.isdir(candidate) and candidate not in seed_paths:
            seed_paths.append(candidate)

    folders: list[str] = []
    seen: set[str] = set()
    for root in seed_paths:
        root_path = Path(os.path.expandvars(root)).expanduser()
        if not root_path.is_dir():
            continue

        normalized_root = str(root_path.resolve())
        if not file_manager._is_safe_path(Path(normalized_root)):
            continue
        if normalized_root not in seen:
            seen.add(normalized_root)
            folders.append(normalized_root)
            if len(folders) >= limit:
                break

        try:
            for entry in os.scandir(normalized_root):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                normalized_subdir = str(Path(entry.path).expanduser().resolve())
                if not file_manager._is_safe_path(Path(normalized_subdir)):
                    continue
                if normalized_subdir in seen:
                    continue
                seen.add(normalized_subdir)
                folders.append(normalized_subdir)
                if len(folders) >= limit:
                    return folders
        except PermissionError:
            continue

    return folders[:limit]


def resolve_workspace_folder(query: str) -> tuple[bool, str]:
    """Resolve a folder path or folder name to one safe workspace path."""
    from pocket_desk_agent.handlers._shared import file_manager

    raw_query = query.strip()
    if not raw_query:
        return False, "Please provide a folder path or folder name."

    direct_path = Path(os.path.expandvars(raw_query)).expanduser()
    # Only an absolute path is taken literally. A bare name like "src" would
    # otherwise resolve against the bot process's own working directory and
    # pick an unrelated folder instead of searching the approved directories.
    if direct_path.is_absolute() and direct_path.is_dir():
        if file_manager._is_safe_path(direct_path):
            return True, str(direct_path.resolve())
        return False, f"Access denied: {direct_path} is outside the approved directories."

    folders = _discover_candidate_folders()
    lowered_query = raw_query.lower()
    exact_matches = [
        folder for folder in folders
        if lowered_query == os.path.basename(folder).lower() or lowered_query == folder.lower()
    ]
    matches = exact_matches or [
        folder for folder in folders
        if lowered_query in os.path.basename(folder).lower() or lowered_query in folder.lower()
    ]

    if not matches:
        return False, f"No folder matched '{raw_query}'."
    if len(matches) == 1:
        return True, matches[0]

    preview = "\n".join(f"- {path}" for path in matches[:6])
    if len(matches) > 6:
        preview += "\n- ..."
    return False, f"Multiple folders matched '{raw_query}'. Please be more specific.\n\n{preview}"


def launch_browser(browser_key: str) -> tuple[bool, str]:
    """Open a supported browser in a maximized window."""
    browser = browser_key.strip().lower()
    if browser not in _BROWSER_LABELS:
        supported = ", ".join(sorted(_BROWSER_LABELS))
        return False, f"Unsupported browser '{browser_key}'. Choose one of: {supported}."

    exe_path = next((path for path in _BROWSER_PATHS.get(browser, []) if os.path.exists(path)), None)
    label = _BROWSER_LABELS[browser]

    try:
        if exe_path:
            subprocess.Popen([exe_path, "--start-maximized"], shell=False)
        else:
            subprocess.Popen(f'start /max "" {_BROWSER_FALLBACK_NAMES[browser]}', shell=True)
        return True, f"Opening {label} in a maximized window."
    except Exception as exc:
        logger.error("Failed to open browser %s: %s", browser, exc, exc_info=True)
        return False, f"Failed to open {label}: {exc}"


def _safe_workspace_folder(folder_path: str) -> tuple[bool, str]:
    """Resolve ``folder_path`` and confirm it is an approved, existing folder."""
    from pocket_desk_agent.handlers._shared import file_manager

    target_path = Path(os.path.expandvars(folder_path)).expanduser()
    if not target_path.is_dir():
        return False, f"Folder not found: {target_path}"
    target = str(target_path.resolve())
    if not file_manager._is_safe_path(Path(target)):
        return False, f"Access denied: {target} is outside the approved directories."
    return True, target


def open_folder_in_vscode(folder_path: str) -> tuple[bool, str]:
    """Open an approved folder in VS Code by starting Code.exe with the folder."""
    from pocket_desk_agent.ide_launcher import launch_ide

    ok, target = _safe_workspace_folder(folder_path)
    if not ok:
        return False, target
    return launch_ide("vscode", target)


def open_folder_in_antigravity(folder_path: str) -> tuple[bool, str]:
    """Open an approved folder in Antigravity by starting Antigravity.exe with the folder."""
    from pocket_desk_agent.ide_launcher import launch_ide

    ok, target = _safe_workspace_folder(folder_path)
    if not ok:
        return False, target
    return launch_ide("antigravity", target)


# How long to wait for the Claude CLI window, and then for Claude Code to be
# ready for input after the window appears.
_CLAUDE_CLI_WINDOW_WAIT_SECS = 20
_CLAUDE_CLI_READY_WAIT_SECS = 6.0


def _claude_cli_env() -> dict[str, str]:
    """Environment for the Claude CLI console.

    Claude Code normally rewrites the terminal title while it works, which
    made the "Claude CLI" window impossible to find again for /claudeclisend.
    """
    env = dict(os.environ)
    env["CLAUDE_CODE_DISABLE_TERMINAL_TITLE"] = "1"
    return env


def _find_and_focus_claude_cli_window():
    """Return the focused Claude CLI window, or None when there isn't one."""
    import pygetwindow as _gw

    for window in _gw.getAllWindows():
        if _is_claude_cli_window(window) and _focus_claude_cli_window(window):
            return window
    return None


def _paste_into_focused_window(window, text: str) -> bool:
    """Paste ``text`` and press Enter, only if ``window`` is still in front.

    Pasting (rather than typing) keeps non-English text and emoji intact;
    pyautogui.write silently drops any character outside plain ASCII.
    """
    import pyautogui
    import pyperclip

    from pocket_desk_agent.automation_utils import press_key, send_hotkey

    if not _window_is_foreground(window):
        return False
    pyperclip.copy(text)
    time.sleep(0.2)
    send_hotkey(pyautogui, "ctrl", "v")
    time.sleep(0.4)
    if not _window_is_foreground(window):
        return False
    press_key(pyautogui, "enter")
    return True


def launch_claude_cli(folder_path: str, initial_prompt: str = "") -> tuple[bool, str]:
    """Open Claude CLI in a folder and optionally send an initial prompt."""
    ok, target = _safe_workspace_folder(folder_path)
    if not ok:
        return False, target
    if platform.system() != "Windows":
        return False, "Claude CLI launching is currently only supported on Windows."

    def launch_and_type() -> None:
        try:
            # CREATE_NEW_CONSOLE: without it a bot running in a terminal would
            # start Claude inside its own console instead of a new window.
            subprocess.Popen(
                ["cmd.exe", "/k", "title Claude CLI && claude"],
                cwd=target,
                env=_claude_cli_env(),
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            if not initial_prompt:
                return

            window = None
            deadline = time.monotonic() + _CLAUDE_CLI_WINDOW_WAIT_SECS
            while window is None and time.monotonic() < deadline:
                time.sleep(1.0)
                window = _find_and_focus_claude_cli_window()

            if window is None:
                logger.error("Could not find Claude CLI window to send the first prompt")
                return

            # Claude Code needs a few seconds to start; typing earlier loses the text.
            time.sleep(_CLAUDE_CLI_READY_WAIT_SECS)
            if not _focus_claude_cli_window(window) or not _paste_into_focused_window(
                window, initial_prompt
            ):
                logger.error("Claude CLI window lost focus; first prompt not sent")
        except Exception as exc:
            logger.error("Error launching Claude CLI in %s: %s", target, exc, exc_info=True)

    threading.Thread(target=launch_and_type, daemon=True).start()
    if initial_prompt:
        return True, (
            f"Claude CLI opened in:\n`{target}`\n\nThe first prompt will be sent once it starts. "
            "If Claude asks whether to trust this folder, answer it, then use /claudeclisend."
        )
    return True, f"Claude CLI opened in:\n`{target}`"


def send_prompt_to_claude_cli(prompt: str) -> tuple[bool, str]:
    """Send a prompt to the open Claude CLI window."""
    if platform.system() != "Windows":
        return False, "This feature is only supported on Windows."

    message = prompt.strip()
    if not message:
        return False, "Please provide a prompt to send to Claude CLI."

    try:
        import pyautogui  # noqa: F401
        import pygetwindow  # noqa: F401
        import pyperclip  # noqa: F401
    except ImportError as exc:
        return False, f"Missing dependency: {exc}"

    window = _find_and_focus_claude_cli_window()
    if window is None:
        return False, (
            "Could not find the open Claude CLI window. Run /claudecli first. "
            "(Windows opened before this update may have been renamed by Claude Code; "
            "close them and start a new one with /claudecli.)"
        )
    try:
        if _paste_into_focused_window(window, message):
            return True, "Follow-up prompt sent to Claude CLI."
    except Exception as exc:
        logger.error("Sending to Claude CLI failed: %s", exc, exc_info=True)
    return False, "The Claude CLI window lost focus, so nothing was sent."


def find_antigravity_window():
    """Find Antigravity desktop window and restore if minimized."""
    if not PYWINAUTO_AVAILABLE:
        return None
    _load_win_deps()

    try:
        # Match on the title, but never a browser tab or terminal that merely
        # mentions "Antigravity" — keystrokes would go to the wrong app.
        candidates = [
            title for title in gw.getAllTitles()
            if "antigravity" in title.lower() and not title_looks_like_browser_or_terminal(title)
        ]
        # Prefer the exact "Antigravity" title, then the first remaining candidate.
        candidates.sort(key=lambda title: title.strip() != "Antigravity")
        for title in candidates:
            matching = [
                w for w in gw.getWindowsWithTitle(title) if w.title == title and window_is_from(w, "antigravity")
            ]
            if matching:
                return matching[0]
        return None
    except Exception as e:
        logger.error(f"Error finding Antigravity window: {e}")
        return None


def _wait_for_window(find_window, timeout_secs: float):
    """Poll ``find_window`` until it returns a window or the timeout passes."""
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        window = find_window()
        if window:
            return window
        time.sleep(1.0)
    return None


def open_antigravity_app() -> tuple[bool, str]:
    """Focus Antigravity if it is open, otherwise start it and confirm a window appears."""
    from pocket_desk_agent.ide_launcher import find_ide_executable, ide_launch_args

    if platform.system() != "Windows":
        return False, "/openantigravity is currently only supported on Windows."

    window = find_antigravity_window() if PYWINAUTO_AVAILABLE else None
    if window:
        try:
            if window.isMinimized:
                window.restore()
                time.sleep(0.5)
            window.activate()
            time.sleep(0.3)
            return True, "Antigravity is now in front."
        except Exception as exc:
            logger.warning("Failed to bring Antigravity to front, starting it instead: %s", exc)

    exe = find_ide_executable("antigravity")
    if exe is not None:
        try:
            subprocess.Popen(ide_launch_args("antigravity", exe), shell=False, close_fds=True)
        except OSError as exc:
            return False, f"Could not start Antigravity ({exe}): {exc}"
    else:
        # "start" never reports a missing protocol handler, so only use it as a
        # last resort and confirm the result by looking for the window.
        subprocess.Popen('start "" antigravity://', shell=True)

    if not PYWINAUTO_AVAILABLE:
        return True, "Asked Windows to start Antigravity (window check unavailable without pywinauto)."

    if _wait_for_window(find_antigravity_window, 15):
        return True, "Antigravity is open."
    if exe is None:
        return False, (
            "Could not find Antigravity. Install it, or set ANTIGRAVITY_PATH in your "
            "Pocket Desk Agent config to the full path of Antigravity.exe."
        )
    return False, f"Started {exe}, but no Antigravity window appeared within 15 seconds."


async def openantigravity_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /openantigravity command - open Antigravity desktop app or restore if minimized."""
    if not update.message:
        return

    await update.message.reply_text("Opening Antigravity...")
    success, message = await asyncio.to_thread(open_antigravity_app)
    await update.message.reply_text(message)
    if not success:
        logger.warning("openantigravity failed: %s", message)


async def openclaudeinvscode_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /openclaudeinvscode command - run Claude Code: Open in VS Code."""
    if not update.message:
        return

    await update.message.reply_text("Opening Claude Code in VS Code...")

    try:
        success, error_message = await asyncio.to_thread(
            _run_vscode_palette_command, "Claude Code: Open"
        )
        if not success:
            await update.message.reply_text(f"{error_message}")
            return

        await update.message.reply_text(
            "Sent `Claude Code: Open` to the VS Code command palette.",
            parse_mode="Markdown",
        )
        logger.info("Executed Claude Code: Open in VS Code")
    except Exception as e:
        await update.message.reply_text(f"Error opening Claude Code in VS Code: {str(e)}")
        logger.error(f"Error in openclaudeinvscode_command: {e}", exc_info=True)


async def claudecli_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /claudecli - open directly when a folder arg resolves, else show picker."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    prompt = " ".join(context.args) if context.args else ""

    await update.message.reply_text("Scanning folders for Claude CLI...")

    try:
        if context.args:
            folder_query = context.args[0].strip()
            if folder_query:
                resolved, payload = resolve_workspace_folder(folder_query)
                normalized_query = folder_query.lower()
                resolved_name = os.path.basename(payload).lower() if resolved else ""
                is_explicit_dir = Path(os.path.expandvars(folder_query)).expanduser().is_dir()
                if resolved and (
                    is_explicit_dir
                    or normalized_query == resolved_name
                    or normalized_query == payload.lower()
                ):
                    direct_prompt = " ".join(context.args[1:]).strip()
                    await update.message.reply_text(
                        f"Opening Claude CLI in `{payload}`...",
                        parse_mode="Markdown",
                    )
                    success, message = launch_claude_cli(payload, direct_prompt)
                    await update.message.reply_text(message, parse_mode="Markdown")
                    if not success:
                        logger.warning("claudecli direct launch failed: %s", message)
                    return

        folders = _discover_candidate_folders(limit=_FOLDER_SCAN_LIMIT)
        if not folders:
            await update.message.reply_text(
                "No folders found.\n\n"
                "Check that APPROVED_DIRECTORIES is configured in your Pocket Desk Agent config."
            )
            return

        list_id = folder_lists.add(user_id, [(path, prompt) for path in folders])

        keyboard = []
        for i, path in enumerate(folders):
            label = f"Folder: {os.path.basename(path) or path}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"claudecli_{i}_{list_id}")])

        message_text = f"*Select a repo to open in Claude CLI:*\n\n_{len(folders)} folder(s) found_"
        if prompt:
            message_text += f"\n\n*Prompt to send:* `{prompt}`"

        await update.message.reply_text(
            message_text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    except Exception as exc:
        await update.message.reply_text(f"Error listing folders: {exc}")
        logger.error("Error in claudecli_command: %s", exc, exc_info=True)

async def claudeclisend_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /claudeclisend - type a followup prompt into the open Claude CLI window."""
    if not update.message:
        return

    prompt = " ".join(context.args)
    if not prompt:
        await update.message.reply_text(
            "Please provide a prompt.\n"
            "Example: `/claudeclisend expand on that last explanation`",
            parse_mode="Markdown",
        )
        return

    await update.message.reply_text("Sending follow-up to Claude CLI...")

    success, message = await asyncio.to_thread(send_prompt_to_claude_cli, prompt)
    await update.message.reply_text(message)
    if not success:
        logger.warning("claudeclisend failed: %s", message)

async def antigravityopenfolder_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /antigravityopenfolder - open a folder in Antigravity (path or picker)."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    await update.message.reply_text("Scanning folders...")

    try:
        if context.args:
            query = " ".join(context.args).strip()
            resolved, payload = resolve_workspace_folder(query)
            if not resolved:
                await update.message.reply_text(payload)
                return

            await update.message.reply_text(
                f"Opening `{payload}` in Antigravity...",
                parse_mode="Markdown",
            )
            success, message = await asyncio.to_thread(open_folder_in_antigravity, payload)
            await update.message.reply_text(message, parse_mode="Markdown")
            if not success:
                logger.warning("antigravityopenfolder direct launch failed: %s", message)
            return

        folders = _discover_candidate_folders(limit=_FOLDER_SCAN_LIMIT)
        if not folders:
            await update.message.reply_text(
                "No folders found.\n\n"
                "Check that APPROVED_DIRECTORIES is configured in your Pocket Desk Agent config."
            )
            return

        list_id = folder_lists.add(user_id, folders)

        keyboard = []
        for i, path in enumerate(folders):
            label = f"Folder: {os.path.basename(path) or path}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"openfolder_{i}_{list_id}")])

        await update.message.reply_text(
            f"*Select a folder to open in Antigravity:*\n\n_{len(folders)} folder(s) found_",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    except Exception as exc:
        await update.message.reply_text(f"Error listing folders: {exc}")
        logger.error("Error in antigravityopenfolder_command: %s", exc, exc_info=True)

async def openbrowser_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /openbrowser - open requested browser directly or show picker keyboard."""
    if not update.message:
        return

    if context.args:
        success, message = launch_browser(context.args[0])
        await update.message.reply_text(message)
        if not success:
            logger.warning("openbrowser direct launch failed: %s", message)
        return

    keyboard = []
    for key, paths in _BROWSER_PATHS.items():
        installed = any(os.path.exists(p) for p in paths)
        if installed or key in {"edge", "chrome"}:
            label = _BROWSER_LABELS.get(key, key.title())
            keyboard.append([InlineKeyboardButton(label, callback_data=f"browser_{key}")])

    if not keyboard:
        await update.message.reply_text("No supported browsers detected on this system.")
        return

    await update.message.reply_text(
        "*Which browser would you like to open?*\n\n"
        "_The selected browser will open maximized._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )





