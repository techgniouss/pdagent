"""Gemini action tools, confirmation flows, and reusable action helpers."""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from pocket_desk_agent.async_utils import spawn_background_task
from pocket_desk_agent.app_catalog import get_app_entry_by_id, resolve_app_query
from pocket_desk_agent.app_control import close_desktop_app, launch_desktop_app
from pocket_desk_agent.command_registry import CommandAction, get_registry
from pocket_desk_agent.rate_limiter import RateLimiter
from pocket_desk_agent.scheduler_registry import ScheduledTask, get_scheduler_registry
from pocket_desk_agent.scheduling_utils import parse_schedule_time

logger = logging.getLogger(__name__)

_PENDING_ACTION_TTL_SECONDS = 600
_CONFIRM_PREFIX = "geminicf_"
_CANCEL_PREFIX = "geminix_"
_MAX_TEXT_PREVIEW = 180
_SCHEDULABLE_ACTIONS = frozenset({
    "hotkey",
    "clipboard",
    "findtext",
    "smartclick",
    "pasteenter",
    "typeenter",
})


@dataclass
class GeminiToolResult:
    """Structured tool execution result returned to Gemini."""

    success: bool
    result: str
    awaiting_confirmation: bool = False
    confirmation_id: Optional[str] = None
    media_sent: bool = False
    image_bytes: Optional[bytes] = None

    def to_response(self) -> dict[str, Any]:
        """Convert the result to a functionResponse payload."""
        payload: dict[str, Any] = {
            "result": self.result,
            "success": self.success,
        }
        if self.awaiting_confirmation:
            payload["awaiting_confirmation"] = True
        if self.confirmation_id:
            payload["confirmation_id"] = self.confirmation_id
        if self.media_sent:
            payload["media_sent"] = True
        return payload


@dataclass
class PendingGeminiAction:
    """A side-effecting action waiting for the user's approval."""

    action_id: str
    user_id: int
    action_type: str
    args: dict[str, Any]
    summary: str
    created_at: float
    chat_id: int


pending_gemini_actions: dict[str, PendingGeminiAction] = {}


def _purge_expired_pending_actions(now: Optional[float] = None) -> None:
    """Drop approval requests older than the TTL so stale buttons can't fire."""
    cutoff = (now if now is not None else time.time()) - _PENDING_ACTION_TTL_SECONDS
    for action_id in [k for k, v in pending_gemini_actions.items() if v.created_at < cutoff]:
        pending_gemini_actions.pop(action_id, None)


