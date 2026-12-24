"""Claude desktop automation command handlers."""

import logging
import os
import platform
import re
import subprocess
import asyncio
import time
from telegram import Update
from telegram.ext import ContextTypes

from pocket_desk_agent.handlers._shared import (
    PYWINAUTO_AVAILABLE,
)

# Lazy-loaded on first call to _load_win_deps() to avoid ~15-20 MB at startup.
Application = None
send_keys = None
gw = None
ImageGrab = None


def _load_win_deps():
    """Load Windows UI automation modules on first use (cached after that)."""
    global Application, send_keys, gw, ImageGrab
    if gw is not None:
        return
    from pywinauto import Application as _App
    from pywinauto.keyboard import send_keys as _sk
    import pygetwindow as _gw
    from PIL import ImageGrab as _ig
    Application = _App
    send_keys = _sk
    gw = _gw
    ImageGrab = _ig

from pocket_desk_agent.window_utils import (
    WEB_APP_BROWSERS,
    bring_window_to_front,
    is_console_window,
    title_looks_like_browser_or_terminal,
    window_is_from,
    window_program,
)

logger = logging.getLogger(__name__)


_CLAUDE_DESKTOP_AUMID_FALLBACK = "AnthropicPBC.Claude_jh5q8rxbfr2da!Claude"
_CLAUDE_WINDOW_WAIT_SECS = 15


def _claude_desktop_exe_candidates() -> list[str]:
    """Places the Claude desktop app is installed by its different installers."""
    paths = []
    override = os.getenv("CLAUDE_DESKTOP_PATH", "").strip()
    if override:
        paths.append(os.path.expandvars(override))
    paths += [
        # Classic per-user installer (Squirrel): a launcher stub at the root.
        os.path.expandvars(r"%LOCALAPPDATA%\AnthropicClaude\claude.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Claude\Claude.exe"),
        os.path.expandvars(r"%PROGRAMFILES%\Claude\Claude.exe"),
        os.path.expandvars(r"%PROGRAMFILES(X86)%\Claude\Claude.exe"),
    ]
    return paths


def _claude_desktop_app_ids() -> list[str]:
    """Start-menu app IDs named Claude (covers the Microsoft Store/MSIX install)."""
    ids: list[str] = []
    try:
        result = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                "Get-StartApps | Where-Object { $_.Name -eq 'Claude' } | "
                "ForEach-Object { $_.AppID }",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in (result.stdout or "").splitlines():
            app_id = line.strip()
            # Only packaged-app IDs ("Family!App") go to shell:AppsFolder.
            if app_id and "!" in app_id and app_id not in ids:
                ids.append(app_id)
    except Exception as exc:
        logger.debug("Get-StartApps lookup failed: %s", exc)
    if _CLAUDE_DESKTOP_AUMID_FALLBACK not in ids:
        ids.append(_CLAUDE_DESKTOP_AUMID_FALLBACK)
    return ids


def _wait_for_claude_window(timeout_secs: float):
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        window = find_claude_window()
        if window:
            return window
        time.sleep(1.0)
    return None


def launch_claude_desktop():
    """Focus the Claude desktop app, starting it if needed.

    Returns ``(window_or_None, message)``. Success is only reported once a
    Claude window is actually found; the old code reported success after
    ``start claude://``, which never fails even when nothing opens.
    """
    window = find_claude_window()
    if window:
        return window, "Claude desktop app is now in front."

    exe = next((path for path in _claude_desktop_exe_candidates() if os.path.isfile(path)), None)
    if exe:
        try:
            subprocess.Popen([exe], close_fds=True)
        except OSError as exc:
            logger.warning("Starting Claude from %s failed: %s", exe, exc)
        else:
            window = _wait_for_claude_window(_CLAUDE_WINDOW_WAIT_SECS)
            if window:
                return window, f"Claude desktop app opened ({exe})."

    for app_id in _claude_desktop_app_ids():
        try:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
        except OSError as exc:
            logger.warning("Starting Claude via %s failed: %s", app_id, exc)
            continue
        window = _wait_for_claude_window(_CLAUDE_WINDOW_WAIT_SECS)
        if window:
            return window, "Claude desktop app opened."

    return None, (
        "Could not open the Claude desktop app. Make sure it is installed, or set "
        "CLAUDE_DESKTOP_PATH in your Pocket Desk Agent config to the full path of Claude's .exe."
    )


