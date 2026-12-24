"""System control command handlers."""

import logging
import platform
import subprocess
import asyncio
import time
import io
import secrets
import uuid
import hashlib
import psutil
from typing import Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from pocket_desk_agent.app_catalog import build_builtin_app_catalog, resolve_app_query
from pocket_desk_agent.async_utils import spawn_background_task
from pocket_desk_agent.app_control import close_desktop_app, launch_desktop_app

from pocket_desk_agent.handlers._shared import (
    get_media_group_file_ids,
    raw_argument_text,
    record_action_if_active,
    window_lists,
    window_switch_options,
    app_selection_options,
    app_forceclose_options,
)

logger = logging.getLogger(__name__)

_privacy_mode_requested = False
_privacy_mode_changed_at: Optional[float] = None
_IMAGE_CLIPBOARD_TTL_SECONDS = 120
_global_image_clipboard_task: Optional[asyncio.Task] = None
_global_image_clipboard_generation = 0
_global_image_clipboard_hash: Optional[str] = None


def _set_privacy_mode_state(requested: bool) -> None:
    """Track the last privacy-mode state requested by the bot."""
    global _privacy_mode_requested, _privacy_mode_changed_at
    _privacy_mode_requested = requested
    _privacy_mode_changed_at = time.time()


def _format_privacy_mode_timestamp(timestamp: Optional[float]) -> str:
    """Render a human-readable timestamp for privacy mode status."""
    if timestamp is None:
        return "Never"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def _build_privacy_mode_status_text() -> str:
    """Return a status summary for privacy mode."""
    if _privacy_mode_changed_at is None:
        requested_state = "UNKNOWN (not requested yet)"
    else:
        requested_state = "ON (display-off requested)" if _privacy_mode_requested else "OFF (display wake requested)"
    changed_at = _format_privacy_mode_timestamp(_privacy_mode_changed_at)
    return (
        "Privacy mode status\n\n"
        f"Requested state: {requested_state}\n"
        f"Last changed: {changed_at}\n\n"
        "Privacy mode blanks or wakes the display without locking Windows. "
        "Manual keyboard/mouse input, monitor power buttons, or OS power settings "
        "can change the real display state after the command runs."
    )


def _set_privacy_mode_windows(enable: bool) -> tuple[bool, str]:
    """Turn the display off or wake it without locking the Windows session."""
    import ctypes

    user32 = ctypes.windll.user32
    hwnd_broadcast = 0xFFFF
    wm_syscommand = 0x0112
    sc_monitorpower = 0xF170
    if enable:
        user32.PostMessageW(hwnd_broadcast, wm_syscommand, sc_monitorpower, 2)
        _set_privacy_mode_state(True)
        logger.info("Privacy mode enabled: display power-off requested without locking")
        return (
            True,
            "🕶️ Privacy mode enabled.\n\n"
            "The display power-off was requested without locking the Windows session.\n"
            "Remote automation should keep working.\n\n"
            "Use `/privacy off` to wake the display, or touch the keyboard/mouse locally.",
        )

    # Request a monitor wake without injecting a real keystroke into the active app.
    user32.PostMessageW(hwnd_broadcast, wm_syscommand, sc_monitorpower, -1)
    _set_privacy_mode_state(False)
    logger.info("Privacy mode disabled: display wake requested")
    return (
        True,
        "💡 Privacy mode disabled.\n\n"
        "A display wake was requested without locking or logging out.\n"
        "No synthetic keypress was sent to the active app.\n\n"
        "If the monitor stays dark, wake it locally because some displays ignore software wake requests.",
    )


def _normalize_privacy_mode_action(args: list[str]) -> str:
    """Normalize privacy-mode command arguments into a supported action."""
    if not args:
        return "status"

    action = args[0].strip().lower()
    aliases = {
        "on": "on",
        "enable": "on",
        "start": "on",
        "off": "off",
        "disable": "off",
        "wake": "off",
        "stop": "off",
        "status": "status",
        "state": "status",
    }
    return aliases.get(action, "invalid")


def _new_request_id() -> str:
    """Return a unique request token for inline app-selection callbacks."""
    return uuid.uuid4().hex