def _opt_int(value: Any) -> Optional[int]:
    """Parse an optional integer tool argument; None when absent or unparseable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


_GEMINI_TOOL_RATE_LIMITER = RateLimiter(default_calls=20, default_window=60)
_RATE_LIMIT_LABELS = {
    "capture_screenshot": "screenshot captures",
    "find_text_on_screen": "OCR screen searches",
    "click_on_screen": "direct screen clicks",
    "capture_labeled_screenshot": "labeled screenshots",
    "click_label": "clicks by label number",
    "double_click_on_screen": "direct double-clicks",
    "right_click_on_screen": "direct right-clicks",
    "scroll_screen": "direct screen scrolls",
    "list_open_windows": "window listings",
    "focus_window": "window focus actions",
    "smart_click_text": "smart-click requests",
    "open_claude": "Claude app actions",
    "open_antigravity": "Antigravity app actions",
    "open_desktop_app": "desktop app launch actions",
    "close_desktop_app": "desktop app close actions",
    "open_browser": "browser launch actions",
    "open_vscode_folder": "VS Code folder opens",
    "open_claude_cli": "Claude CLI launches",
    "claude_cli_send_message": "Claude CLI message actions",
    "start_screen_watch": "screen watcher starts",
    "stop_screen_watch": "screen watcher stops",
    "schedule_claude_prompt": "Claude scheduling requests",
    "schedule_desktop_sequence": "desktop scheduling requests",
    "request_remote_session": "remote-desktop start requests",
    "request_stop_remote_session": "remote-desktop stop requests",
    "get_remote_session_status": "remote-desktop status checks",
    "gemini_confirmation_request": "Gemini approval requests",
}
_RATE_LIMITED_TOOLS = frozenset(_RATE_LIMIT_LABELS) - {"gemini_confirmation_request"}

_GEMINI_TOOL_RATE_LIMITER.set_limit("capture_screenshot", calls=5, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("find_text_on_screen", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("click_on_screen", calls=15, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("capture_labeled_screenshot", calls=5, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("click_label", calls=15, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("double_click_on_screen", calls=15, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("right_click_on_screen", calls=15, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("scroll_screen", calls=20, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("list_open_windows", calls=10, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("focus_window", calls=12, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("smart_click_text", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("open_claude", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("open_antigravity", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("open_desktop_app", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("close_desktop_app", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("open_browser", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("open_vscode_folder", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("open_claude_cli", calls=5, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("claude_cli_send_message", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("start_screen_watch", calls=4, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("stop_screen_watch", calls=8, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("schedule_claude_prompt", calls=6, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("schedule_desktop_sequence", calls=4, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("request_remote_session", calls=3, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("request_stop_remote_session", calls=3, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("get_remote_session_status", calls=10, window=60)
_GEMINI_TOOL_RATE_LIMITER.set_limit("gemini_confirmation_request", calls=8, window=60)


def _check_tool_rate_limit(user_id: int, limit_key: str) -> Optional[GeminiToolResult]:
    """Return a GeminiToolResult when a tool-specific rate limit is exceeded."""
    if _GEMINI_TOOL_RATE_LIMITER.check(user_id, limit_key):
        return None

    label = _RATE_LIMIT_LABELS.get(limit_key, limit_key.replace("_", " "))
    return GeminiToolResult(
        False,
        f"Rate limit reached for {label}. Please wait a bit before asking Gemini to do that again.",
    )


def get_gemini_action_tools() -> list[dict[str, Any]]:
    """Return additional Gemini tool declarations for desktop actions."""
    return [
        {
            "name": "get_current_directory",
            "description": "Return the user's current working directory inside the approved file sandbox.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "change_directory",
            "description": "Change the current working directory inside the approved file sandbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative or approved absolute path to switch into."}
                },
                "required": ["path"],
            },
        },
        {
            "name": "get_battery_status",
            "description": "Check the device battery percentage, charging state, and time remaining when available.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "capture_screenshot",
            "description": (
                "Capture the current screen, send it to the Telegram chat, and return it so you can "
                "see what is on screen. Use this before click_on_screen when you need to identify "
                "where something is visually."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "capture_labeled_screenshot",
            "description": (
                "Capture the screen with a numbered box on each button, field, link and word, send it to "
                "the chat, and return the picture plus the list of numbers. Then call click_label with a "
                "number instead of guessing pixel coordinates. Prefer this over capture_screenshot when "
                "you need to click something and aren't sure of its exact position."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "click_label",
            "description": (
                "Click the centre of numbered box N from the latest capture_labeled_screenshot "
                "(no approval, like click_on_screen). Take a new labeled screenshot after the screen changes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "label": {"type": "integer", "description": "The number on the box to click."},
                    "action": {
                        "type": "string",
                        "description": "click (default), double_click or right_click.",
                        "enum": ["click", "double_click", "right_click"],
                    },
                },
                "required": ["label"],
            },
        },
        {
            "name": "click_on_screen",
            "description": (
                "Directly click on the screen — no approval required. "
                "Provide 'text' to OCR-search visible text and click the best match, "
                "OR provide 'x' and 'y' integer pixel coordinates to click directly. "
                "When the target is text, prefer 'text'. "
                "When the target is a visual element with no clear text label, "
                "first call capture_screenshot, identify the coordinates from the image, "
                "then call this tool with x and y."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Visible text label to find on screen via OCR and click.",
                    },
                    "x": {
                        "type": "integer",
                        "description": "Pixel X coordinate to click when using coordinate mode.",
                    },
                    "y": {
                        "type": "integer",
                        "description": "Pixel Y coordinate to click when using coordinate mode.",
                    },
                },
            },
        },
        {
            "name": "double_click_on_screen",
            "description": (
                "Directly double-click on the screen — no approval required. "
                "Provide 'text' to OCR-search visible text and double-click the best match, "
                "OR provide 'x' and 'y' integer pixel coordinates to double-click directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Visible text label to find on screen via OCR and double-click.",
                    },
                    "x": {
                        "type": "integer",
                        "description": "Pixel X coordinate to double-click when using coordinate mode.",
                    },
                    "y": {
                        "type": "integer",
                        "description": "Pixel Y coordinate to double-click when using coordinate mode.",
                    },
                },
            },
        },
        {
            "name": "right_click_on_screen",
            "description": (
                "Directly right-click on the screen — no approval required. "
                "Provide 'text' to OCR-search visible text and right-click the best match, "
                "OR provide 'x' and 'y' integer pixel coordinates to right-click directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Visible text label to find on screen via OCR and right-click.",
                    },
                    "x": {
                        "type": "integer",
                        "description": "Pixel X coordinate to right-click when using coordinate mode.",
                    },
                    "y": {
                        "type": "integer",
                        "description": "Pixel Y coordinate to right-click when using coordinate mode.",
                    },
                },
            },
        },
        {
            "name": "scroll_screen",
            "description": (
                "Scroll the screen at a given position — no approval required. "
                "Provide 'direction' (up, down, left, right) and optionally 'amount' (scroll ticks, default 3). "
                "Optionally provide 'x' and 'y' to scroll at a specific coordinate; "
                "omit them to scroll at the current cursor position."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "Scroll direction: 'up', 'down', 'left', or 'right'. Default is 'down'.",
                    },
                    "amount": {
                        "type": "integer",
                        "description": "Number of scroll ticks. Default is 3.",
                    },
                    "x": {
                        "type": "integer",
                        "description": "Optional pixel X coordinate to scroll at.",
                    },
                    "y": {
                        "type": "integer",
                        "description": "Optional pixel Y coordinate to scroll at.",
                    },
                },
            },
        },
        {
            "name": "list_open_windows",
            "description": "List visible top-level application windows and assign selection numbers for later focus_window calls.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "focus_window",
            "description": "Activate one of the windows previously returned by list_open_windows using its selection number.",
            "parameters": {
                "type": "object",
                "properties": {
                    "selection": {"type": "integer", "description": "Window number from the latest list_open_windows result."}
                },
                "required": ["selection"],
            },
        },
        {
            "name": "view_clipboard",
            "description": "Read the current clipboard contents from the host machine.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "shutdown_computer",
            "description": "Ask for confirmation before shutting down the computer.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "sleep_computer",
            "description": "Ask for confirmation before putting the computer to sleep.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "set_privacy_mode",
            "description": "Check privacy mode status, or ask for confirmation before turning privacy mode on or off.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "description": "One of status, on, or off."}
                },
                "required": ["mode"],
            },
        },
        {
            "name": "list_custom_commands",
            "description": "List saved custom automation commands and their action counts.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "list_schedules",
            "description": "List the current user's pending scheduled tasks.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "start_screen_watch",
            "description": "Ask for confirmation before starting a recurring screen watcher that looks for visible text and sends a hotkey until the user stops it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Visible screen text to watch for, such as Allow command."},
                    "interval": {"type": "string", "description": "Repeat interval such as 1m, 30s, or 2m."},
                    "hotkey": {"type": "string", "description": "Hotkey to send when the text appears, such as enter or ctrl+enter."},
                    "scope": {"type": "string", "description": "Optional scope: screen, claude, or antigravity."},
                    "cooldown": {"type": "string", "description": "Optional cooldown such as 30s or 1m to avoid repeated triggers."},
                },
                "required": ["text", "interval", "hotkey"],
            },
        },
        {
            "name": "stop_screen_watch",
            "description": "Stop one active screen watcher by task ID, or stop all active screen watchers for the current user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Optional task ID from list_schedules. Leave empty to stop all screen watchers."}
                },
            },
        },
        {
            "name": "start_build_workflow",
            "description": "Prepare the React Native build workflow and optionally narrow it to a project name so the user can choose which npm script to run.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project name hint such as emploi."}
                },
            },
        },
        {
            "name": "start_apk_retrieval_workflow",
            "description": "Prepare the existing APK retrieval workflow and optionally narrow it to an Android project so the user can browse build outputs or pick an APK.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional Android project name hint such as emploi."}
                },
            },
        },
        {
            "name": "run_saved_command",
            "description": "Ask for confirmation before running one of the user's saved custom commands.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Saved command name without the leading slash."}
                },
                "required": ["name"],
            },
        },
        {
            "name": "find_text_on_screen",
            "description": "Use OCR to locate visible text on screen, send an annotated screenshot, and return coordinates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Visible text to search for on the current screen."}
                },
                "required": ["text"],
            },
        },
        {
            "name": "set_clipboard",
            "description": "Ask for confirmation to replace the host clipboard with new text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to place on the clipboard after approval."}
                },
                "required": ["text"],
            },
        },
        {
            "name": "press_hotkey",
            "description": "Ask for confirmation before sending a keyboard shortcut or typing text on the host machine.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keys": {"type": "string", "description": "Shortcut string such as ctrl+shift+esc or type."},
                    "text": {"type": "string", "description": "Optional text used with the hotkey or with the special 'type' mode."},
                },
                "required": ["keys"],
            },
        },
        {
            "name": "click_coordinates",
            "description": "Ask for confirmation before clicking a specific screen coordinate.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "Screen X coordinate."},
                    "y": {"type": "integer", "description": "Screen Y coordinate."},
                },
                "required": ["x", "y"],
            },
        },
        {
            "name": "smart_click_text",
            "description": "Ask for confirmation before OCR-searching for text and clicking the strongest matching on-screen result.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Visible text to search for and click."}
                },
                "required": ["text"],
            },
        },
        {
            "name": "open_claude",
            "description": "Ask for confirmation before opening or focusing the Claude desktop app.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "open_antigravity",
            "description": "Ask for confirmation before opening or focusing the Antigravity desktop app.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "open_desktop_app",
            "description": "Ask for confirmation before opening a safe discovered desktop application by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Application name such as Spotify, Chrome, or Edge."}
                },
                "required": ["name"],
            },
        },
        {
            "name": "close_desktop_app",
            "description": "Ask for confirmation before closing a discovered desktop application, optionally with force-close.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Application name such as Spotify, Chrome, or Edge."},
                    "force": {"type": "boolean", "description": "When true, force-close matching processes instead of trying a graceful window close first."},
                },
                "required": ["name"],
            },
        },
        {
            "name": "open_browser",
            "description": "Ask for confirmation before opening a supported browser in a maximized window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "browser": {"type": "string", "description": "Browser name such as edge, chrome, firefox, or brave."}
                },
                "required": ["browser"],
            },
        },
        {
            "name": "open_vscode_folder",
            "description": "Ask for confirmation before opening a specific approved folder in VS Code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "description": "Folder path or folder name to resolve inside approved workspaces."}
                },
                "required": ["folder"],
            },
        },
        {
            "name": "open_claude_cli",
            "description": "Ask for confirmation before opening Claude CLI in a specific approved folder, with an optional first prompt.",
            "parameters": {
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "description": "Folder path or folder name to resolve inside approved workspaces."},
                    "prompt": {"type": "string", "description": "Optional first prompt to send after Claude CLI opens."},
                },
                "required": ["folder"],
            },
        },
        {
            "name": "claude_cli_send_message",
            "description": "Ask for confirmation before sending a follow-up message to the active Claude CLI window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {"type": "string", "description": "Prompt to send to the active Claude CLI window."}
                },
                "required": ["message"],
            },
        },
        {
            "name": "schedule_claude_prompt",
            "description": "Ask for confirmation before scheduling a prompt to be sent to Claude later. Use HH:MM or YYYY-MM-DD HH:MM.",
            "parameters": {
                "type": "object",
                "properties": {
                    "execute_at": {"type": "string", "description": "Local execution time in HH:MM or YYYY-MM-DD HH:MM format."},
                    "prompt": {"type": "string", "description": "Prompt to send to Claude at that time."},
                },
                "required": ["execute_at", "prompt"],
            },
        },
        {
            "name": "request_remote_session",
            "description": (
                "Request a live remote-desktop session. This does NOT start the session directly — "
                "it asks the user to confirm via an inline button, and only then opens the tunnel. "
                "Use when the user says things like 'open remote', 'let me control my pc from phone', "
                "or 'share my screen'."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "request_stop_remote_session",
            "description": (
                "Request to stop the active remote-desktop session. Does not stop directly — "
                "asks the user to confirm via an inline button."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "get_remote_session_status",
            "description": (
                "Read-only status of the current user's remote-desktop session. Returns active/inactive, "
                "the tunnel URL if active, idle seconds, and current fps/quality. Does not leak the session token."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "schedule_desktop_sequence",
            "description": "Ask for confirmation before scheduling a short sequence of supported desktop automation actions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "execute_at": {"type": "string", "description": "Local execution time in HH:MM or YYYY-MM-DD HH:MM format."},
                    "name": {"type": "string", "description": "Optional friendly name for the scheduled sequence."},
                    "actions": {
                        "type": "array",
                        "description": "Ordered actions to run at the scheduled time.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "description": "One of hotkey, clipboard, findtext, smartclick, pasteenter, or typeenter."},
                                "args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "String arguments for that action type.",
                                },
                            },
                            "required": ["type", "args"],
                        },
                    },
                },
                "required": ["execute_at", "actions"],
            },
        },
        {
            "name": "update_bot",
            "description": (
                "Check PyPI for a newer version of the bot and, if one exists, "
                "ask for confirmation before upgrading via pip and restarting."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    ]


def is_gemini_confirmation_callback(callback_data: str) -> bool:
    """Return True when the callback belongs to the Gemini confirmation flow."""
    return callback_data.startswith(_CONFIRM_PREFIX) or callback_data.startswith(_CANCEL_PREFIX)


async def handle_gemini_confirmation_callback(update, context) -> bool:
    """Execute or cancel a pending Gemini action from an inline keyboard callback."""
    query = update.callback_query
    if not query or not query.data or not is_gemini_confirmation_callback(query.data):
        return False

    if query.data.startswith(_CONFIRM_PREFIX):
        action_id = query.data[len(_CONFIRM_PREFIX):]
    else:
        action_id = query.data[len(_CANCEL_PREFIX):]
    _purge_expired_pending_actions()
    pending = pending_gemini_actions.get(action_id)
    if not pending:
        await query.edit_message_text("This Gemini action is no longer available. Ask again if you still want to run it.")
        return True

    if update.effective_user and pending.user_id != update.effective_user.id:
        await query.answer("This approval request belongs to a different user.", show_alert=True)
        return True

    if query.data.startswith(_CANCEL_PREFIX):
        pending_gemini_actions.pop(action_id, None)
        await query.edit_message_text(f"Cancelled: {pending.summary}")
        return True

    # Claim the action before running it so a double-tap on Approve can't
    # execute a side-effecting action (shutdown, delete, ...) twice.
    if pending_gemini_actions.pop(action_id, None) is None:
        return True

    await query.edit_message_text(f"Running: {pending.summary}")
    try:
        result = await _execute_confirmed_action(pending, context.bot)
    except Exception as exc:
        logger.error("Gemini confirmed action failed: %s", exc, exc_info=True)
        await context.bot.send_message(
            chat_id=pending.chat_id,
            text=f"Action failed: {type(exc).__name__}: {exc}",
        )
        return True

    if pending.action_type == "start_remote_session_ai":
        from pocket_desk_agent.handlers.remote import send_start_result

        await send_start_result(context.bot, pending.user_id, pending.chat_id, result.success, result.result)
        return True
    await context.bot.send_message(chat_id=pending.chat_id, text=result.result)
    return True


async def dispatch_gemini_tool(
    user_id: int,
    func_name: str,
    args: dict[str, Any],
    file_manager: Any,
    tool_runtime: Optional[dict[str, Any]] = None,
) -> GeminiToolResult:
    """Dispatch a Gemini tool call to an immediate or confirmation-gated action."""
    tool_runtime = tool_runtime or {}
    if func_name in _RATE_LIMITED_TOOLS:
        rate_limited = _check_tool_rate_limit(user_id, func_name)
        if rate_limited is not None:
            return rate_limited

    if func_name == "get_current_directory":
        return GeminiToolResult(True, f"Current directory: {file_manager.get_current_dir(user_id)}")

    if func_name == "change_directory":
        success, message = file_manager.set_current_dir(user_id, str(args.get("path", "")))
        return GeminiToolResult(success, message)

    if func_name == "get_battery_status":
        return GeminiToolResult(True, _get_battery_status_text())

    if func_name == "capture_screenshot":
        return await _capture_screenshot(tool_runtime)

    if func_name == "list_open_windows":
        return GeminiToolResult(True, _list_open_windows(user_id))

    if func_name == "focus_window":
        selection = _opt_int(args.get("selection")) or 0
        return GeminiToolResult(*_focus_window(user_id, selection))

    if func_name == "view_clipboard":
        return GeminiToolResult(True, _read_clipboard_text())

    if func_name == "shutdown_computer":
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={},
            summary="shutdown the computer",
            tool_runtime=tool_runtime,
        )

    if func_name == "sleep_computer":
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={},
            summary="put the computer to sleep",
            tool_runtime=tool_runtime,
        )

    if func_name == "set_privacy_mode":
        import platform
        from pocket_desk_agent.handlers.system import _build_privacy_mode_status_text, _normalize_privacy_mode_action

        mode = _normalize_privacy_mode_action([str(args.get("mode", ""))])
        if mode == "invalid":
            return GeminiToolResult(False, "Invalid privacy mode. Use status, on, or off.")
        if mode == "status":
            return GeminiToolResult(True, _build_privacy_mode_status_text())
        if platform.system() != "Windows":
            return GeminiToolResult(False, "Privacy mode is currently only supported on Windows.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"mode": mode},
            summary=f"turn privacy mode {mode}",
            tool_runtime=tool_runtime,
        )

    if func_name == "list_custom_commands":
        return GeminiToolResult(True, _list_custom_commands_text())

    if func_name == "list_schedules":
        return GeminiToolResult(True, _list_schedules_text(user_id))

    if func_name == "start_screen_watch":
        search_text = str(args.get("text", "")).strip()
        interval = str(args.get("interval", "")).strip()
        hotkey = str(args.get("hotkey", "")).strip()
        scope = str(args.get("scope", "screen")).strip().lower() or "screen"
        cooldown = str(args.get("cooldown", "")).strip()
        if not search_text or not interval or not hotkey:
            return GeminiToolResult(False, "Please provide text, interval, and hotkey for the screen watcher.")
        if scope not in {"screen", "claude", "antigravity"}:
            return GeminiToolResult(False, "Screen watch scope must be screen, claude, or antigravity.")
        summary = f"watch {scope} every {interval} for '{search_text}' and send hotkey '{hotkey}' until stopped"
        if cooldown:
            summary += f" with a cooldown of {cooldown}"
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"text": search_text, "interval": interval, "hotkey": hotkey, "scope": scope, "cooldown": cooldown},
            summary=summary,
            tool_runtime=tool_runtime,
        )

    if func_name == "stop_screen_watch":
        from pocket_desk_agent.handlers.scheduling import stop_screen_watch_tasks

        task_id = str(args.get("task_id", "")).strip() or None
        success, message = stop_screen_watch_tasks(user_id=user_id, task_id=task_id)
        return GeminiToolResult(success, message)

    if func_name == "start_build_workflow":
        from pocket_desk_agent.handlers.build import prepare_build_workflow

        current_dir = str(file_manager.get_current_dir(user_id))
        success, message = prepare_build_workflow(
            user_id=user_id,
            current_dir=current_dir,
            project_query=str(args.get("project", "")).strip() or None,
        )
        return GeminiToolResult(success, message)

    if func_name == "start_apk_retrieval_workflow":
        from pocket_desk_agent.handlers.build import prepare_apk_retrieval_workflow

        current_dir = str(file_manager.get_current_dir(user_id))
        success, message = prepare_apk_retrieval_workflow(
            user_id=user_id,
            current_dir=current_dir,
            project_query=str(args.get("project", "")).strip() or None,
        )
        return GeminiToolResult(success, message)

    if func_name == "run_saved_command":
        command_name = str(args.get("name", "")).strip().lstrip("/")
        if not command_name:
            return GeminiToolResult(False, "Please provide the saved command name to run.")
        if not get_registry().command_exists(command_name):
            return GeminiToolResult(False, f"No saved command named '{command_name}' exists.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"name": command_name},
            summary=f"run the saved command '/{command_name}'",
            tool_runtime=tool_runtime,
        )

    if func_name == "find_text_on_screen":
        return await _find_text_on_screen(tool_runtime, str(args.get("text", "")))

    if func_name == "capture_labeled_screenshot":
        return await _capture_labeled_screenshot(user_id, tool_runtime)

    if func_name == "click_label":
        from pocket_desk_agent import screen_labels

        target, problem = screen_labels.target_for(user_id, _opt_int(args.get("label")) or 0)
        if target is None:
            return GeminiToolResult(False, problem)
        x, y = target.center
        action = str(args.get("action") or "click")
        result = await _direct_mouse_action(action if action in ("click", "double_click", "right_click") else "click", x=x, y=y)
        name = f" '{target.name}'" if target.name else ""
        return GeminiToolResult(result.success, f"Label {target.number} ({target.kind}{name}): {result.result}")

    if func_name == "click_on_screen":
        return await _direct_mouse_action(
            "click",
            text=str(args.get("text", "")).strip(),
            x=_opt_int(args.get("x")),
            y=_opt_int(args.get("y")),
        )

    if func_name == "double_click_on_screen":
        return await _direct_mouse_action(
            "double_click",
            text=str(args.get("text", "")).strip(),
            x=_opt_int(args.get("x")),
            y=_opt_int(args.get("y")),
        )

    if func_name == "right_click_on_screen":
        return await _direct_mouse_action(
            "right_click",
            text=str(args.get("text", "")).strip(),
            x=_opt_int(args.get("x")),
            y=_opt_int(args.get("y")),
        )

    if func_name == "scroll_screen":
        direction = str(args.get("direction", "down")).strip().lower()
        if direction not in {"up", "down", "left", "right"}:
            direction = "down"
        amount = max(1, _opt_int(args.get("amount")) or 3)
        return await _direct_mouse_action(
            "scroll",
            x=_opt_int(args.get("x")),
            y=_opt_int(args.get("y")),
            direction=direction,
            amount=amount,
        )

    if func_name in {"write_file", "append_file", "delete_file", "create_directory"}:
        # Pin the absolute path now. The relative path used to be resolved
        # when the user tapped Approve, against whatever folder was current
        # then, which could differ from the folder in effect when they read it.
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return GeminiToolResult(False, "A file path is required.")
        absolute = (file_manager.get_current_dir(user_id) / raw_path).resolve()
        if not file_manager._is_safe_path(absolute):
            return GeminiToolResult(False, "Access denied: Path outside approved directory")
        pinned_args = dict(args)
        pinned_args["path"] = str(absolute)
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args=pinned_args,
            summary=_summarize_file_action(func_name, pinned_args),
            tool_runtime=tool_runtime,
        )

    if func_name == "set_clipboard":
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"text": str(args.get("text", ""))},
            summary=f"replace the clipboard with {_shorten(str(args.get('text', '')))}",
            tool_runtime=tool_runtime,
        )

    if func_name == "press_hotkey":
        text = args.get("text")
        summary = f"send hotkey '{args.get('keys', '')}'"
        if text:
            summary += f" with text {_shorten(str(text))}"
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"keys": str(args.get("keys", "")), "text": text if text is None else str(text)},
            summary=summary,
            tool_runtime=tool_runtime,
        )

    if func_name == "click_coordinates":
        x, y = _opt_int(args.get("x")), _opt_int(args.get("y"))
        if x is None or y is None:
            return GeminiToolResult(False, "Both x and y are needed, as numbers.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"x": x, "y": y},
            summary=f"click screen coordinates ({x}, {y})",
            tool_runtime=tool_runtime,
        )

    if func_name == "smart_click_text":
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"text": str(args.get("text", ""))},
            summary=f"search the screen for '{args.get('text', '')}' and click the best match",
            tool_runtime=tool_runtime,
        )

    if func_name == "open_claude":
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={},
            summary="open or focus the Claude desktop app",
            tool_runtime=tool_runtime,
        )

    if func_name == "open_antigravity":
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={},
            summary="open or focus the Antigravity app",
            tool_runtime=tool_runtime,
        )

    if func_name == "open_desktop_app":
        app_name = str(args.get("name", "")).strip()
        if not app_name:
            return GeminiToolResult(False, "Please provide the desktop app name to open.")
        result = resolve_app_query(app_name)
        if not result.matches:
            return GeminiToolResult(False, f"No launchable desktop app matched '{app_name}'.")
        if not result.selected:
            names = ", ".join(entry.display_name for entry in result.matches[:5])
            return GeminiToolResult(False, f"Multiple apps matched '{app_name}': {names}. Please be more specific.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"app_id": result.selected.app_id},
            summary=f"open {result.selected.display_name}",
            tool_runtime=tool_runtime,
        )

    if func_name == "close_desktop_app":
        app_name = str(args.get("name", "")).strip()
        force = bool(args.get("force", False))
        if not app_name:
            return GeminiToolResult(False, "Please provide the desktop app name to close.")
        result = resolve_app_query(app_name)
        if not result.matches:
            return GeminiToolResult(False, f"No desktop app matched '{app_name}'.")
        if not result.selected:
            names = ", ".join(entry.display_name for entry in result.matches[:5])
            return GeminiToolResult(False, f"Multiple apps matched '{app_name}': {names}. Please be more specific.")
        summary = f"force close {result.selected.display_name}" if force else f"close {result.selected.display_name}"
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"app_id": result.selected.app_id, "force": force},
            summary=summary,
            tool_runtime=tool_runtime,
        )

    if func_name == "open_browser":
        browser = str(args.get("browser", "")).strip().lower()
        if not browser:
            return GeminiToolResult(False, "Please provide a browser name such as chrome, edge, firefox, or brave.")
        if browser not in {"edge", "chrome", "firefox", "brave"}:
            return GeminiToolResult(False, "Unsupported browser. Choose edge, chrome, firefox, or brave.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"browser": browser},
            summary=f"open {browser} in a maximized window",
            tool_runtime=tool_runtime,
        )

    if func_name == "open_vscode_folder":
        from pocket_desk_agent.handlers.antigravity import resolve_workspace_folder

        folder = str(args.get("folder", "")).strip()
        if not folder:
            return GeminiToolResult(False, "Please provide the folder path or folder name to open in VS Code.")
        resolved, folder_or_error = resolve_workspace_folder(folder)
        if not resolved:
            return GeminiToolResult(False, folder_or_error)
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"folder": folder_or_error},
            summary=f"open the folder {_shorten(folder_or_error)} in VS Code",
            tool_runtime=tool_runtime,
        )

    if func_name == "open_claude_cli":
        from pocket_desk_agent.handlers.antigravity import resolve_workspace_folder

        folder = str(args.get("folder", "")).strip()
        prompt = str(args.get("prompt", "")).strip()
        if not folder:
            return GeminiToolResult(False, "Please provide the folder path or folder name for Claude CLI.")
        resolved, folder_or_error = resolve_workspace_folder(folder)
        if not resolved:
            return GeminiToolResult(False, folder_or_error)
        summary = f"open Claude CLI in {_shorten(folder_or_error)}"
        if prompt:
            summary += f" and send {_shorten(prompt)}"
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"folder": folder_or_error, "prompt": prompt},
            summary=summary,
            tool_runtime=tool_runtime,
        )

    if func_name == "claude_cli_send_message":
        message = str(args.get("message", "")).strip()
        if not message:
            return GeminiToolResult(False, "Please provide the Claude CLI message to send.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"message": message},
            summary=f"send a message to Claude CLI: {_shorten(message)}",
            tool_runtime=tool_runtime,
        )

    if func_name == "schedule_claude_prompt":
        execute_at = str(args.get("execute_at", ""))
        prompt = str(args.get("prompt", ""))
        if not prompt.strip():
            return GeminiToolResult(False, "Please provide the prompt to schedule.")
        invalid_time = _check_schedule_time(execute_at)
        if invalid_time is not None:
            return invalid_time
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"execute_at": execute_at, "prompt": prompt},
            summary=f"schedule a Claude prompt for {execute_at}: {_shorten(prompt)}",
            tool_runtime=tool_runtime,
        )

    if func_name == "schedule_desktop_sequence":
        execute_at = str(args.get("execute_at", ""))
        name = str(args.get("name", "")).strip()
        actions = args.get("actions", [])
        invalid_time = _check_schedule_time(execute_at)
        if invalid_time is not None:
            return invalid_time
        steps, problem = _check_scheduled_actions(actions)
        if problem:
            return GeminiToolResult(False, problem)
        return await _queue_confirmation(
            user_id=user_id,
            action_type=func_name,
            args={"execute_at": execute_at, "name": name, "actions": steps},
            summary=_summarize_scheduled_sequence(execute_at, name, steps),
            tool_runtime=tool_runtime,
        )

    if func_name == "request_remote_session":
        from pocket_desk_agent.config import Config as _Config
        from pocket_desk_agent.remote.session import get_for_user as _get_for_user

        if not _Config.REMOTE_ENABLED:
            return GeminiToolResult(False, "Remote desktop feature is disabled in configuration.")
        if not _Config.REMOTE_AI_TOOLS_ENABLED:
            return GeminiToolResult(
                False,
                "AI-initiated remote-desktop requests are disabled. The user can run /remote manually.",
            )
        existing = _get_for_user(user_id)
        if existing and existing.waiting:
            return GeminiToolResult(
                True,
                "A remote session is already starting. Its link isn't online yet; the bot messages the user as "
                "soon as it opens. Don't start another one.",
            )
        if existing:
            return GeminiToolResult(
                True,
                "A remote session is already active. The viewer link is secret and is "
                "not shown here; the user can run /remoteinfo to see it.",
            )
        return await _queue_confirmation(
            user_id=user_id,
            action_type="start_remote_session_ai",
            args={},
            summary="start a live remote-desktop session (opens a public tunnel)",
            tool_runtime=tool_runtime,
        )

    if func_name == "request_stop_remote_session":
        from pocket_desk_agent.config import Config as _Config
        from pocket_desk_agent.remote.session import get_for_user as _get_for_user

        if not _Config.REMOTE_AI_TOOLS_ENABLED:
            return GeminiToolResult(
                False,
                "AI-initiated remote-desktop requests are disabled. The user can run /stopremote manually.",
            )
        existing = _get_for_user(user_id)
        if not existing:
            return GeminiToolResult(True, "No remote-desktop session is currently active.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type="stop_remote_session_ai",
            args={},
            summary="stop the active remote-desktop session",
            tool_runtime=tool_runtime,
        )

    if func_name == "get_remote_session_status":
        from pocket_desk_agent.config import Config as _Config
        from pocket_desk_agent.handlers.remote import sanitized_status

        if not _Config.REMOTE_ENABLED:
            return GeminiToolResult(True, "Remote desktop feature is disabled in configuration.")
        status = sanitized_status(user_id)
        if not status.get("active"):
            return GeminiToolResult(True, "Remote desktop session: inactive.")
        if not status.get("link_online"):
            return GeminiToolResult(
                True,
                "Remote desktop session: starting. Its link isn't online yet, because Cloudflare starts the address "
                "late. The bot messages the user as soon as it opens.",
            )
        return GeminiToolResult(
            True,
            (
                f"Remote desktop session: active.\n"
                f"URL: {status.get('url', '')}\n"
                f"Idle: {status.get('idle_seconds', 0)}s\n"
                f"Settings: {status.get('fps')} fps, quality {status.get('quality')}, "
                f"max width {status.get('max_width')}."
            ),
        )

    if func_name == "update_bot":
        from pocket_desk_agent.updater import VERSION, check_pypi_version

        info = await asyncio.get_running_loop().run_in_executor(None, check_pypi_version)
        if info.error:
            return GeminiToolResult(False, f"Could not reach PyPI: {info.error}")
        if info.up_to_date:
            return GeminiToolResult(True, f"Already on latest version v{VERSION}. No update needed.")
        return await _queue_confirmation(
            user_id=user_id,
            action_type="update_bot",
            args={},
            summary=f"upgrade the bot from v{VERSION} to v{info.remote_sha} and restart",
            tool_runtime=tool_runtime,
        )

    return GeminiToolResult(False, f"Tool '{func_name}' is not implemented.")


async def _queue_confirmation(
    user_id: int,
    action_type: str,
    args: dict[str, Any],
    summary: str,
    tool_runtime: dict[str, Any],
) -> GeminiToolResult:
    """Send an inline confirmation prompt and store the pending action."""
    bot = tool_runtime.get("bot")
    chat_id = tool_runtime.get("chat_id")
    if not bot or chat_id is None:
        return GeminiToolResult(False, "This action requires a Telegram chat context, but none was available.")

    rate_limited = _check_tool_rate_limit(user_id, "gemini_confirmation_request")
    if rate_limited is not None:
        return rate_limited

    _purge_expired_pending_actions()
    action_id = uuid.uuid4().hex[:10]
    pending_gemini_actions[action_id] = PendingGeminiAction(
        action_id=action_id,
        user_id=user_id,
        action_type=action_type,
        args=args,
        summary=summary,
        created_at=time.time(),
        chat_id=int(chat_id),
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Approve", callback_data=f"{_CONFIRM_PREFIX}{action_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"{_CANCEL_PREFIX}{action_id}"),
            ]
        ]
    )
    await bot.send_message(
        chat_id=chat_id,
        text=f"Gemini wants to {summary}. Approve this action?",
        reply_markup=keyboard,
    )
    return GeminiToolResult(
        success=True,
        result=f"Approval requested for: {summary}",
        awaiting_confirmation=True,
        confirmation_id=action_id,
    )


async def _capture_screenshot(tool_runtime: dict[str, Any]) -> GeminiToolResult:
    """Capture the current screen at full resolution, send to chat, and return inline for Gemini."""
    def _build_screenshot_bytes() -> tuple[io.BytesIO, bytes, int, int]:
        import pyautogui

        image = pyautogui.screenshot()
        w, h = image.width, image.height
        from pocket_desk_agent.automation_utils import photo_bytes

        png_buf = photo_bytes(image)
        # JPEG for Gemini inline — full resolution, no downscaling so coordinates are 1:1
        jpeg_buf = io.BytesIO()
        image.convert("RGB").save(jpeg_buf, format="JPEG", quality=70)
        return png_buf, jpeg_buf.getvalue(), w, h

    png_buf, jpeg_bytes, screen_w, screen_h = await asyncio.to_thread(_build_screenshot_bytes)

    bot = tool_runtime.get("bot")
    chat_id = tool_runtime.get("chat_id")
    result_msg = (
        f"Screenshot captured. Screen resolution: {screen_w}×{screen_h}px. "
        f"Pixel coordinates in the image map 1-to-1 to actual screen coordinates — "
        f"use them directly in click_on_screen, double_click_on_screen, or right_click_on_screen."
    )
    if bot and chat_id is not None:
        await bot.send_photo(chat_id=chat_id, photo=png_buf, caption="Current screen capture")
        return GeminiToolResult(True, result_msg, media_sent=True, image_bytes=jpeg_bytes)

    return GeminiToolResult(True, result_msg, image_bytes=jpeg_bytes)


async def _capture_labeled_screenshot(user_id: int, tool_runtime: dict[str, Any]) -> GeminiToolResult:
    """A screenshot with numbered boxes; the model clicks by number with click_label."""
    from pocket_desk_agent import screen_labels

    def _build() -> tuple[io.BytesIO, bytes, str, int]:
        labeled, targets = screen_labels.capture(user_id)
        from pocket_desk_agent.automation_utils import photo_bytes

        png_buf = photo_bytes(labeled)
        jpeg_buf = io.BytesIO()
        labeled.save(jpeg_buf, format="JPEG", quality=70)
        return png_buf, jpeg_buf.getvalue(), screen_labels.describe(targets), len(targets)

    png_buf, jpeg_bytes, listing, count = await asyncio.to_thread(_build)
    if count == 0:
        result_msg = "No clickable things were found to label. Use capture_screenshot and click_on_screen instead."
    else:
        result_msg = (
            f"Labeled screenshot with {count} numbered boxes. Click one with click_label and its number.\n"
            f"{listing}"
        )
    bot = tool_runtime.get("bot")
    chat_id = tool_runtime.get("chat_id")
    if bot and chat_id is not None:
        await bot.send_photo(chat_id=chat_id, photo=png_buf, caption=f"Screen with {count} numbered labels")
        return GeminiToolResult(True, result_msg, media_sent=True, image_bytes=jpeg_bytes)
    return GeminiToolResult(True, result_msg, image_bytes=jpeg_bytes)


async def _direct_mouse_action(
    action: str,
    text: str = "",
    x: int | None = None,
    y: int | None = None,
    direction: str = "down",
    amount: int = 3,
) -> GeminiToolResult:
    """Execute a direct mouse action (left-click / double-click / right-click / scroll) without approval."""
    def _scroll(position: dict[str, int]) -> None:
        import pyautogui

        from pocket_desk_agent.automation_utils import wheel_delta

        steps = wheel_delta(max(1, abs(amount)))
        if direction in ("left", "right"):
            # Windows has no sideways wheel in pyautogui: Shift turns it.
            steps = steps if direction == "left" else -steps
            pyautogui.keyDown("shift")
            try:
                pyautogui.scroll(steps, **position)
            finally:
                pyautogui.keyUp("shift")
        else:
            pyautogui.scroll(steps if direction == "up" else -steps, **position)

    # Scroll with no target position scrolls at the current cursor location
    if action == "scroll" and not text and x is None and y is None:
        def _do_positional_scroll() -> str:
            _scroll({})
            return f"Scrolled {direction} {amount} ticks at current cursor position."
        try:
            msg = await asyncio.to_thread(_do_positional_scroll)
            return GeminiToolResult(True, msg)
        except Exception as exc:
            logger.error("scroll failed: %s", exc)
            return GeminiToolResult(False, f"scroll failed: {exc}")

    if text:
        def _find() -> tuple[int | None, int | None, str]:
            import pyautogui
            from pocket_desk_agent.automation_utils import find_text_in_image
            screenshot = pyautogui.screenshot()
            matches = find_text_in_image(screenshot, text)
            if not matches:
                return None, None, ""
            best = matches[0]
            return best.x, best.y, best.text

        cx, cy, matched_text = await asyncio.to_thread(_find)
        if cx is None:
            return GeminiToolResult(False, f"No on-screen text matching '{text}' found.")
    elif x is not None and y is not None:
        cx, cy, matched_text = x, y, ""
    else:
        return GeminiToolResult(False, "Provide either 'text' or both 'x' and 'y'.")

    def _execute() -> str:
        import pyautogui
        label = matched_text or f"({cx}, {cy})"
        if action == "click":
            pyautogui.click(cx, cy)
            return f"Left-clicked '{label}'."
        if action == "double_click":
            pyautogui.doubleClick(cx, cy)
            return f"Double-clicked '{label}'."
        if action == "right_click":
            pyautogui.rightClick(cx, cy)
            return f"Right-clicked '{label}'."
        if action == "scroll":
            _scroll({"x": cx, "y": cy})
            return f"Scrolled {direction} {amount} ticks at ({cx}, {cy})."
        return f"Unknown action: {action}"

    try:
        msg = await asyncio.to_thread(_execute)
        return GeminiToolResult(True, msg)
    except Exception as exc:
        logger.error("mouse action '%s' failed: %s", action, exc)
        return GeminiToolResult(False, f"{action} failed: {exc}")


async def _find_text_on_screen(tool_runtime: dict[str, Any], search_text: str) -> GeminiToolResult:
    """Run OCR on the current screen, send an annotated screenshot, and return matches."""
    if not search_text.strip():
        return GeminiToolResult(False, "Please provide text to search for on the screen.")

    def _scan() -> tuple[list[Any], io.BytesIO]:
        import pyautogui
        from pocket_desk_agent.automation_utils import annotate_screenshot_with_markers, find_text_in_image, photo_bytes

        screenshot = pyautogui.screenshot()
        matches = find_text_in_image(screenshot, search_text)
        annotated_bytes = io.BytesIO()
        if matches:
            annotated = annotate_screenshot_with_markers(screenshot, matches)
            annotated_bytes = photo_bytes(annotated)
        return matches, annotated_bytes

    matches, image_bytes = await asyncio.to_thread(_scan)
    if not matches:
        return GeminiToolResult(True, f"No on-screen matches found for '{search_text}'.")

    bot = tool_runtime.get("bot")
    chat_id = tool_runtime.get("chat_id")
    if bot and chat_id is not None:
        await bot.send_photo(
            chat_id=chat_id,
            photo=image_bytes,
            caption=f"OCR results for '{search_text}'",
        )

    lines = [
        f"{index}. '{match.text}' at ({match.x}, {match.y})"
        for index, match in enumerate(matches[:15], start=1)
    ]
    summary = f"Found {len(matches)} match(es) for '{search_text}':\n" + "\n".join(lines)
    return GeminiToolResult(True, summary, media_sent=bool(bot and chat_id is not None))


def _get_battery_status_text() -> str:
    """Return the current battery status in the same spirit as /battery."""
    import psutil

    battery = psutil.sensors_battery()
    if battery is None:
        return "No battery detected. This may be a desktop or battery reporting may be unavailable."

    if battery.secsleft == psutil.POWER_TIME_UNLIMITED:
        time_remaining = "Unlimited (plugged in)"
    elif battery.secsleft == psutil.POWER_TIME_UNKNOWN:
        time_remaining = "Unknown"
    else:
        hours = battery.secsleft // 3600
        minutes = (battery.secsleft % 3600) // 60
        time_remaining = f"{hours}h {minutes}m"

    status = "Charging" if battery.power_plugged else "Not charging"
    return (
        f"Battery level: {battery.percent}%\n"
        f"Status: {status}\n"
        f"Time remaining: {time_remaining}"
    )


def _list_open_windows(user_id: int) -> str:
    """Return the current window inventory and cache the selection numbers."""
    from pocket_desk_agent.handlers._shared import window_switch_options
    from pocket_desk_agent.window_utils import format_window_inventory, list_open_windows

    windows = list_open_windows()[:40]
    if not windows:
        return "No open application windows were found."

    window_switch_options[user_id] = {
        index: {"handle": window.handle, "title": window.title}
        for index, window in enumerate(windows, start=1)
    }
    return format_window_inventory(windows)


def _focus_window(user_id: int, selection: int) -> tuple[bool, str]:
    """Activate a cached window selection."""
    from pocket_desk_agent.handlers._shared import window_switch_options
    from pocket_desk_agent.window_utils import activate_window

    selected = window_switch_options.get(user_id, {}).get(selection)
    if not selected:
        return False, "No saved window list was found for that selection. Run list_open_windows first."

    if activate_window(selected["handle"]):
        return True, f"Activated window {selection}: {selected['title']}"
    return False, "That window could not be activated. It may have been closed. Run list_open_windows again."


def _read_clipboard_text() -> str:
    """Read the current clipboard, truncating very large values."""
    import pyperclip

    content = pyperclip.paste()
    if not content:
        return "The clipboard is currently empty."
    if len(content) > 3900:
        content = content[:3900] + "\n...(truncated)"
    return f"Clipboard contents:\n\n{content}"


def _list_custom_commands_text() -> str:
    """Return a readable list of saved custom commands."""
    commands = get_registry().list_commands()
    if not commands:
        return "No saved custom commands exist yet."
    lines = [f"/{name} ({count} actions)" for name, count in commands.items()]
    return "Saved custom commands:\n" + "\n".join(lines)


def _list_schedules_text(user_id: int) -> str:
    """Return the current user's pending schedules."""
    from pocket_desk_agent.handlers.scheduling import describe_task
    from pocket_desk_agent.scheduling_utils import format_eta, get_task_due_at

    tasks = [t for t in get_scheduler_registry().get_all_pending() if t.get("user_id") == user_id]
    if not tasks:
        return "There are no pending scheduled tasks for this user."

    now = dt.datetime.now().astimezone()
    lines = []
    for index, task in enumerate(tasks, start=1):
        due_at = get_task_due_at(task)
        try:
            when = due_at.strftime("%Y-%m-%d %H:%M:%S") if due_at else str(task.get("execute_at", "")).strip()
            eta = format_eta(due_at, now=now) if due_at else "unknown ETA"
        except Exception:
            when = str(task.get("execute_at", "")).strip()
            eta = "unknown ETA"
        try:
            description = describe_task(ScheduledTask.from_dict(task))
        except Exception:
            description = str(task.get("command", "")).strip() or "task"
        lines.append(f"{index}. {task.get('id', '?')} at {when} ({eta}) -> {description}")
    return "Pending scheduled tasks:\n" + "\n".join(lines)