async def openclaude_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /openclaude command - open Claude desktop app or restore if minimized."""
    if not update.message:
        return

    system = platform.system()
    if system == "Darwin":
        subprocess.Popen(["open", "-a", "Claude"])
        await update.message.reply_text("✅ Asked macOS to open the Claude desktop app.")
        return
    if system != "Windows":
        # There is no Claude desktop app for Linux. Running `claude` here would
        # spawn the CLI with no terminal, exit at once, and still report success.
        await update.message.reply_text(
            "ℹ️ The Claude desktop app isn't available on Linux.\n\n"
            "Use /claudecli to work with Claude CLI instead."
        )
        return
    if not PYWINAUTO_AVAILABLE:
        await update.message.reply_text(
            "❌ pywinauto is not installed, so I can't find or check the Claude window."
        )
        return

    await update.message.reply_text("🚀 Opening Claude desktop app...")
    window, message = await asyncio.to_thread(open_claude_in_front)
    await update.message.reply_text(("✅ " if window else "❌ ") + message)


# Windows whose title merely *contains* "Claude" but which are not the Claude
# desktop app (browsers, IDEs, the terminal the bot itself opens for /claudecli)
# are left out: a prompt typed into one would go to the wrong application.
def pick_claude_window_title(titles) -> str | None:
    """Choose the Claude desktop window title from all open window titles.

    Prefers the exact title "Claude"; otherwise a title that starts with
    "Claude" and isn't a browser/IDE/terminal window. Returns None when no
    title qualifies. See :func:`names_a_claude_chat` for the other form.
    """
    candidates = [
        title for title in titles
        # "Claude", "Claude (Beta)", "Claude - a chat", but not "CLAUDE.md - Notepad".
        if title and re.match(r"claude(?![\w.])", title.strip(), re.IGNORECASE)
        and not title_looks_like_browser_or_terminal(title) and "visual studio code" not in title.lower()
    ]
    for title in candidates:
        if title.strip() == "Claude":
            return title
    return candidates[0] if candidates else None


def names_a_claude_chat(title: str) -> bool:
    """True for "<chat name> — Claude", which the desktop app shows with a chat open.

    The chat's name can hold any word, and another program's window can end the
    same way, so the caller has to check that the window belongs to Claude.
    """
    return bool(re.search(r"\s[\u2014\u2013-]\s+Claude$", (title or "").strip()))


def _claude_app_window(titles):
    """The window that Claude's own program shows, whatever chat is open in it, or None."""
    titles = [title for title in titles if names_a_claude_chat(title) or pick_claude_window_title([title])]
    for title in sorted(titles, key=lambda title: title.strip() != "Claude"):
        for window in gw.getWindowsWithTitle(title):
            if window.title == title and window_program(window) == "claude" and not is_console_window(window):
                return window
    return None


def find_claude_window():
    """Find Claude desktop window and restore if minimized."""
    if not PYWINAUTO_AVAILABLE:
        return None
    _load_win_deps()

    try:
        titles = list(dict.fromkeys(gw.getAllTitles()))
        # The app itself comes first: Claude's website installed as an app has
        # the plain title, while the app shows "<chat name> — Claude".
        window = _claude_app_window(titles)
        chosen_title = pick_claude_window_title(titles) if window is None else None
        if chosen_title is not None:
            # getWindowsWithTitle matches by substring, so re-check equality.
            matching = [
                w for w in gw.getWindowsWithTitle(chosen_title)
                if w.title == chosen_title and window_is_from(w, "claude", *WEB_APP_BROWSERS) and not is_console_window(w)
            ]
            if matching:
                window = matching[0]
                logger.info(f"Found Claude window with title: {chosen_title}")

        if window:
            # The window is the answer even when Windows won't bring it forward;
            # whoever types into it checks again that it's in front.
            if window.isMinimized or not window.isActive:
                bring_window_to_front(window)
            return window
        
        return None
    except Exception as e:
        logger.error(f"Error finding Claude window: {e}")
        return None