def _copy_image_bytes_to_windows_clipboard(image_bytes: bytes) -> str:
    """Copy image bytes into the Windows clipboard as CF_DIB and return a digest."""
    from PIL import Image
    import win32clipboard

    with Image.open(io.BytesIO(image_bytes)) as image:
        output = io.BytesIO()
        image.convert("RGB").save(output, "BMP")
        dib_bytes = output.getvalue()[14:]
    dib_hash = hashlib.sha256(dib_bytes).hexdigest()

    last_error: Optional[Exception] = None
    for _ in range(12):
        opened = False
        try:
            win32clipboard.OpenClipboard()
            opened = True
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_bytes)
            return dib_hash
        except Exception as exc:
            last_error = exc
            time.sleep(0.05)
        finally:
            if opened:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass

    raise RuntimeError(f"Could not access Windows clipboard: {last_error}")


def _clear_windows_clipboard_if_image_hash_matches(expected_hash: str) -> bool:
    """Clear clipboard only when CF_DIB image still matches expected_hash."""
    import win32clipboard

    last_error: Optional[Exception] = None
    for _ in range(10):
        opened = False
        try:
            win32clipboard.OpenClipboard()
            opened = True
            if not win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_DIB):
                return False
            dib_bytes = win32clipboard.GetClipboardData(win32clipboard.CF_DIB)
            current_hash = hashlib.sha256(bytes(dib_bytes)).hexdigest()
            if current_hash != expected_hash:
                return False
            win32clipboard.EmptyClipboard()
            return True
        except Exception as exc:
            last_error = exc
            time.sleep(0.05)
        finally:
            if opened:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass

    raise RuntimeError(f"Could not clear Windows clipboard image: {last_error}")