async def _execute_confirmed_action(pending: PendingGeminiAction, bot: Any) -> GeminiToolResult:
    """Execute an already-approved side-effecting action."""
    action_type = pending.action_type
    args = pending.args

    if action_type in {"write_file", "append_file", "delete_file", "create_directory"}:
        from pocket_desk_agent.handlers._shared import file_manager

        method = getattr(file_manager, action_type)
        if action_type in {"delete_file", "create_directory"}:
            success, message = method(pending.user_id, str(args.get("path", "")))
        else:
            success, message = method(
                pending.user_id,
                str(args.get("path", "")),
                str(args.get("content", "")),
            )
        return GeminiToolResult(success, message)

    if action_type == "shutdown_computer":
        from pocket_desk_agent.handlers.system import perform_system_shutdown

        perform_system_shutdown()
        return GeminiToolResult(True, "Shutdown requested. The computer should power off shortly.")

    if action_type == "sleep_computer":
        from pocket_desk_agent.handlers.system import perform_system_sleep

        return GeminiToolResult(True, perform_system_sleep())

    if action_type == "set_privacy_mode":
        from pocket_desk_agent.handlers.system import _set_privacy_mode_windows

        mode = str(args.get("mode", "status")).strip().lower()
        if mode not in {"on", "off"}:
            return GeminiToolResult(False, "Privacy mode confirmations only support on or off.")
        success, message = _set_privacy_mode_windows(mode == "on")
        return GeminiToolResult(success, message)

    if action_type == "run_saved_command":
        command_name = str(args.get("name", "")).strip().lstrip("/")
        if not command_name:
            return GeminiToolResult(False, "No saved command name was provided.")
        return await _run_saved_command(bot=bot, chat_id=pending.chat_id, user_id=pending.user_id, command_name=command_name)

    if action_type == "start_screen_watch":
        from pocket_desk_agent.handlers.scheduling import start_screen_watch_task
        from pocket_desk_agent.scheduling_utils import parse_duration_spec

        interval_text = str(args.get("interval", "")).strip()
        interval_delta = parse_duration_spec(interval_text)
        if not interval_delta:
            return GeminiToolResult(False, "Invalid screen watch interval. Use values like 30s, 1m, or 2m.")
        cooldown_text = str(args.get("cooldown", "")).strip()
        cooldown_seconds = 0
        if cooldown_text:
            cooldown_delta = parse_duration_spec(cooldown_text)
            if not cooldown_delta:
                return GeminiToolResult(False, "Invalid screen watch cooldown. Use values like 30s or 1m.")
            cooldown_seconds = int(cooldown_delta.total_seconds())
        success, message = start_screen_watch_task(
            user_id=pending.user_id,
            search_text=str(args.get("text", "")),
            interval_seconds=int(interval_delta.total_seconds()),
            hotkey=str(args.get("hotkey", "")),
            scope=str(args.get("scope", "screen")),
            cooldown_seconds=cooldown_seconds,
        )
        return GeminiToolResult(success, message)

    if action_type == "set_clipboard":
        import pyperclip

        text = str(args.get("text", ""))
        pyperclip.copy(text)
        return GeminiToolResult(True, f"Clipboard updated with {_shorten(text)}")

    if action_type == "press_hotkey":
        import pyautogui
        from pocket_desk_agent.automation_utils import (
            map_keys_to_pyautogui,
            press_key,
            send_hotkey,
            write_text,
        )

        keys = str(args.get("keys", ""))
        text = args.get("text")
        if keys.lower() == "type":
            if not text:
                return GeminiToolResult(False, "The special 'type' mode requires text.")
            await asyncio.to_thread(write_text, pyautogui, str(text), interval=0.05)
            return GeminiToolResult(True, f"Typed {_shorten(str(text))}")

        mapped_keys = map_keys_to_pyautogui(keys)
        if not mapped_keys:
            return GeminiToolResult(False, f"Unsupported hotkey string: {keys}")
        if len(mapped_keys) == 1:
            press_key(pyautogui, mapped_keys[0])
        else:
            send_hotkey(pyautogui, *mapped_keys)
        if text:
            await asyncio.sleep(0.4)
            await asyncio.to_thread(write_text, pyautogui, str(text), interval=0.05)
            return GeminiToolResult(True, f"Sent hotkey '{keys}' and typed {_shorten(str(text))}")
        return GeminiToolResult(True, f"Sent hotkey '{keys}'")

    if action_type == "click_coordinates":
        import pyautogui

        x = _opt_int(args.get("x")) or 0
        y = _opt_int(args.get("y")) or 0
        pyautogui.click(x, y)
        return GeminiToolResult(True, f"Clicked coordinates ({x}, {y})")

    if action_type == "smart_click_text":
        search_text = str(args.get("text", ""))
        def _find_match() -> Optional[tuple[str, int, int]]:
            import pyautogui
            from pocket_desk_agent.automation_utils import find_text_in_image

            screenshot = pyautogui.screenshot()
            matches = find_text_in_image(screenshot, search_text)
            if not matches:
                return None
            best = matches[0]
            return best.text, best.x, best.y

        best_match = await asyncio.to_thread(_find_match)
        if not best_match:
            return GeminiToolResult(False, f"No on-screen match found for '{search_text}'.")

        import pyautogui

        best_text, best_x, best_y = best_match
        pyautogui.click(best_x, best_y)
        return GeminiToolResult(True, f"Clicked '{best_text}' at ({best_x}, {best_y})")

    if action_type == "open_claude":
        return await _run_handler_action(
            user_id=pending.user_id,
            chat_id=pending.chat_id,
            bot=bot,
            handler_path="pocket_desk_agent.handlers.claude",
            handler_name="openclaude_command",
            args=[],
        )

    if action_type == "open_antigravity":
        return await _run_handler_action(
            user_id=pending.user_id,
            chat_id=pending.chat_id,
            bot=bot,
            handler_path="pocket_desk_agent.handlers.antigravity",
            handler_name="openantigravity_command",
            args=[],
        )

    if action_type == "open_desktop_app":
        entry = get_app_entry_by_id(str(args.get("app_id", "")))
        if not entry:
            return GeminiToolResult(False, "That desktop app is no longer available in the catalog.")
        success, message = launch_desktop_app(entry)
        return GeminiToolResult(success, message)

    if action_type == "close_desktop_app":
        entry = get_app_entry_by_id(str(args.get("app_id", "")))
        if not entry:
            return GeminiToolResult(False, "That desktop app is no longer available in the catalog.")
        result = close_desktop_app(entry, force=bool(args.get("force", False)))
        return GeminiToolResult(result.success, result.message)

    if action_type == "open_browser":
        from pocket_desk_agent.handlers.antigravity import launch_browser

        success, message = launch_browser(str(args.get("browser", "")))
        return GeminiToolResult(success, message)

    if action_type == "open_vscode_folder":
        from pocket_desk_agent.handlers.antigravity import open_folder_in_vscode, resolve_workspace_folder

        resolved, folder_or_error = resolve_workspace_folder(str(args.get("folder", "")))
        if not resolved:
            return GeminiToolResult(False, folder_or_error)
        success, message = await asyncio.to_thread(open_folder_in_vscode, folder_or_error)
        return GeminiToolResult(success, message)

    if action_type == "open_claude_cli":
        from pocket_desk_agent.handlers.antigravity import launch_claude_cli, resolve_workspace_folder

        resolved, folder_or_error = resolve_workspace_folder(str(args.get("folder", "")))
        if not resolved:
            return GeminiToolResult(False, folder_or_error)
        success, message = launch_claude_cli(folder_or_error, str(args.get("prompt", "")))
        return GeminiToolResult(success, message)

    if action_type == "claude_cli_send_message":
        from pocket_desk_agent.handlers.antigravity import send_prompt_to_claude_cli

        success, message = await asyncio.to_thread(
            send_prompt_to_claude_cli, str(args.get("message", ""))
        )
        return GeminiToolResult(success, message)

    if action_type == "schedule_claude_prompt":
        execute_at = _parse_schedule_time(str(args.get("execute_at", "")))
        if not execute_at:
            return GeminiToolResult(False, "Invalid schedule time. Use HH:MM or YYYY-MM-DD HH:MM.")
        prompt = str(args.get("prompt", ""))
        task = ScheduledTask(
            id=f"claude_{int(time.time())}",
            user_id=pending.user_id,
            command=f"claude_msg:{prompt}",
            execute_at=execute_at.isoformat(),
            task_type="claude_prompt",
        )
        get_scheduler_registry().add_task(task)
        return GeminiToolResult(True, f"Scheduled the Claude prompt for {execute_at.strftime('%Y-%m-%d %H:%M')}.")

    if action_type == "start_remote_session_ai":
        from pocket_desk_agent.handlers.remote import start_remote_session

        success, message = await start_remote_session(
            user_id=pending.user_id,
            chat_id=pending.chat_id,
            bot=bot,
        )
        return GeminiToolResult(success, message)

    if action_type == "stop_remote_session_ai":
        from pocket_desk_agent.handlers.remote import stop_remote_session

        success, message = await stop_remote_session(
            user_id=pending.user_id,
            bot=bot,
            reason="stopped",
        )
        return GeminiToolResult(success, message)

    if action_type == "schedule_desktop_sequence":
        execute_at = _parse_schedule_time(str(args.get("execute_at", "")))
        if not execute_at:
            return GeminiToolResult(False, "Invalid schedule time. Use HH:MM or YYYY-MM-DD HH:MM.")

        steps, problem = _check_scheduled_actions(args.get("actions", []))
        if problem:
            return GeminiToolResult(False, problem)
        actions = [CommandAction(type=step["type"], args=step["args"]) for step in steps]

        name = str(args.get("name", "")).strip() or f"gemini_schedule_{int(time.time())}"
        registry = get_registry()
        if hasattr(registry, "command_exists"):
            base_name = name
            suffix = 1
            while registry.command_exists(name):
                suffix += 1
                name = f"{base_name}_{suffix}"
        if not registry.add_command(name, actions):
            return GeminiToolResult(False, "Failed to persist the scheduled automation sequence.")

        task = ScheduledTask(
            id=f"sched_{int(time.time())}",
            user_id=pending.user_id,
            command=f"custom_cmd:{name}",
            execute_at=execute_at.isoformat(),
            task_type="custom_command",
            temporary_command=True,
        )
        get_scheduler_registry().add_task(task)
        return GeminiToolResult(True, f"Scheduled '{name}' for {execute_at.strftime('%Y-%m-%d %H:%M')} with {len(actions)} action(s).")

    if action_type == "update_bot":
        from pocket_desk_agent.updater import apply_pypi_update, restart_bot_after_delay

        loop = asyncio.get_running_loop()
        success, message = await loop.run_in_executor(None, apply_pypi_update)
        if success:
            spawn_background_task(restart_bot_after_delay(3.0, bot=bot, chat_id=pending.chat_id))
            return GeminiToolResult(True, f"{message}\n\n♻️ Restarting bot…")
        return GeminiToolResult(success, message)

    return GeminiToolResult(False, f"Unsupported approved action '{action_type}'.")