def _bring_to_front(window) -> bool:
    """Restore a minimized Claude window and activate it. Returns success."""
    return bring_window_to_front(window)


def open_claude_in_front():
    """Open Claude desktop if needed and bring it to the front: (window, message)."""
    window, message = launch_claude_desktop()
    if window is not None and not _bring_to_front(window):
        message = "Claude desktop is open, but Windows didn't let me bring it to the front."
    return window, message


def ensure_claude_open():
    """Ensure Claude desktop is open, visible, and return the window (or None)."""
    if not PYWINAUTO_AVAILABLE or platform.system() != "Windows":
        return find_claude_window()
    window, message = open_claude_in_front()
    if window is None:
        logger.error(message)
    return window


def capture_claude_screenshot():
    """Capture screenshot of Claude window."""
    _load_win_deps()
    try:
        window = find_claude_window()
        if not window:
            return None
        
        if not bring_window_to_front(window):
            logger.warning("Claude couldn't be brought to the front for its screenshot")
            return None
        time.sleep(0.5)

        from pocket_desk_agent.automation_utils import grab_region, photo_bytes

        return photo_bytes(grab_region((window.left, window.top, window.width, window.height)))
    except Exception as e:
        logger.error(f"Error capturing screenshot: {e}")
        return None




async def claudescreen_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /claudescreen command - get screenshot of Claude desktop."""
    if not update.message:
        return
    
    if not PYWINAUTO_AVAILABLE:
        await update.message.reply_text(
            "❌ pywinauto is not available.\n"
            "This feature only works on Windows with pywinauto installed."
        )
        return
    
    await update.message.reply_text("📸 Capturing Claude desktop screenshot...")
    
    try:
        # Ensure Claude is open
        window = await asyncio.to_thread(ensure_claude_open)
        if not window:
            await update.message.reply_text("❌ Could not open or find Claude desktop app.")
            return
        
        # Capture screenshot
        screenshot = await asyncio.to_thread(capture_claude_screenshot)
        
        if screenshot:
            await update.message.reply_photo(
                photo=screenshot,
                caption="📸 Claude Desktop Screenshot"
            )
            logger.info("Sent Claude desktop screenshot")
        else:
            await update.message.reply_text("❌ Failed to capture screenshot.")
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error capturing screenshot: {str(e)}")
        logger.error(f"Error in claudescreen_command: {e}")


# ── Claude composer input helpers ────────────────────────────────────────────
# Kept because /claudeschedule (scheduling.py) and recipe "claude_prompt" steps
# (workflow_recipes.py) drive Claude's desktop composer via send_prompt_to_claude.

# Composer-input hint terms used by the OCR fallback in _click_claude_input.
_INPUT_HINT_TERMS = (
    "reply", "todo", "ask", "type", "message", "chat",
    "prompt", "command", "describe", "task", "question",
    # New-chat placeholder: "How can I help you today?"
    "help", "today",
)
_INPUT_PLACEHOLDER_TERMS = ("type", "/", "command")


def _configure_tesseract():
    """Import pytesseract and configure a common Windows binary path if present."""
    try:
        import pytesseract
    except Exception:
        return None

    if platform.system() == "Windows":
        tesseract_paths = [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
        ]
        for path in tesseract_paths:
            if os.path.exists(path):
                pytesseract.pytesseract.tesseract_cmd = path
                break
    return pytesseract


CLAUDE_COMPOSER_NAME = "Prompt"


def _focus_claude_input_via_agent_desktop() -> bool:
    """Click Claude's composer (the "Prompt" text field) through agent-desktop, when installed."""
    from pocket_desk_agent import agent_desktop

    if not agent_desktop.is_available():
        return False
    # Claude Desktop names its composer "Prompt" (agent-desktop 1.4.1, Windows).
    # Other text fields (sidebar search, find bar) can be open at the same time,
    # so match that name first and only fall back to "the one text field".
    every = agent_desktop.find_elements("Claude", role="textfield", limit=0)
    fields = [field for field in every if field.name.strip().lower() == CLAUDE_COMPOSER_NAME.lower()] or every
    if len(fields) != 1:
        return False
    # Headed: the prompt is pasted with the keyboard next, so the composer
    # must really have keyboard focus (the window is already in front).
    ok, error = agent_desktop.click(fields[0].ref, headed=True)
    if not ok:
        logger.info("agent-desktop could not focus the Claude composer: %s", error)
        return False
    time.sleep(0.3)
    logger.info("Focused Claude input via agent-desktop")
    return True