async def _expire_image_clipboard_after_ttl(
    generation: int, expected_hash: str
) -> None:
    """After TTL, clear image clipboard if unchanged."""
    try:
        await asyncio.sleep(_IMAGE_CLIPBOARD_TTL_SECONDS)
        if (
            generation != _global_image_clipboard_generation
            or expected_hash != _global_image_clipboard_hash
        ):
            return
        cleared = await asyncio.to_thread(
            _clear_windows_clipboard_if_image_hash_matches, expected_hash
        )
        if cleared:
            logger.info(
                "Auto-cleared Telegram image from clipboard after %ss",
                _IMAGE_CLIPBOARD_TTL_SECONDS,
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Image clipboard auto-clear failed: %s", exc)


def _schedule_image_clipboard_expiry(expected_hash: str) -> None:
    """Schedule image clipboard auto-clear and replace any previous pending task."""
    global _global_image_clipboard_task
    global _global_image_clipboard_generation
    global _global_image_clipboard_hash

    previous = _global_image_clipboard_task
    if previous and not previous.done():
        previous.cancel()

    _global_image_clipboard_generation += 1
    current_generation = _global_image_clipboard_generation
    _global_image_clipboard_hash = expected_hash
    task = spawn_background_task(
        _expire_image_clipboard_after_ttl(current_generation, expected_hash)
    )
    _global_image_clipboard_task = task

    def _cleanup_done_callback(done_task: asyncio.Task) -> None:
        global _global_image_clipboard_task
        if (
            _global_image_clipboard_task is done_task
            and current_generation == _global_image_clipboard_generation
            and expected_hash == _global_image_clipboard_hash
        ):
            _global_image_clipboard_task = None

    task.add_done_callback(_cleanup_done_callback)


def _build_app_picker_keyboard(
    action: str,
    request_id: str,
    app_ids: dict[int, str],
) -> InlineKeyboardMarkup:
    """Return an inline keyboard for app selections."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    str(index),
                    callback_data=f"appselect_{request_id}_{action}_{index}",
                )
            ]
            for index in app_ids
        ]
    )


def offer_force_close(user_id: int, app_id: str) -> InlineKeyboardMarkup:
    """The Force close button for one app.

    It carries a short token: an app's own id can be longer than the 64 bytes
    Telegram allows, and then the whole message was refused.
    """
    token = secrets.token_hex(4)
    app_forceclose_options[user_id] = {"app_id": app_id, "token": token}
    return InlineKeyboardMarkup([[InlineKeyboardButton("Force close", callback_data=f"appforceclose:{token}")]])


def _popular_app_entries():
    """Return a short picker list of common safe apps."""
    wanted = {"chrome", "edge", "firefox", "brave", "notepad", "calculator"}
    return [entry for entry in build_builtin_app_catalog() if entry.app_id in wanted]


async def openapp_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /openapp command - search and open a safe desktop app."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "Desktop app launching is currently only supported on Windows."
        )
        return

    user_id = update.effective_user.id
    if not context.args:
        popular_entries = _popular_app_entries()
        request_id = _new_request_id()
        app_selection_options[user_id] = {
            "request_id": request_id,
            "action": "open",
            "entries": {
                index: entry.app_id for index, entry in enumerate(popular_entries, start=1)
            },
        }
        names = ", ".join(entry.display_name for entry in popular_entries)
        await update.message.reply_text(
            "Open app\n\n"
            "Use `/openapp <name>` to search installed desktop apps, or tap one of the popular options below.\n\n"
            f"Popular apps: {names}",
            parse_mode="Markdown",
            reply_markup=_build_app_picker_keyboard(
                "open",
                request_id,
                app_selection_options[user_id]["entries"],
            ),
        )
        return

    query = " ".join(context.args).strip()
    # Reading the Start Menu, starting and closing apps can take seconds.
    result = await asyncio.to_thread(resolve_app_query, query)
    if not result.matches:
        await update.message.reply_text(
            f"No launchable desktop apps matched '{query}'."
        )
        return

    if result.selected:
        success, message = await asyncio.to_thread(launch_desktop_app, result.selected)
        await update.message.reply_text(message)
        if not success:
            logger.warning("openapp failed for %s: %s", result.selected.app_id, message)
        return

    request_id = _new_request_id()
    app_selection_options[user_id] = {
        "request_id": request_id,
        "action": "open",
        "entries": {
            index: entry.app_id for index, entry in enumerate(result.matches[:8], start=1)
        },
    }
    listing = "\n".join(
        f"{index}. {entry.display_name}"
        for index, entry in enumerate(result.matches[:8], start=1)
    )
    await update.message.reply_text(
        "Multiple apps matched your search.\n\n"
        f"{listing}\n\n"
        "Tap a number below to choose which app to open.",
        reply_markup=_build_app_picker_keyboard(
            "open",
            request_id,
            app_selection_options[user_id]["entries"],
        ),
    )


async def closeapp_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /closeapp command - gracefully close a matching desktop app."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "Desktop app closing is currently only supported on Windows."
        )
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /closeapp <app name>\n\n"
            "Example: /closeapp spotify"
        )
        return

    user_id = update.effective_user.id
    query = " ".join(context.args).strip()
    # Reading the Start Menu, starting and closing apps can take seconds.
    result = await asyncio.to_thread(resolve_app_query, query)
    if not result.matches:
        await update.message.reply_text(
            f"No running or installed app matched '{query}'."
        )
        return

    if not result.selected:
        request_id = _new_request_id()
        app_selection_options[user_id] = {
            "request_id": request_id,
            "action": "close",
            "entries": {
                index: entry.app_id for index, entry in enumerate(result.matches[:8], start=1)
            },
        }
        listing = "\n".join(
            f"{index}. {entry.display_name}"
            for index, entry in enumerate(result.matches[:8], start=1)
        )
        await update.message.reply_text(
            "Multiple apps matched your search.\n\n"
            f"{listing}\n\n"
            "Tap a number below to choose which app to close.",
            reply_markup=_build_app_picker_keyboard(
                "close",
                request_id,
                app_selection_options[user_id]["entries"],
            ),
        )
        return

    close_result = await asyncio.to_thread(close_desktop_app, result.selected, force=False)
    if close_result.requires_force:
        await update.message.reply_text(
            f"{close_result.message}\n\n"
            "If you want, I can force close the remaining process now.",
            reply_markup=offer_force_close(user_id, result.selected.app_id),
        )
        return

    await update.message.reply_text(close_result.message)

async def stopbot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /stopbot command - stop the bot process with confirmation."""
    if not update.message:
        return
    
    from pocket_desk_agent.confirmations import confirm_keyboard

    await update.message.reply_text(
        "⚠️ Are you sure you want to stop the bot?\n\n"
        "This will terminate the bot process on your laptop.",
        reply_markup=confirm_keyboard("stopbot", update.effective_user.id, "✅ Yes, stop bot"),
    )


async def shutdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /shutdown command - shutdown laptop with confirmation."""
    if not update.message:
        return
    
    from pocket_desk_agent.confirmations import confirm_keyboard

    await update.message.reply_text(
        "⚠️ Are you sure you want to shutdown your laptop?\n\n"
        "This will power off the computer completely.",
        reply_markup=confirm_keyboard("shutdown", update.effective_user.id, "✅ Yes, shutdown"),
    )


def perform_system_shutdown() -> None:
    """Shutdown the host machine using the same OS-specific behavior as /shutdown."""
    system = platform.system()
    if system == "Windows":
        subprocess.run(["shutdown", "/s", "/t", "5"], check=True)
        return

    if system == "Linux":
        try:
            subprocess.run(["shutdown", "-h", "now"], check=True)
        except subprocess.CalledProcessError:
            subprocess.run(["sudo", "shutdown", "-h", "now"], check=True)
        return

    if system == "Darwin":
        try:
            subprocess.run(["shutdown", "-h", "now"], check=True)
        except subprocess.CalledProcessError:
            subprocess.run(["sudo", "shutdown", "-h", "now"], check=True)
        return

    raise RuntimeError(f"Shutdown is not supported on {system}.")


def perform_system_sleep() -> str:
    """Put the host to sleep and return a user-facing status message."""
    system = platform.system()

    if system == "Windows":
        # SetSuspendState(hibernate=0, ...) still hibernates when hibernation is on.
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0", "1", "0"])
        return "PC is going to sleep. The bot is offline until the PC wakes up."

    if system == "Darwin":
        subprocess.Popen(["pmset", "sleepnow"])
        return "Mac is going to sleep. The bot is offline until it wakes up."

    if system == "Linux":
        subprocess.Popen(["systemctl", "suspend"])
        return "PC is going to sleep. The bot is offline until the PC wakes up."

    raise RuntimeError(f"Sleep is not supported on {system}.")

async def battery_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /battery command - check battery status."""
    if not update.message:
        return
    
    try:
        battery = psutil.sensors_battery()
        
        if battery is None:
            await update.message.reply_text(
                "ℹ️ No battery detected.\n"
                "This device might be a desktop or battery info is unavailable."
            )
            return
        
        # Get battery percentage
        percent = battery.percent
        
        # Get charging status
        plugged = battery.power_plugged
        charging_status = "🔌 Charging" if plugged else "🔋 Not Charging"
        
        # Get time remaining (if available)
        time_left = battery.secsleft
        
        # Format time remaining
        if time_left == psutil.POWER_TIME_UNLIMITED:
            time_str = "Unlimited (plugged in)"
        elif time_left == psutil.POWER_TIME_UNKNOWN:
            time_str = "Unknown"
        else:
            hours = time_left // 3600
            minutes = (time_left % 3600) // 60
            time_str = f"{hours}h {minutes}m"
        
        # Choose battery emoji based on level
        if percent >= 60:
            battery_emoji = "🔋"
        elif percent >= 30:
            battery_emoji = "🪫"
        else:
            battery_emoji = "🪫🔴"
        
        # Build status message
        status_msg = (
            f"{battery_emoji} Battery Status\n\n"
            f"• Level: {percent}%\n"
            f"• Status: {charging_status}\n"
            f"• Time remaining: {time_str}"
        )
        
        await update.message.reply_text(status_msg)
        logger.info(f"Battery status requested: {percent}%, plugged={plugged}")
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error getting battery status: {str(e)}")
        logger.error(f"Error getting battery status: {e}")


async def screenshot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /screenshot command - capture current screen."""
    if not update.message:
        return
    
    await update.message.reply_text("📸 Capturing screenshot...")
    
    try:
        import pyautogui

        def _capture_png() -> io.BytesIO:
            # Grab + PNG-encode take hundreds of ms; keep them off the event loop.
            from pocket_desk_agent.automation_utils import photo_bytes

            return photo_bytes(pyautogui.screenshot())

        screenshot = await asyncio.to_thread(_capture_png)

        if screenshot:
            # Send screenshot to user
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=screenshot,
                caption="📸 Current Screen Capture"
            )
            logger.info("Screenshot captured and sent successfully")
        else:
            await update.message.reply_text("❌ Failed to capture screenshot.")
            logger.error("Screenshot capture returned None")
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error capturing screenshot: {str(e)}")
        logger.error(f"Error in screenshot_command: {e}", exc_info=True)




async def sleep_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /sleep command - confirm, then put the PC to sleep."""
    if not update.message:
        return

    from pocket_desk_agent.confirmations import confirm_keyboard

    await update.message.reply_text(
        "💤 Put the PC to sleep?\n\n"
        "While it sleeps the bot is offline too: it can't receive commands until "
        "someone wakes the PC (keyboard, power button or Wake-on-LAN).",
        reply_markup=confirm_keyboard("sleep", update.effective_user.id, "💤 Yes, sleep"),
    )


async def wakeup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /wakeup — wake the display (the one thing the bot can wake).

    The bot runs on the PC itself, so it can't wake a PC that is asleep or
    hibernating: the bot is offline too, password or not. What it can do is
    turn the screen back on after /privacy on or the display timing out, and
    nudge Windows so the session doesn't drop back into display sleep.
    """
    if not update.message:
        return

    note = (
        "\n\nThe bot can't wake a sleeping or hibernating PC, because it's offline "
        "while the PC sleeps. For that you need Wake-on-LAN from another device on "
        "the same network (Ethernet, enabled in BIOS)."
    )
    if platform.system() != "Windows":
        await update.message.reply_text("The PC is awake (the bot is answering)." + note)
        return
    try:
        success, message = _set_privacy_mode_windows(False)
    except Exception as exc:
        logger.error("wakeup display failed: %s", exc, exc_info=True)
        await update.message.reply_text(f"❌ Could not wake the display: {exc}" + note)
        return
    prefix = "🌅 Display woken." if success else "⚠️ Asked Windows to wake the display."
    await update.message.reply_text(
        f"{prefix} If Windows asks for a password or PIN, it's still locked; use /remote "
        "or /screenshot to check." + note
    )


async def privacy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /privacy command - blank or wake the display without locking."""
    if not update.message:
        return

    action = _normalize_privacy_mode_action(context.args)
    if action == "invalid":
        await update.message.reply_text(
            "Usage: /privacy <on|off|status>\n\n"
            "Examples:\n"
            "/privacy on - Blank the display without locking Windows\n"
            "/privacy off - Wake the display\n"
            "/privacy status - Show the last requested privacy-mode state"
        )
        return

    if action == "status":
        await update.message.reply_text(_build_privacy_mode_status_text())
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "Privacy mode is currently only supported on Windows because it uses "
            "display power control without locking the desktop session."
        )
        return

    try:
        success, message = _set_privacy_mode_windows(action == "on")
        await update.message.reply_text(message, parse_mode="Markdown")
        if not success:
            logger.warning("Privacy mode request reported failure: %s", action)
    except Exception as e:
        await update.message.reply_text(f"❌ Error changing privacy mode: {str(e)}")
        logger.error(f"Error in privacy_command: {e}", exc_info=True)