def _parse_schedule_time(time_str: str) -> Optional[dt.datetime]:
    """Parse schedule strings using the same formats as /schedule."""
    return parse_schedule_time(time_str)


def _check_schedule_time(time_str: str) -> Optional[GeminiToolResult]:
    """Return a failure result when ``time_str`` is unparseable or not in the future."""
    parsed = _parse_schedule_time(time_str.strip())
    if parsed is None:
        return GeminiToolResult(False, "Invalid schedule time. Use HH:MM or YYYY-MM-DD HH:MM.")
    if parsed <= dt.datetime.now().astimezone():
        return GeminiToolResult(False, "That time is in the past. Please provide a future time.")
    return None


def _check_scheduled_actions(raw_actions: Any) -> tuple[list[dict[str, Any]], str]:
    """(the steps to schedule, what's wrong with them or "").

    One bad step refuses the whole sequence: leaving it out would run something
    else than what was asked, at a time nobody is watching.
    """
    if not isinstance(raw_actions, list) or not raw_actions:
        return [], "Give at least one step to schedule."
    steps: list[dict[str, Any]] = []
    for number, raw in enumerate(raw_actions, start=1):
        kind = str(raw.get("type", "")).strip().lower() if isinstance(raw, dict) else ""
        if kind not in _SCHEDULABLE_ACTIONS:
            return [], (
                f"Step {number} ({kind or 'no type'}) can't be scheduled, so nothing was. "
                f"Use only: {', '.join(sorted(_SCHEDULABLE_ACTIONS))}."
            )
        given = raw.get("args", [])
        values = [str(item) for item in given] if isinstance(given, list) else [str(given)]
        if kind != "pasteenter" and not any(value.strip() for value in values):
            return [], f"Step {number} ({kind}) needs its text or keys in args, so nothing was scheduled."
        steps.append({"type": kind, "args": values})
    return steps, ""