def _click_claude_input(window, pyautogui) -> None:
    """Focus Claude's composer input using agent-desktop/UIA/OCR fallbacks."""
    if _focus_claude_input_via_agent_desktop():
        return
    if PYWINAUTO_AVAILABLE:
        try:
            _load_win_deps()
            # Bind to the exact window we located. A title regex also matches
            # browser tabs and terminals, and a click_input on e.g. a browser's
            # address bar would paste the prompt there.
            handle = getattr(window, "_hWnd", None)
            if handle is not None:
                app = Application(backend="uia").connect(handle=int(handle))
                claude_window = app.window(handle=int(handle))
            else:
                app = Application(backend="uia").connect(title_re=r"^Claude$")
                claude_window = app.window(title_re=r"^Claude$")
            for spec in (
                {
                    "title_re": r".*[Tt]ype\s*/\s*for\s*[Cc]ommand.*",
                    "control_type": "Text",
                },
                {
                    "title_re": r".*[Tt]ype\s*/\s*for\s*[Cc]ommand.*",
                    "control_type": "Edit",
                },
                {
                    "title_re": r".*[Tt]ype\s*/\s*for\s*[Cc]ommand.*",
                    "control_type": "Document",
                },
                {"title_re": ".*(How can I help|Reply to Claude|Message Claude).*", "control_type": "Edit"},
                {"title_re": ".*(How can I help|Reply to Claude|Message Claude).*", "control_type": "Group"},
                {"control_type": "Edit", "found_index": 0},
                # A bare Document is the whole web page; clicking it lands in
                # the middle of the conversation, not in the composer.
                {"title_re": ".*(Ask|Message|Prompt|Chat|Reply|Describe|Task|Question).*", "control_type": "Edit"},
            ):
                try:
                    control = claude_window.child_window(**spec)
                    control.click_input()
                    time.sleep(0.4)
                    logger.info("Focused Claude input via pywinauto: %s", spec)
                    return
                except Exception:
                    continue
        except Exception as exc:
            logger.warning("pywinauto input focus failed: %s", exc)

    pytesseract = _configure_tesseract()
    if pytesseract:
        try:
            # Lower half: a new chat shows its composer mid-window, not at the bottom.
            bottom_height = max(180, int(window.height * 0.5))
            screenshot = pyautogui.screenshot(
                region=(
                    window.left,
                    window.top + window.height - bottom_height,
                    window.width,
                    bottom_height,
                )
            )
            text_data = pytesseract.image_to_data(screenshot, output_type=pytesseract.Output.DICT)
            line_words: list[tuple[str, int, int, int, int]] = []
            for index, raw_word in enumerate(text_data["text"]):
                word = (raw_word or "").strip().lower()
                if not word:
                    continue
                left = int(text_data["left"][index])
                top = int(text_data["top"][index])
                width = int(text_data["width"][index])
                height = int(text_data["height"][index])
                line_words.append((word, left, top, width, height))

            # First pass: look for the exact placeholder phrase ("Type / for command").
            line_words.sort(key=lambda item: (item[2], item[1]))
            phrase_found = False
            for index in range(len(line_words)):
                word = line_words[index][0]
                if "type" not in word:
                    continue
                window_slice = line_words[index : index + 6]
                sequence = " ".join(item[0] for item in window_slice)
                if "/" not in sequence or "command" not in sequence:
                    continue
                phrase_left = min(item[1] for item in window_slice)
                phrase_top = min(item[2] for item in window_slice)
                phrase_right = max(item[1] + item[3] for item in window_slice)
                phrase_bottom = max(item[2] + item[4] for item in window_slice)
                click_x = window.left + ((phrase_left + phrase_right) // 2)
                # Click inside the textbox body (slightly below placeholder text baseline).
                click_y = window.top + window.height - bottom_height + phrase_bottom + max(
                    18,
                    int((phrase_bottom - phrase_top) * 0.8),
                )
                click_y = min(window.top + window.height - 20, click_y)
                pyautogui.click(click_x, click_y)
                time.sleep(0.4)
                logger.info(
                    "Focused Claude input via OCR placeholder phrase at (%s, %s)",
                    click_x,
                    click_y,
                )
                phrase_found = True
                break

            if phrase_found:
                return

            best_match = None
            for index, raw_word in enumerate(text_data["text"]):
                word = (raw_word or "").strip().lower()
                if not word:
                    continue
                term_score = 0
                if any(term in word for term in _INPUT_HINT_TERMS):
                    term_score += 2
                if any(term in word for term in _INPUT_PLACEHOLDER_TERMS):
                    term_score += 4
                if term_score == 0:
                    continue

                top = text_data["top"][index]
                height = text_data["height"][index]
                x = text_data["left"][index] + (text_data["width"][index] // 2) + window.left
                y = (
                    top
                    + (height // 2)
                    + window.top
                    + window.height
                    - bottom_height
                )
                # Favor words lower in the detected composer strip to avoid sidebar/header labels.
                vertical_score = y - window.top
                score = (term_score * 10000) + vertical_score
                if best_match is None or score > best_match[0]:
                    best_match = (score, x, y, word)

            if best_match:
                _, x, y, word = best_match
                pyautogui.click(x, y)
                time.sleep(0.4)
                logger.info("Focused Claude input via OCR term '%s' at (%s, %s)", word, x, y)
                return
        except Exception as exc:
            logger.warning("OCR input focus failed: %s", exc)

    # Coordinate fallback: click likely composer positions above the bottom bar.
    candidate_points = (
        (window.left + (window.width // 2), window.top + int(window.height * 0.86)),
        (window.left + (window.width // 2), window.top + int(window.height * 0.82)),
        (window.left + (window.width // 2), window.top + int(window.height * 0.78)),
    )
    for x, y in candidate_points:
        pyautogui.click(x, y)
        time.sleep(0.2)
    logger.info("Focused Claude input via coordinate fallback near composer area")


def _require_foreground(window) -> None:
    """Raise unless ``window`` is the foreground window (Windows only).

    Without a native handle (non-Windows or a stub window) there is nothing
    to verify, so the check is skipped.
    """
    handle = getattr(window, "_hWnd", None)
    if handle is None:
        return
    from pocket_desk_agent.window_utils import activate_window, foreground_window_handle

    if foreground_window_handle() == int(handle):
        return
    if activate_window(int(handle)) and foreground_window_handle() == int(handle):
        return
    raise RuntimeError(
        "The Claude window could not be brought to the foreground; not sending the "
        "prompt so it isn't typed into another application."
    )


def send_prompt_to_claude(window, prompt: str, *, submit: bool = True) -> None:
    """Focus Claude input, paste prompt text, and optionally submit."""
    import pyautogui
    import pyperclip

    _require_foreground(window)
    _click_claude_input(window, pyautogui)
    # Ctrl+V + Enter in the wrong window would paste (and run) the prompt
    # there — e.g. in a terminal. Re-check right before sending keystrokes.
    _require_foreground(window)
    pyperclip.copy(prompt)
    time.sleep(0.3)
    from pocket_desk_agent.automation_utils import press_key, send_hotkey

    send_hotkey(pyautogui, "ctrl", "v")
    time.sleep(0.6)
    if submit:
        press_key(pyautogui, "enter")
        time.sleep(0.3)