async def hotkey_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /hotkey command - execute keyboard shortcuts."""
    if not update.message:
        return
    
    # Get hotkey argument
    if not context.args:
        await update.message.reply_text(
            "Usage: /hotkey <keys> [text]\n\n"
            "Execute keyboard shortcuts/hotkeys.\n\n"
            "Examples:\n"
            "/hotkey alt+tab - Switch windows\n"
            "/hotkey ctrl+c - Copy\n"
            "/hotkey ctrl+v - Paste\n"
            "/hotkey ctrl+shift+esc - Task Manager\n"
            "/hotkey win+d - Show desktop\n"
            "/hotkey alt+f4 - Close window\n\n"
            "With text (copies to clipboard first):\n"
            "/hotkey ctrl+v Hello World - Paste 'Hello World'\n"
            "/hotkey type This is my text - Type text directly\n\n"
            "Supported keys:\n"
            "• Modifiers: ctrl, alt, shift, win\n"
            "• Letters: a-z\n"
            "• Numbers: 0-9\n"
            "• Special: tab, esc, enter, space, delete, backspace\n"
            "• Function: f1-f12\n"
            "• Arrows: up, down, left, right\n"
            "• type - Type text directly (no hotkey)"
        )
        return
    
    # Check if first arg is "type" for direct typing
    if context.args[0].lower() == 'type':
        if len(context.args) < 2:
            await update.message.reply_text("❌ Please provide text to type.\nExample: /hotkey type Hello World")
            return
        
        text_to_type = raw_argument_text(update.message, context.args, skip=1)
        if update.effective_user and record_action_if_active(update.effective_user.id, "typetext", [text_to_type]):
            await update.message.reply_text("\U0001f4dd Recorded: /hotkey type (text saved for later)")
            return
        await update.message.reply_text(f"⌨️ Typing: {text_to_type[:50]}{'...' if len(text_to_type) > 50 else ''}")
        
        try:
            import pyautogui
            from pocket_desk_agent.automation_utils import write_text

            await asyncio.to_thread(write_text, pyautogui, text_to_type, interval=0.05)
            await update.message.reply_text(f"✅ Typed: {text_to_type[:100]}{'...' if len(text_to_type) > 100 else ''}")
            logger.info("Typed %d characters", len(text_to_type))
        except Exception as e:
            await update.message.reply_text(f"❌ Error typing text: {str(e)}")
            logger.error(f"Error typing text: {e}")
        return
    
    # Parse hotkey and optional text
    hotkey_str = context.args[0].lower()
    clipboard_text = None
    
    # Check if there's text after the hotkey
    if len(context.args) > 1:
        clipboard_text = raw_argument_text(update.message, context.args, skip=1)
    
    await update.message.reply_text(f"\u2328\ufe0f Executing hotkey: {hotkey_str}")
    
    try:
        import pyautogui
        import pyperclip
        
        # ── Recording check FIRST — if recording, save & skip execution ──
        user_id = update.effective_user.id
        if record_action_if_active(user_id, "hotkey", [hotkey_str] + ([clipboard_text] if clipboard_text else [])):
            await update.message.reply_text(f"\U0001f4dd Recorded: `/hotkey {hotkey_str}`", parse_mode="Markdown")
            return

        # If text provided, copy to clipboard first
        if clipboard_text:
            pyperclip.copy(clipboard_text)
            logger.info("Copied %d characters to the clipboard", len(clipboard_text))
            await update.message.reply_text(f"\U0001f4cb Copied to clipboard: {clipboard_text[:100]}{'...' if len(clipboard_text) > 100 else ''}")
            await asyncio.sleep(0.2)
        
        # Map the keys using utility function
        from pocket_desk_agent.automation_utils import (
            map_keys_to_pyautogui,
            press_key,
            send_hotkey,
        )
        mapped_keys = map_keys_to_pyautogui(hotkey_str)
        
        if not mapped_keys:
            await update.message.reply_text("\u274c No valid keys provided")
            return
        
        logger.info(f"Executing hotkey: {mapped_keys}")
        
        # Execute the hotkey
        if len(mapped_keys) == 1:
            press_key(pyautogui, mapped_keys[0])
        else:
            send_hotkey(pyautogui, *mapped_keys)
        
        await asyncio.sleep(0.3)
        
        result_msg = f"\u2705 Hotkey executed: {hotkey_str}"
        if clipboard_text:
            result_msg += f"\n\U0001f4cb Text ready to paste"
        
        await update.message.reply_text(result_msg)
        logger.info(f"Successfully executed hotkey: {hotkey_str}")
        
    except Exception as e:
        await update.message.reply_text(f"\u274c Error executing hotkey: {str(e)}")
        logger.error(f"Error in hotkey_command: {e}", exc_info=True)




_MAX_LISTED_WINDOWS = 40


async def windows_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /windows command - list switchable desktop windows."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "Window switching is currently only supported on Windows."
        )
        return

    try:
        from pocket_desk_agent.window_utils import (
            format_window_inventory,
            list_open_windows,
        )

        windows = list_open_windows()[:_MAX_LISTED_WINDOWS]
        if not windows:
            await update.message.reply_text("No open application windows were found.")
            return

        user_id = update.effective_user.id
        window_switch_options[user_id] = {
            index: {"handle": window.handle, "title": window.title}
            for index, window in enumerate(windows, start=1)
        }

        keyboard = []
        row = []
        list_id = window_lists.add(user_id, list(window_switch_options[user_id].values()))
        for index in range(1, len(windows) + 1):
            row.append(
                InlineKeyboardButton(
                    str(index),
                    callback_data=f"windowfocus_{index - 1}_{list_id}",
                )
            )
            if len(row) == 4:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

        reply_markup = InlineKeyboardMarkup(keyboard)
        listing = format_window_inventory(windows)
        await update.message.reply_text(
            "Open windows:\n\n"
            f"{listing}\n\n"
            "Use /focuswindow <number> or tap a number below to activate a window.",
            reply_markup=reply_markup,
        )
        logger.info("Listed %s switchable windows for user %s", len(windows), user_id)

    except ImportError as exc:
        await update.message.reply_text(
            "Window switching requires pygetwindow. Your installation may be incomplete.\n\n"
            "Try reinstalling:\n"
            "pip install --upgrade pocket-desk-agent"
        )
        logger.warning("windows_command dependency error: %s", exc)
    except Exception as e:
        await update.message.reply_text(f"Error listing windows: {str(e)}")
        logger.error(f"Error in windows_command: {e}", exc_info=True)


async def focuswindow_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /focuswindow command - activate a previously listed window."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "Window switching is currently only supported on Windows."
        )
        return

    user_id = update.effective_user.id
    if not context.args:
        await update.message.reply_text(
            "Usage: /focuswindow <number>\nExample: /focuswindow 3"
        )
        return

    try:
        selection = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Please provide a valid window number.")
        return

    options = window_switch_options.get(user_id, {})
    selected = options.get(selection)
    if not selected:
        await update.message.reply_text(
            "No saved window list was found for that selection. Run /windows first."
        )
        return

    try:
        from pocket_desk_agent.window_utils import activate_window

        if activate_window(selected["handle"]):
            await update.message.reply_text(
                f"Activated window {selection}: {selected['title']}"
            )
            logger.info(
                "Activated window %s for user %s: %s",
                selection,
                user_id,
                selected["title"],
            )
        else:
            await update.message.reply_text(
                "That window could not be activated. It may have been closed. Run /windows to refresh."
            )
    except Exception as e:
        await update.message.reply_text(f"Error focusing window: {str(e)}")
        logger.error(f"Error in focuswindow_command: {e}", exc_info=True)


async def clipboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /clipboard command - set clipboard content."""
    if not update.message or not update.effective_user:
        return
    
    # Get text argument
    if not context.args:
        await update.message.reply_text(
            "Usage: /clipboard <text>\n\n"
            "Copy text to clipboard.\n\n"
            "Examples:\n"
            "/clipboard Hello World\n"
            "/clipboard https://example.com\n"
            "/clipboard This is a long text that I want to paste\n\n"
            "After setting clipboard, use:\n"
            "• /hotkey ctrl+v to paste\n"
            "• Or manually paste with Ctrl+V"
        )
        return
    
    text = raw_argument_text(update.message, context.args)
    
    try:
        import pyperclip

        # ── Recording check FIRST — if recording, save & skip execution ──
        user_id = update.effective_user.id
        if record_action_if_active(user_id, "clipboard", [text]):
            await update.message.reply_text("\U0001f4dd Recorded: `/clipboard` (text saved for later)")
            return

        pyperclip.copy(text)
        await asyncio.sleep(0.2)
        
        # Verify it was copied
        if pyperclip.paste().replace("\r\n", "\n") == text.replace("\r\n", "\n"):
            await update.message.reply_text(
                f"\u2705 Copied to clipboard!\n\n"
                f"Text: {text[:200]}{'...' if len(text) > 200 else ''}\n\n"
                f"Use /hotkey ctrl+v to paste"
            )
            logger.info("Copied %d characters to the clipboard", len(text))
        else:
            await update.message.reply_text("\u26a0\ufe0f Text copied but verification failed")
        
    except Exception as e:
        await update.message.reply_text(f"\u274c Error copying to clipboard: {str(e)}")
        logger.error(f"Error in clipboard_command: {e}", exc_info=True)