async def _run_handler_action(
    user_id: int,
    chat_id: int,
    bot: Any,
    handler_path: str,
    handler_name: str,
    args: list[str],
) -> GeminiToolResult:
    """Run an existing handler with a lightweight proxy update/context."""
    module = __import__(handler_path, fromlist=[handler_name])
    handler = getattr(module, handler_name)
    collector = _MessageCollector(bot, chat_id)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id),
        message=collector,
    )
    context = SimpleNamespace(bot=bot, args=args)
    await handler(update, context)
    if collector.messages:
        return GeminiToolResult(True, "\n".join(collector.messages[-3:]))
    return GeminiToolResult(True, f"Completed action via {handler_name}.")


async def _run_saved_command(bot: Any, chat_id: int, user_id: int, command_name: str) -> GeminiToolResult:
    """Execute a saved custom command through the existing command runner."""
    from pocket_desk_agent.handlers.custom_commands import execute_custom_command

    collector = _MessageCollector(bot, chat_id)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id),
        message=collector,
    )
    context = SimpleNamespace(bot=bot, args=[])
    await execute_custom_command(update, context, command_name)
    if collector.messages:
        final_message = collector.messages[-1]
        return GeminiToolResult(not final_message.startswith("❌"), "\n".join(collector.messages[-3:]))
    return GeminiToolResult(True, f"Completed saved command '/{command_name}'.")


class _MessageCollector:
    """Minimal Telegram message proxy for reusing existing handlers."""

    def __init__(self, bot: Any, chat_id: int):
        self._bot = bot
        self._chat_id = chat_id
        self.messages: list[str] = []

    async def reply_text(self, text: str, **kwargs):
        """Collect the text for the tool result; nothing is sent to the chat here."""
        self.messages.append(text)
        return SimpleNamespace(text=text, kwargs=kwargs)

    async def reply_photo(self, photo: Any, caption: Optional[str] = None, **kwargs):
        """Send the photo through the real bot and remember the caption."""
        if caption:
            self.messages.append(caption)
        return await self._bot.send_photo(chat_id=self._chat_id, photo=photo, caption=caption, **kwargs)


def _summarize_file_action(func_name: str, args: dict[str, Any]) -> str:
    """Build a readable confirmation summary for file mutations.

    Writes include a preview of the content: the user is approving what will
    land on disk, and a path alone says nothing about that.
    """
    path = str(args.get("path", ""))
    if func_name in {"write_file", "append_file"}:
        content = str(args.get("content", ""))
        preview = f" with {_shorten(content, 120)} ({len(content)} chars)" if content else " with empty content"
        if func_name == "write_file":
            return f"overwrite or create the file '{path}'{preview}"
        return f"append content to the file '{path}'{preview}"
    if func_name == "delete_file":
        return f"delete the file '{path}'"
    return f"create the directory '{path}'"


def _summarize_scheduled_sequence(execute_at: str, name: str, actions: list[dict[str, Any]]) -> str:
    """Every step that will run: the user is approving what happens later, unattended."""
    label = name or "desktop sequence"
    shown = [
        f"{number}. {step['type']} {_shorten(' '.join(step['args']), 120) if step['args'] else ''}".rstrip()
        for number, step in enumerate(actions[:20], start=1)
    ]
    if len(actions) > len(shown):
        shown.append(f"…and {len(actions) - len(shown)} more")
    return f"schedule '{label}' for {execute_at} with these steps:\n" + "\n".join(shown)


def _shorten(text: str, limit: int = _MAX_TEXT_PREVIEW) -> str:
    """Return a single-line preview string suitable for confirmations."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return f"'{cleaned}'"
    return f"'{cleaned[: limit - 3]}...'"