async def pasteimage_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /pasteimage by pasting a replied Telegram image into active app."""
    if not update.message:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "/pasteimage is currently only supported on Windows."
        )
        return

    replied = update.message.reply_to_message
    if not replied:
        await update.message.reply_text(
            "Usage: reply to a Telegram image with /pasteimage\n\n"
            "Steps:\n"
            "1. Send one image in Telegram\n"
            "2. Reply to that image with /pasteimage\n"
            "3. Keep your target app textbox focused on PC"
        )
        return
    if getattr(replied, "media_group_id", None):
        # A reply to one picture of an album pastes the whole album.
        await pasteimages_command(update, context)
        return

    media = None
    media_label = "photo"
    if replied.photo:
        media = replied.photo[-1]
    elif replied.document and str(replied.document.mime_type or "").startswith("image/"):
        media = replied.document
        media_label = "image document"

    if not media:
        await update.message.reply_text(
            "Please reply to a Telegram photo or image document."
        )
        return

    await update.message.reply_text(
        f"Preparing {media_label} from Telegram and pasting into active app..."
    )

    try:
        media_file = await media.get_file()
        image_bytes = bytes(await media_file.download_as_bytearray())
        if not image_bytes:
            await update.message.reply_text("Could not download the image bytes.")
            return

        dib_hash = await asyncio.to_thread(_copy_image_bytes_to_windows_clipboard, image_bytes)
        _schedule_image_clipboard_expiry(dib_hash)

        import pyautogui
        from pocket_desk_agent.automation_utils import send_hotkey

        await asyncio.sleep(0.15)
        send_hotkey(pyautogui, "ctrl", "v")

        await update.message.reply_text(
            "Image pasted with Ctrl+V into the currently focused desktop app.\n"
            "Clipboard image will auto-clear in 2 minutes if unchanged."
        )
        logger.info(
            "Pasted replied Telegram image for user %s (%s bytes)",
            update.effective_user.id,
            len(image_bytes),
        )
    except ImportError as exc:
        await update.message.reply_text(
            f"Missing dependency for /pasteimage: {exc}\n\n"
            "Install/reinstall required desktop dependencies and restart the bot."
        )
        logger.warning("pasteimage dependency error: %s", exc)
    except Exception as exc:
        await update.message.reply_text(f"Failed to paste image: {exc}")
        logger.error("Error in pasteimage_command: %s", exc, exc_info=True)


async def pasteimages_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /pasteimages by pasting all images from a replied media group."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "/pasteimages is currently only supported on Windows."
        )
        return

    replied = update.message.reply_to_message
    if not replied:
        await update.message.reply_text(
            "Usage: reply to a Telegram album photo/image document with /pasteimages\n\n"
            "For a single image, use /pasteimage."
        )
        return

    user_id = update.effective_user.id
    media_group_id = str(replied.media_group_id or "").strip()
    file_ids: list[str] = []
    if media_group_id:
        file_ids = get_media_group_file_ids(user_id, media_group_id)

    if not file_ids:
        # Fallback to one image when group context is unavailable.
        if replied.photo:
            file_ids = [replied.photo[-1].file_id]
        elif replied.document and str(replied.document.mime_type or "").startswith("image/"):
            file_ids = [replied.document.file_id]

    if not file_ids:
        await update.message.reply_text(
            "Please reply to a Telegram photo/image document or an image inside an album."
        )
        return

    if len(file_ids) == 1:
        await update.message.reply_text(
            "Only one image was found for that reply. Pasting one image..."
        )
    else:
        await update.message.reply_text(
            f"Pasting {len(file_ids)} images into the active app one-by-one..."
        )

    try:
        from pocket_desk_agent.automation_utils import send_hotkey
        import pyautogui

        pasted = 0
        for index, file_id in enumerate(file_ids, start=1):
            media_file = await context.bot.get_file(file_id)
            image_bytes = bytes(await media_file.download_as_bytearray())
            if not image_bytes:
                raise RuntimeError(f"Image #{index} download returned empty bytes.")

            dib_hash = await asyncio.to_thread(_copy_image_bytes_to_windows_clipboard, image_bytes)
            _schedule_image_clipboard_expiry(dib_hash)
            await asyncio.sleep(0.12)
            send_hotkey(pyautogui, "ctrl", "v")
            pasted += 1
            await asyncio.sleep(0.35)

        await update.message.reply_text(
            f"Completed: pasted {pasted} image(s) into the focused desktop app.\n"
            "Clipboard image will auto-clear in 2 minutes if unchanged."
        )
        logger.info(
            "Pasted %s Telegram image(s) for user %s via /pasteimages",
            pasted,
            user_id,
        )
    except ImportError as exc:
        await update.message.reply_text(
            f"Missing dependency for /pasteimages: {exc}\n\n"
            "Install/reinstall required desktop dependencies and restart the bot."
        )
        logger.warning("pasteimages dependency error: %s", exc)
    except Exception as exc:
        await update.message.reply_text(f"Failed while pasting images: {exc}")
        logger.error("Error in pasteimages_command: %s", exc, exc_info=True)


async def viewclipboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /viewclipboard command - get current clipboard content."""
    if not update.message or not update.effective_user:
        return
    
    try:
        import pyperclip
        content = pyperclip.paste()
        if content:
            if len(content) > 4000:
                content = content[:3900] + "\n...(truncated)"
            
            await update.message.reply_text(f"📋 Current PC Clipboard Content:\n\n{content}")
            logger.info(f"Clipboard viewed by user {update.effective_user.id}")
        else:
            await update.message.reply_text("📋 PC Clipboard is empty.")
    except Exception as e:
        await update.message.reply_text(f"❌ Error reading clipboard: {str(e)}")
        logger.error(f"Error in viewclipboard_command: {e}")



