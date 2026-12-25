"""Task scheduling command handlers."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import platform
import re
import time
from typing import Callable, Iterable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.async_utils import reply_long_text
from pocket_desk_agent.handlers._shared import (
    RECORDING_TIMEOUT_SECS,
    recording_sessions,
)
from pocket_desk_agent.desktop_adapters import (
    activate_adapter_window,
    find_adapter_window,
    window_region,
)
from pocket_desk_agent.scheduler_registry import ScheduledTask, get_scheduler_registry
from pocket_desk_agent.scheduling_utils import (
    DURATION_PATTERN,
    format_duration,
    format_eta,
    get_task_due_at,
    local_now,
    parse_duration_spec,
    parse_repeat_expression,
    parse_schedule_time as _parse_schedule_time,
    parse_iso_datetime,
)

logger = logging.getLogger(__name__)

REPEAT_MIN_INTERVAL_SECONDS = 15
# "Continue" is left out on purpose: Antigravity's first-run screen has a
# single "Continue" button that accepts its Terms of Service, and the watcher
# would click it. Users can still pass labels=Continue explicitly.
DEFAULT_PERMISSION_LABELS = ("Allow", "Run", "Approve")
# Never clicked, whatever labels the user gives: Claude's "Always allow"
# switches the whole session to Accept edits rather than allowing one action.
_NEVER_CLICK_PREFIXES = ("always allow",)
# Buttons that turn an on-screen approval down, as Claude and Antigravity name them.
DECLINE_PERMISSION_LABELS = ("Deny", "Decline", "Reject")
# /watchperm modes: "ask" sends Approve / Decline buttons to Telegram and only
# clicks after a tap; "auto" clicks the approve button by itself (the old way).
PERMISSION_WATCH_MODES = ("ask", "auto")
SCREEN_WATCH_MAX_DURATION_DAYS = 3650
SCREEN_WATCH_SCOPES = {"screen", "claude", "antigravity"}


def parse_schedule_time(time_str: str) -> Optional[dt.datetime]:
    """Parse schedule strings into local timezone-aware datetimes."""
    return _parse_schedule_time(time_str)


def _parse_schedule_args(args: list[str]) -> tuple[Optional[dt.datetime], int]:
    """Parse command args and return (execute_at, consumed_arg_count)."""
    if not args:
        return None, 0

    if len(args) >= 2:
        combined = f"{args[0]} {args[1]}"
        parsed_combined = parse_schedule_time(combined)
        if parsed_combined:
            return parsed_combined, 2

    parsed_single = parse_schedule_time(args[0])
    if parsed_single:
        return parsed_single, 1

    return None, 0


def describe_task(task: ScheduledTask) -> str:
    """Return a compact human-readable summary of a scheduled task."""
    if task.task_type == "system_shutdown" or task.command == "system_shutdown":
        return "System shutdown"

    if task.task_type == "screen_watch":
        metadata = task.metadata or {}
        search_text = str(metadata.get("search_text", "")).strip() or "screen text"
        action_mode = str(metadata.get("action_mode", "hotkey")).strip().lower()
        hotkey = str(metadata.get("hotkey", "")).strip()
        scope = str(metadata.get("scope", "screen")).strip().lower() or "screen"
        cooldown_seconds = int(metadata.get("cooldown_seconds", 0) or 0)
        if action_mode == "notify":
            summary = f"Screen watcher ({scope}): '{search_text}' -> notify"
        else:
            summary = f"Screen watcher ({scope}): '{search_text}' -> {hotkey or 'hotkey'}"
        if cooldown_seconds > 0:
            summary += f" [cooldown {format_duration(cooldown_seconds)}]"
        return summary

    if task.task_type == "permission_watch":
        metadata = task.metadata or {}
        target = str(metadata.get("target", "desktop")).title()
        labels = _normalize_permission_labels(metadata.get("labels"))
        return f"{target} permission watcher ({', '.join(labels)})"

    if task.command.startswith("claude_msg:"):
        prompt = task.command.replace("claude_msg:", "", 1).strip()
        if len(prompt) > 60:
            prompt = f"{prompt[:57]}..."
        return f"Claude prompt: {prompt}"

    if task.command.startswith("custom_cmd:"):
        command_name = task.command.replace("custom_cmd:", "", 1).strip()
        return f"Automation: {command_name}"

    return task.command.strip() or task.id


def cleanup_scheduled_task_artifacts(task: ScheduledTask) -> None:
    """Delete temporary backing commands after a scheduled task finishes."""
    if not task.temporary_command:
        return
    if not task.command.startswith("custom_cmd:"):
        return

    command_name = task.command.replace("custom_cmd:", "", 1).strip()
    if not command_name:
        return

    try:
        from pocket_desk_agent.command_registry import get_registry

        get_registry().delete_command(command_name)
    except Exception as exc:
        logger.warning(
            "Failed to clean up temporary command '%s': %s",
            command_name,
            exc,
        )


def parse_screen_watch_request(
    raw_text: str,
) -> Optional[tuple[str, int, str, str, int]]:
    """Parse ``<text> every <interval> press <hotkey>`` with optional scope/cooldown."""
    normalized = " ".join(raw_text.strip().split())
    match = re.fullmatch(
        rf"(.+?)\s+every\s+({DURATION_PATTERN})\s+(?:(?:press|send|hit)\s+)?(.+)",
        normalized,
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    search_text = match.group(1).strip()
    interval_spec = match.group(2).strip()
    hotkey = match.group(3).strip()
    scope = "screen"
    cooldown_seconds = 0

    while hotkey:
        cooldown_match = re.search(
            rf"\s+cooldown\s+({DURATION_PATTERN})\s*$", hotkey, flags=re.IGNORECASE
        )
        if cooldown_match:
            cooldown_delta = parse_duration_spec(cooldown_match.group(1).strip())
            if not cooldown_delta:
                return None
            cooldown_seconds = int(cooldown_delta.total_seconds())
            hotkey = hotkey[: cooldown_match.start()].strip()
            continue

        scope_match = re.search(
            r"\s+(?:in|within|on)\s+(screen|claude|antigravity)\s*$",
            hotkey,
            flags=re.IGNORECASE,
        )
        if scope_match:
            scope = scope_match.group(1).strip().lower()
            hotkey = hotkey[: scope_match.start()].strip()
            continue
        if re.search(r"\scooldown\s", hotkey, flags=re.IGNORECASE):
            return None  # "cooldown soon"

        break

    interval_delta = parse_duration_spec(interval_spec)
    if (
        not search_text
        or not hotkey
        or not interval_delta
        or scope not in SCREEN_WATCH_SCOPES
    ):
        return None

    return (
        search_text,
        int(interval_delta.total_seconds()),
        hotkey,
        scope,
        cooldown_seconds,
    )


def parse_screen_notify_request(
    raw_text: str,
) -> Optional[tuple[str, int, str, int]]:
    """Parse ``<text> every <interval>`` with optional scope/cooldown."""
    normalized = " ".join(raw_text.strip().split())
    match = re.fullmatch(
        rf"(.+?)\s+every\s+({DURATION_PATTERN})(.*)",
        normalized,
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    search_text = match.group(1).strip()
    interval_spec = match.group(2).strip()
    suffix = (match.group(3) or "").strip()
    scope = "screen"
    cooldown_seconds = 0

    while suffix:
        cooldown_match = re.search(
            rf"(?:^|\s)cooldown\s+({DURATION_PATTERN})\s*$", suffix, flags=re.IGNORECASE
        )
        if cooldown_match:
            cooldown_delta = parse_duration_spec(cooldown_match.group(1).strip())
            if not cooldown_delta:
                return None
            cooldown_seconds = int(cooldown_delta.total_seconds())
            suffix = suffix[: cooldown_match.start()].strip()
            continue

        scope_match = re.search(
            r"(?:^|\s)(?:in|within|on)\s+(screen|claude|antigravity)\s*$",
            suffix,
            flags=re.IGNORECASE,
        )
        if scope_match:
            scope = scope_match.group(1).strip().lower()
            suffix = suffix[: scope_match.start()].strip()
            continue
        return None  # something that isn't understood, e.g. an unknown app

    interval_delta = parse_duration_spec(interval_spec)
    if (
        not search_text
        or not interval_delta
        or scope not in SCREEN_WATCH_SCOPES
    ):
        return None
    return (
        search_text,
        int(interval_delta.total_seconds()),
        scope,
        cooldown_seconds,
    )


def start_screen_watch_task(
    user_id: int,
    search_text: str,
    interval_seconds: int,
    hotkey: str = "",
    *,
    scope: str = "screen",
    cooldown_seconds: int = 0,
    action_mode: str = "hotkey",
) -> tuple[bool, str]:
    """Create a long-running screen watcher that repeats until manually stopped."""
    cleaned_text = search_text.strip()
    cleaned_hotkey = hotkey.strip()
    cleaned_scope = scope.strip().lower() or "screen"
    cleaned_action_mode = action_mode.strip().lower() or "hotkey"
    if not cleaned_text:
        return False, "Please provide the screen text to monitor."
    if cleaned_action_mode not in {"hotkey", "notify"}:
        return False, "Action mode must be either 'hotkey' or 'notify'."
    if cleaned_action_mode == "hotkey" and not cleaned_hotkey:
        return False, "Please provide the hotkey to send when the text appears."
    if cleaned_scope not in SCREEN_WATCH_SCOPES:
        supported = ", ".join(sorted(SCREEN_WATCH_SCOPES))
        return False, f"Scope must be one of: {supported}."
    if interval_seconds < REPEAT_MIN_INTERVAL_SECONDS:
        return (
            False,
            f"Repeat interval must be at least {REPEAT_MIN_INTERVAL_SECONDS} seconds.",
        )
    if cooldown_seconds < 0:
        return False, "Cooldown cannot be negative."

    now = local_now()
    repeat_until = now + dt.timedelta(days=SCREEN_WATCH_MAX_DURATION_DAYS)
    task = ScheduledTask(
        id=f"screenwatch_{int(time.time())}",
        user_id=user_id,
        command="screen_watch",
        execute_at=now.isoformat(),
        task_type="screen_watch",
        interval_seconds=interval_seconds,
        repeat_until=repeat_until.isoformat(),
        next_run_at=now.isoformat(),
        metadata={
            "search_text": cleaned_text,
            "hotkey": cleaned_hotkey,
            "scope": cleaned_scope,
            "cooldown_seconds": cooldown_seconds,
            "action_mode": cleaned_action_mode,
            "until_stopped": True,
        },
    )
    get_scheduler_registry().add_task(task)

    message = (
        "Screen watcher started.\n\n"
        f"Watching for: {cleaned_text}\n"
        f"Scope: {cleaned_scope}\n"
        f"Checks every: {format_duration(interval_seconds)}\n"
    )
    if cleaned_action_mode == "notify":
        message += "Action: notify in Telegram\n"
    else:
        message += f"Action: {cleaned_hotkey}\n"
    if cooldown_seconds > 0:
        message += f"Cooldown: {format_duration(cooldown_seconds)}\n"
    message += (
        f"Task ID: {task.id}\n\n"
        "It will keep running until you stop it with /stopscreenwatch or /cancelschedule."
    )

    return (
        True,
        message,
    )


def stop_screen_watch_tasks(
    user_id: int, task_id: Optional[str] = None
) -> tuple[bool, str]:
    """Stop one or more pending screen watchers for the current user."""
    registry = get_scheduler_registry()
    pending = [
        ScheduledTask.from_dict(task)
        for task in registry.get_all_pending()
        if task.get("user_id") == user_id and task.get("task_type") == "screen_watch"
    ]

    if task_id:
        target = next((task for task in pending if task.id == task_id), None)
        if not target:
            return False, f"No active screen watcher found with ID {task_id}."
        removed = registry.pop_task(target.id)
        if not removed:
            return False, f"Failed to stop screen watcher {task_id}."
        return True, f"Stopped screen watcher {removed.id}."

    if not pending:
        return False, "There are no active screen watchers to stop."

    stopped_ids: list[str] = []
    for task in pending:
        removed = registry.pop_task(task.id)
        if removed:
            stopped_ids.append(removed.id)

    if not stopped_ids:
        return False, "Failed to stop the active screen watchers."

    return True, "Stopped screen watchers:\n" + "\n".join(stopped_ids)


async def claudeschedule_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /claudeschedule <time> <prompt>."""
    if not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /claudeschedule <HH:MM> <prompt>\n"
            "   or: /claudeschedule <YYYY-MM-DD HH:MM> <prompt>\n"
            "Example: /claudeschedule 18:30 run the build script"
        )
        return

    execute_at, consumed = _parse_schedule_args(context.args)
    if not execute_at:
        await update.message.reply_text(
            "Invalid time format. Use HH:MM or YYYY-MM-DD HH:MM."
        )
        return

    prompt_parts = context.args[consumed:]
    if not prompt_parts:
        await update.message.reply_text(
            "Please include a prompt to send.\n"
            "Example: /claudeschedule 18:30 run the build script"
        )
        return

    if execute_at <= local_now():
        await update.message.reply_text(
            "That time is in the past. Please provide a future time."
        )
        return

    prompt = " ".join(prompt_parts)
    task = ScheduledTask(
        id=f"claude_{int(time.time() * 1000)}",
        user_id=update.effective_user.id,
        command=f"claude_msg:{prompt}",
        execute_at=execute_at.isoformat(),
        task_type="claude_prompt",
    )
    get_scheduler_registry().add_task(task)

    await update.message.reply_text(
        "Claude prompt scheduled.\n\n"
        f"Prompt: {prompt}\n"
        f"Runs at: {execute_at.strftime('%Y-%m-%d %H:%M:%S')}"
    )


async def schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /schedule <time> and record a one-shot automation."""
    if not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /schedule <HH:MM>\n"
            "Example: /schedule 21:00\n\n"
            "After this, send the automation commands you want to run once.\n"
            "Type /done to save or /cancelrecord to abort."
        )
        return

    execute_at, consumed = _parse_schedule_args(context.args)
    if not execute_at:
        await update.message.reply_text(
            "Invalid time format. Use HH:MM or YYYY-MM-DD HH:MM."
        )
        return
    if consumed != len(context.args):
        await update.message.reply_text(
            "/schedule only accepts a time value.\n"
            "Examples: /schedule 21:00 or /schedule 2026-05-01 09:30"
        )
        return
    if execute_at <= local_now():
        await update.message.reply_text(
            "That time is in the past. Please provide a future time."
        )
        return

    user_id = update.effective_user.id
    if user_id in recording_sessions:
        await update.message.reply_text(
            "You already have an active recording session.\n"
            "Use /done to save it or /cancelrecord to discard it first."
        )
        return

    recording_sessions[user_id] = {
        "command_name": f"scheduled_{int(time.time())}",
        "actions": [],
        "started_at": time.time(),
        "scheduled_at": execute_at.isoformat(),
        "temporary_command": True,
    }

    await update.message.reply_text(
        _recording_prompt(
            heading="Scheduled recording started.",
            timing=f"Runs once at {execute_at.strftime('%Y-%m-%d %H:%M')}.",
        )
    )


async def scheduleshutdown_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /scheduleshutdown <time> with confirmation at schedule-time."""
    if not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /scheduleshutdown <HH:MM>\n"
            "   or: /scheduleshutdown <YYYY-MM-DD HH:MM>\n"
            "Example: /scheduleshutdown 23:45"
        )
        return

    execute_at, consumed = _parse_schedule_args(context.args)
    if not execute_at:
        await update.message.reply_text(
            "Invalid time format. Use HH:MM or YYYY-MM-DD HH:MM."
        )
        return
    if consumed != len(context.args):
        await update.message.reply_text(
            "/scheduleshutdown only accepts a time value.\n"
            "Examples: /scheduleshutdown 23:45 or /scheduleshutdown 2026-05-01 23:45"
        )
        return

    if execute_at <= local_now():
        await update.message.reply_text(
            "Please provide a future time for shutdown scheduling."
        )
        return

    user_id = update.effective_user.id
    execute_at_iso = execute_at.isoformat()
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Yes, schedule shutdown",
                    callback_data=f"confirm_sched_shutdown:{user_id}:{execute_at_iso}",
                ),
                InlineKeyboardButton(
                    "Cancel",
                    callback_data=f"cancel_sched_shutdown:{user_id}:{execute_at_iso}",
                ),
            ]
        ]
    )

    await update.message.reply_text(
        "Confirm scheduled shutdown.\n\n"
        f"Time: {execute_at.strftime('%Y-%m-%d %H:%M:%S')}\n"
        "At that time the bot will shut down the computer immediately.\n\n"
        "You can still cancel later with /cancelschedule.",
        reply_markup=keyboard,
    )


async def repeatschedule_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /repeatschedule every <interval> for <duration>."""
    if not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /repeatschedule every <interval> for <duration>\n"
            "Example: /repeatschedule every 1m for 15m\n\n"
            "After this, send the automation commands to repeat.\n"
            "The first run starts as soon as you save with /done."
        )
        return

    parsed = parse_repeat_expression(context.args)
    if not parsed:
        await update.message.reply_text(
            "Invalid repeat format. Example: /repeatschedule every 1m for 15m"
        )
        return

    interval_seconds, duration = parsed
    if interval_seconds < REPEAT_MIN_INTERVAL_SECONDS:
        await update.message.reply_text(
            f"Repeat interval must be at least {REPEAT_MIN_INTERVAL_SECONDS} seconds."
        )
        return

    user_id = update.effective_user.id
    if user_id in recording_sessions:
        await update.message.reply_text(
            "You already have an active recording session.\n"
            "Use /done to save it or /cancelrecord to discard it first."
        )
        return

    now = local_now()
    repeat_until = now + duration
    recording_sessions[user_id] = {
        "command_name": f"repeat_{int(time.time())}",
        "actions": [],
        "started_at": time.time(),
        "scheduled_at": now.isoformat(),
        "interval_seconds": interval_seconds,
        "repeat_until": repeat_until.isoformat(),
        "temporary_command": True,
    }

    await update.message.reply_text(
        _recording_prompt(
            heading="Repeating recording started.",
            timing=(
                f"Runs every {format_duration(interval_seconds)} until "
                f"{repeat_until.strftime('%Y-%m-%d %H:%M:%S')}."
            ),
        )
    )


async def watchperm_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /watchperm <claude|antigravity|codex> every <interval> for <duration>."""
    if not update.message:
        return

    if platform.system() != "Windows":
        await update.message.reply_text("/watchperm is only available on Windows.")
        return

    if len(context.args) < 5:
        await update.message.reply_text(
            "Usage: /watchperm <claude|antigravity|codex> every <interval> for <duration> [labels=Allow,Run] [mode=ask|auto]\n"
            "Example: /watchperm claude every 1m for 15m"
        )
        return

    target = context.args[0].strip().lower()
    if target not in _AGENT_DESKTOP_APP_NAMES:
        await update.message.reply_text(
            "Target must be 'claude', 'antigravity' or 'codex'."
        )
        return

    labels = list(DEFAULT_PERMISSION_LABELS)
    mode = "ask"
    repeat_tokens: list[str] = []
    for arg in context.args[1:]:
        if arg.lower().startswith("labels="):
            labels = _normalize_permission_labels(arg.split("=", 1)[1])
        elif arg.lower().startswith("mode="):
            mode = arg.split("=", 1)[1].strip().lower()
            if mode not in PERMISSION_WATCH_MODES:
                await update.message.reply_text("mode must be ask (buttons in Telegram, the default) or auto.")
                return
        else:
            repeat_tokens.append(arg)

    if target in ASK_ONLY_TARGETS and mode != "ask":
        await update.message.reply_text(
            f"{target.title()} can only be watched in ask mode, so nothing is clicked without your tap."
        )
        return

    parsed = parse_repeat_expression(repeat_tokens)
    if not parsed:
        await update.message.reply_text(
            "Invalid repeat format. Example: /watchperm claude every 1m for 15m"
        )
        return

    interval_seconds, duration = parsed
    if interval_seconds < REPEAT_MIN_INTERVAL_SECONDS:
        await update.message.reply_text(
            f"Repeat interval must be at least {REPEAT_MIN_INTERVAL_SECONDS} seconds."
        )
        return

    now = local_now()
    repeat_until = now + duration
    task = ScheduledTask(
        id=f"watch_{target}_{int(time.time())}",
        user_id=update.effective_user.id,
        command=f"permission_watch:{target}",
        execute_at=now.isoformat(),
        task_type="permission_watch",
        interval_seconds=interval_seconds,
        repeat_until=repeat_until.isoformat(),
        next_run_at=now.isoformat(),
        metadata={"target": target, "labels": labels, "mode": mode},
    )
    get_scheduler_registry().add_task(task)

    await update.message.reply_text(
        f"{target.title()} permission watcher started.\n\n"
        f"Checks every: {format_duration(interval_seconds)}\n"
        f"Stops at: {repeat_until.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"Labels: {', '.join(labels)}\n"
        + (
            "Mode: ask — each prompt comes here with Approve and Decline buttons; nothing is clicked without a tap.\n"
            if mode == "ask"
            else "Mode: auto — the approve button is clicked by itself.\n"
        )
        + f"Task ID: {task.id}\n\n"
        "The first scan starts on the next scheduler check. Use /cancelschedule to stop it early."
    )


async def watchscreen_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /watchscreen <text> every <interval> press <hotkey>."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "/watchscreen is currently only available on Windows."
        )
        return

    raw_text = update.message.text.partition(" ")[2].strip()
    parsed = parse_screen_watch_request(raw_text)
    if not parsed:
        await update.message.reply_text(
            "Usage: /watchscreen <text> every <interval> press <hotkey>\n"
            "Example: /watchscreen Allow command every 1m press ctrl+enter in claude cooldown 30s\n\n"
            "Optional suffixes:\n"
            "- in <screen|claude|antigravity>\n"
            "- cooldown <duration>\n\n"
            "The watcher keeps running until you stop it with /stopscreenwatch."
        )
        return

    search_text, interval_seconds, hotkey, scope, cooldown_seconds = parsed
    success, message = start_screen_watch_task(
        user_id=update.effective_user.id,
        search_text=search_text,
        interval_seconds=interval_seconds,
        hotkey=hotkey,
        scope=scope,
        cooldown_seconds=cooldown_seconds,
    )
    await update.message.reply_text(message)
    if not success:
        logger.warning(
            "watchscreen rejected for user %s: %s", update.effective_user.id, message
        )


async def watchnotify_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /watchnotify <text> every <interval>."""
    if not update.message or not update.effective_user:
        return

    if platform.system() != "Windows":
        await update.message.reply_text(
            "/watchnotify is currently only available on Windows."
        )
        return

    raw_text = update.message.text.partition(" ")[2].strip()
    parsed = parse_screen_notify_request(raw_text)
    if not parsed:
        await update.message.reply_text(
            "Usage: /watchnotify <text> every <interval>\n"
            "Example: /watchnotify Usage limit reached every 30s in claude cooldown 2m\n\n"
            "Optional suffixes:\n"
            "- in <screen|claude|antigravity>\n"
            "- cooldown <duration>\n\n"
            "The watcher keeps running until you stop it with /stopscreenwatch."
        )
        return

    search_text, interval_seconds, scope, cooldown_seconds = parsed
    success, message = start_screen_watch_task(
        user_id=update.effective_user.id,
        search_text=search_text,
        interval_seconds=interval_seconds,
        hotkey="",
        scope=scope,
        cooldown_seconds=cooldown_seconds,
        action_mode="notify",
    )
    await update.message.reply_text(message)
    if not success:
        logger.warning(
            "watchnotify rejected for user %s: %s", update.effective_user.id, message
        )


async def watchstatus_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /watchstatus by listing active watcher tasks only."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    pending = [
        ScheduledTask.from_dict(task)
        for task in get_scheduler_registry().get_all_pending()
        if task.get("user_id") == user_id
        and task.get("task_type") in {"screen_watch", "permission_watch"}
    ]
    if not pending:
        await update.message.reply_text("No active watchers. Use /watchscreen, /watchnotify, or /watchperm.")
        return

    lines = ["Active watchers:\n"]
    for task in pending:
        lines.append(f"- {describe_task(task)}")
        lines.append(f"  Task ID: {task.id}")
    lines.append("")
    lines.append("Stop with /stopscreenwatch <task_id> or /cancelschedule <task_id>")
    await reply_long_text(update.message, "\n".join(lines))


async def stopscreenwatch_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /stopscreenwatch [task_id]."""
    if not update.message or not update.effective_user:
        return

    task_id = context.args[0].strip() if context.args else None
    if task_id and task_id.lower() == "all":
        task_id = None

    success, message = stop_screen_watch_tasks(
        user_id=update.effective_user.id,
        task_id=task_id,
    )
    await update.message.reply_text(message)
    if not success:
        logger.warning(
            "stopscreenwatch returned no-op for user %s: %s",
            update.effective_user.id,
            message,
        )


async def listschedules_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /listschedules."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    pending = [
        ScheduledTask.from_dict(task)
        for task in get_scheduler_registry().get_all_pending()
        if task.get("user_id") == user_id
    ]

    if not pending:
        await update.message.reply_text(
            "No pending scheduled tasks.\n\n"
            "Use /schedule, /scheduleshutdown, /repeatschedule, /watchperm, or /claudeschedule."
        )
        return

    now = local_now()
    lines = ["Pending scheduled tasks:\n"]
    for index, task in enumerate(pending, start=1):
        due_at = get_task_due_at(task.to_dict())
        due_text = due_at.strftime("%Y-%m-%d %H:%M:%S") if due_at else "unknown"
        eta = format_eta(due_at, now=now) if due_at else "unknown"
        lines.append(f"{index}. {describe_task(task)}")
        lines.append(f"   Next run: {due_text} ({eta})")
        if task.task_type == "screen_watch" and task.interval_seconds:
            lines.append(
                "   Repeats: every "
                f"{format_duration(task.interval_seconds)} until stopped manually"
            )
            lines.append(f"   Runs completed: {task.run_count}")
        elif task.interval_seconds and task.repeat_until:
            repeat_until = parse_iso_datetime(task.repeat_until)
            if repeat_until:
                lines.append(
                    "   Repeats: every "
                    f"{format_duration(task.interval_seconds)} until "
                    f"{repeat_until.strftime('%Y-%m-%d %H:%M:%S')}"
                )
            lines.append(f"   Runs completed: {task.run_count}")
        lines.append(f"   Task ID: {task.id}")
        lines.append("")

    lines.append("Cancel a task with the buttons below, or /cancelschedule <task_id>")
    # Many tasks/watchers easily exceed Telegram's 4096-character limit.
    await reply_long_text(update.message, "\n".join(lines).strip())

    from pocket_desk_agent.handlers.list_buttons import scheduled_tasks_markup

    await update.message.reply_text(
        "Cancel a task:",
        reply_markup=scheduled_tasks_markup(
            user_id,
            [task.id for task in pending],
            [f"{index}. {describe_task(task)}" for index, task in enumerate(pending, start=1)],
        ),
    )


async def cancelschedule_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /cancelschedule <task_id>."""
    if not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /cancelschedule <task_id>\n\n"
            "Find the task ID with /listschedules."
        )
        return

    task_id = context.args[0].strip()
    registry = get_scheduler_registry()
    existing = next(
        (
            ScheduledTask.from_dict(task)
            for task in registry.get_all_pending()
            if task.get("id") == task_id
        ),
        None,
    )

    if not existing:
        await update.message.reply_text(f"No pending task found with ID {task_id}.")
        return

    if existing.user_id != update.effective_user.id:
        await update.message.reply_text("You can only cancel your own scheduled tasks.")
        return

    removed = registry.pop_task(task_id)
    if not removed:
        await update.message.reply_text(f"Failed to cancel task {task_id}.")
        return

    cleanup_scheduled_task_artifacts(removed)
    await update.message.reply_text(
        "Scheduled task cancelled.\n\n" f"Task: {describe_task(removed)}"
    )


async def execute_scheduled_task(
    task: ScheduledTask, bot
) -> tuple[bool, Optional[str]]:
    """Execute a single scheduled task."""
    from pocket_desk_agent.config import Config

    if task.user_id not in Config.AUTHORIZED_USER_IDS:
        # The owner was removed from AUTHORIZED_USER_IDS after scheduling it.
        logger.warning("Skipping scheduled task %s: owner %s is no longer authorized", task.id, task.user_id)
        return False, "The user who scheduled this task is no longer authorized."
    try:
        if task.task_type == "system_shutdown" or task.command == "system_shutdown":
            return await _execute_scheduled_shutdown(task, bot)

        if task.task_type == "screen_watch" or task.command == "screen_watch":
            return await _execute_screen_watch(task, bot)

        if task.task_type == "permission_watch" or task.command.startswith(
            "permission_watch:"
        ):
            return await _execute_permission_watch(task, bot)

        if task.command.startswith("claude_msg:"):
            return await _execute_scheduled_claude_prompt(task, bot)

        if task.command.startswith("custom_cmd:"):
            return await _execute_scheduled_custom_command(task, bot)

        return False, f"Unsupported scheduled task: {task.command}"
    except Exception as exc:
        logger.error(
            "Error executing scheduled task %s: %s", task.id, exc, exc_info=True
        )
        return False, str(exc)


async def _notify(bot, task: ScheduledTask, text: str) -> bool:
    """Tell the task's owner. A message that can't be sent never stops the task."""
    try:
        await bot.send_message(chat_id=task.user_id, text=text)
        return True
    except Exception as exc:
        logger.warning("Couldn't send a message about task %s: %s", task.id, exc)
        return False


async def run_custom_actions(actions: Iterable) -> None:
    """Run a sequence of saved custom actions without a Telegram update object."""
    import pyautogui
    import pyperclip

    from pocket_desk_agent.automation_utils import (
        find_text_in_image,
        map_keys_to_pyautogui,
        press_key,
        send_hotkey,
        typewrite_text,
    )

    for action in actions:
        if action.type == "hotkey":
            if action.args:
                keys = map_keys_to_pyautogui(action.args[0])
                if not keys:
                    logger.warning(
                        "Scheduled hotkey skipped because no keys were parsed"
                    )
                else:
                    # Same semantics as the live /hotkey command: the optional
                    # text goes on the clipboard FIRST so a paste hotkey pastes
                    # it. (Typing it afterwards pasted stale clipboard content
                    # and then typed the text a second time.)
                    if len(action.args) > 1:
                        pyperclip.copy(action.args[1])
                        await asyncio.sleep(0.2)
                    if len(keys) == 1:
                        press_key(pyautogui, keys[0])
                    else:
                        send_hotkey(pyautogui, *keys)

        elif action.type == "typetext":
            if action.args:
                await asyncio.to_thread(typewrite_text, pyautogui, action.args[0], interval=0.02)

        elif action.type == "clipboard":
            if action.args:
                pyperclip.copy(action.args[0])

        elif action.type == "findtext":
            if action.args:
                try:
                    screenshot = await asyncio.to_thread(pyautogui.screenshot)
                    matches = await asyncio.to_thread(
                        find_text_in_image, screenshot, action.args[0]
                    )
                    logger.info(
                        "[scheduler] findtext '%s': %s",
                        action.args[0],
                        "found" if matches else "not found",
                    )
                except Exception as exc:
                    logger.warning("[scheduler] findtext failed: %s", exc)

        elif action.type == "smartclick":
            if action.args:
                screenshot = await asyncio.to_thread(pyautogui.screenshot)
                matches = await asyncio.to_thread(find_text_in_image, screenshot, action.args[0])
                if not matches:
                    # The steps after it would type into whatever is there instead.
                    raise RuntimeError(f"'{action.args[0]}' isn't on the screen, so I stopped before the next step.")
                pyautogui.click(matches[0].x, matches[0].y)
                logger.info("[scheduler] smartclick '%s' at (%s, %s)", action.args[0], matches[0].x, matches[0].y)

        elif action.type == "clicktext":
            if len(action.args) >= 2:
                pyautogui.click(int(action.args[0]), int(action.args[1]))

        elif action.type == "pasteenter":
            send_hotkey(pyautogui, "ctrl", "v")
            await asyncio.sleep(0.3)
            press_key(pyautogui, "enter")

        elif action.type == "typeenter":
            if action.args:
                if action.args[0] == "_":
                    text_to_type = "".join(action.args[1:])
                else:
                    text_to_type = " ".join(action.args)
                await asyncio.to_thread(
                    typewrite_text, pyautogui, text_to_type, interval=0.02
                )
                press_key(pyautogui, "enter")

        elif action.type == "scrollup":
            amount = int(action.args[0]) if action.args else 500
            _scroll_active_window(pyautogui, amount)

        elif action.type == "scrolldown":
            amount = int(action.args[0]) if action.args else 500
            _scroll_active_window(pyautogui, -amount)

        await asyncio.sleep(0.5)


async def _execute_scheduled_claude_prompt(
    task: ScheduledTask, bot
) -> tuple[bool, Optional[str]]:
    prompt = task.command.replace("claude_msg:", "", 1)
    await _notify(
        bot, task,
        f"Executing scheduled Claude prompt:\n{prompt}",
    )

    from pocket_desk_agent.handlers.claude import (
        ensure_claude_open,
        send_prompt_to_claude,
    )

    # ensure_claude_open / send_prompt_to_claude block for many seconds
    # (app launch waits, OCR, typing) — keep them off the event loop.
    window = await asyncio.to_thread(ensure_claude_open)
    if not window:
        raise RuntimeError("Could not open or find the Claude desktop app")

    def _activate_claude_window() -> None:
        try:
            window.activate()
        except Exception:
            pass

    await asyncio.to_thread(_activate_claude_window)
    await asyncio.sleep(1.5)

    await asyncio.to_thread(send_prompt_to_claude, window, prompt)

    await _notify(
        bot, task,
        "Scheduled Claude prompt sent successfully.",
    )
    return True, None


async def _execute_scheduled_custom_command(
    task: ScheduledTask, bot
) -> tuple[bool, Optional[str]]:
    command_name = task.command.replace("custom_cmd:", "", 1)
    await _notify(
        bot, task,
        f"Executing scheduled automation: {command_name}",
    )

    from pocket_desk_agent.command_registry import get_registry

    actions = get_registry().get_command(command_name)
    if not actions:
        raise RuntimeError(f"Command '{command_name}' not found")

    await run_custom_actions(actions)

    if not task.interval_seconds:
        await _notify(
            bot, task,
            f"Scheduled automation '{command_name}' completed.",
        )
    return True, None


async def _execute_scheduled_shutdown(
    task: ScheduledTask, bot
) -> tuple[bool, Optional[str]]:
    try:
        await _notify(
            bot, task,
            "Scheduled shutdown is triggering now.",
        )
    except Exception as exc:
        logger.warning(
            "Failed to send pre-shutdown notification for task %s: %s", task.id, exc
        )

    from pocket_desk_agent.handlers.system import perform_system_shutdown

    await asyncio.to_thread(perform_system_shutdown)
    return True, None


async def _execute_screen_watch(task: ScheduledTask, bot) -> tuple[bool, Optional[str]]:
    """Search the full screen for text and send a hotkey when it appears."""
    if platform.system() != "Windows":
        return False, "Screen watcher is only available on Windows."

    metadata = task.metadata or {}
    search_text = str(metadata.get("search_text", "")).strip()
    hotkey = str(metadata.get("hotkey", "")).strip()
    scope = str(metadata.get("scope", "screen")).strip().lower() or "screen"
    action_mode = str(metadata.get("action_mode", "hotkey")).strip().lower() or "hotkey"
    cooldown_seconds = int(metadata.get("cooldown_seconds", 0) or 0)
    if not search_text:
        return False, "Screen watcher metadata is missing search_text."
    if action_mode not in {"hotkey", "notify"}:
        return False, "Screen watcher action_mode must be hotkey or notify."
    if action_mode == "hotkey" and not hotkey:
        return False, "Screen watcher metadata is missing hotkey."
    if scope not in SCREEN_WATCH_SCOPES:
        return (
            False,
            f"Screen watcher scope must be one of: {', '.join(sorted(SCREEN_WATCH_SCOPES))}.",
        )

    try:
        import pyautogui
        from pocket_desk_agent.automation_utils import (
            find_text_in_image,
            grab_region,
            map_keys_to_pyautogui,
            press_key,
            send_hotkey,
        )
    except ImportError as exc:
        return False, f"Missing dependency: {exc}"

    # Screen grabs and OCR take hundreds of ms to seconds — run them in a
    # worker thread so the bot's event loop stays responsive.
    screenshot = None
    window = None
    if scope == "screen":
        screenshot = await asyncio.to_thread(pyautogui.screenshot)
    else:
        window = await asyncio.to_thread(_find_permission_target_window, scope)
        if not window:
            logger.info("Screen watcher skipped because %s window was not found", scope)
            return True, None
        region = _window_region(window)
        if not region:
            logger.info(
                "Screen watcher skipped because %s window bounds were invalid", scope
            )
            return True, None
        screenshot = await asyncio.to_thread(grab_region, region)

    try:
        # Only whether the text is there matters, so one exact match is enough.
        matches = await asyncio.to_thread(
            find_text_in_image, screenshot, search_text, stop_on_exact=True
        )
    except Exception as exc:
        logger.warning("Screen watcher OCR failed for '%s': %s", search_text, exc)
        return False, str(exc)

    if not matches:
        logger.info("Screen watcher found no match for '%s'", search_text)
        return True, None

    if cooldown_seconds > 0:
        last_triggered_at = parse_iso_datetime(
            str(metadata.get("last_triggered_at") or "")
        )
        if last_triggered_at:
            next_allowed = last_triggered_at + dt.timedelta(seconds=cooldown_seconds)
            if next_allowed > local_now():
                logger.info(
                    "Screen watcher cooldown active for user %s: '%s' -> %s",
                    task.user_id,
                    search_text,
                    hotkey if action_mode == "hotkey" else "notify",
                )
                return True, None

    if action_mode == "hotkey":
        keys = map_keys_to_pyautogui(hotkey)
        if not keys:
            return False, f"Could not parse hotkey '{hotkey}'."

        # The text was found inside the app's window, so the key must go to
        # that window — not to whatever the user happens to be working in.
        if window is not None and not await _activate_window(window):
            logger.warning("Screen watcher: %s couldn't be brought to the front, so no key was sent", scope)
            return True, None

        if len(keys) == 1:
            await asyncio.to_thread(press_key, pyautogui, keys[0])
        else:
            await asyncio.to_thread(send_hotkey, pyautogui, *keys)

    if cooldown_seconds > 0 and action_mode != "notify":
        metadata["last_triggered_at"] = local_now().isoformat()
        get_scheduler_registry().update_task_metadata(task.id, metadata)

    if action_mode == "notify":
        action_text = "posted a notification"
        detail_text = f"Screen watcher detected '{search_text}' in {scope}."
    else:
        action_text = f"sent '{hotkey}'"
        detail_text = (
            f"Screen watcher detected '{search_text}' in {scope} and sent '{hotkey}'."
        )

    told = await _notify(
        bot, task,
        detail_text,
    )
    if cooldown_seconds > 0 and action_mode == "notify" and told:
        metadata["last_triggered_at"] = local_now().isoformat()
        get_scheduler_registry().update_task_metadata(task.id, metadata)
    logger.info(
        "Screen watcher triggered for user %s in %s: '%s' -> %s",
        task.user_id,
        scope,
        search_text,
        action_text,
    )
    return True, None


_AGENT_DESKTOP_APP_NAMES = {"claude": "Claude", "antigravity": "Antigravity", "codex": "Codex"}
# The Codex app's buttons haven't been checked on a real PC yet, so it is
# watched in ask mode only: nothing there is ever clicked without a tap.
ASK_ONLY_TARGETS = {"codex"}
_ANSWERED = "answered"
_PERMISSION_FIND_LIMIT = 50


def _buttons_called(elements: list, label: str) -> list:
    """The buttons named ``label``, or ``label`` and more words, except the ones never to click."""
    wanted = label.strip().lower()
    names = [(element, element.name.strip().lower()) for element in elements]
    return [
        element for element, name in names
        if (name == wanted or name.startswith(wanted + " ")) and not name.startswith(_NEVER_CLICK_PREFIXES)
    ]


def _all_buttons(app: str, labels: list[str]) -> list:
    """Every button in ``app``, in one look: in a long chat each look takes seconds.

    Raises ``agent_desktop.SearchFailed`` when the window couldn't be read.
    """
    from pocket_desk_agent import agent_desktop

    try:
        return agent_desktop.find_elements(app, role="button", limit=0, strict=True)
    except agent_desktop.SearchFailed as exc:
        if exc.code != "TREE_TOO_LARGE":
            raise
    # Too many buttons for one answer. The name is matched as a part of a name
    # ("Run" also finds "Rerun"), so the limit leaves room for those.
    return [
        element for label in labels
        for element in agent_desktop.find_elements(app, role="button", name=label, limit=_PERMISSION_FIND_LIMIT, strict=True)
    ]


def _permission_click_via_agent_desktop(target: str, labels: list[str]) -> Optional[str]:
    """Click one approval button through agent-desktop.

    Returns the clicked label, "" when it decided to click nothing (several
    candidate buttons), or None when agent-desktop isn't available or found no
    button, so the OCR route should run.
    """
    from pocket_desk_agent import agent_desktop

    app = _AGENT_DESKTOP_APP_NAMES.get(target)
    if not app or not agent_desktop.is_available():
        return None
    try:
        buttons = _all_buttons(app, labels)
    except agent_desktop.SearchFailed:
        return None
    candidates = {element.ref: element for label in labels for element in _buttons_called(buttons, label)}
    if not candidates:
        return None
    if len(candidates) != 1:
        logger.info(
            "Permission watcher skipped %s: agent-desktop found %d possible buttons",
            target, len(candidates),
        )
        return ""
    element = next(iter(candidates.values()))
    ok, error = agent_desktop.click(element.ref)
    if not ok:
        logger.warning("agent-desktop click on '%s' failed: %s", element.name, error)
        return None
    logger.info("Permission watcher clicked '%s' in %s via agent-desktop", element.name, target)
    return element.name


def _foreground_handle() -> Optional[int]:
    """Current foreground window handle (Windows), or None."""
    try:
        from pocket_desk_agent.window_utils import foreground_window_handle

        return foreground_window_handle()
    except Exception:
        return None


def _restore_foreground(previous: Optional[int], watched_window) -> None:
    """Give focus back to what the user had in front after a scan that clicked nothing.

    Watchers run every minute or so; without this every scan pulled the
    Claude/Antigravity window over whatever the user was typing in.
    """
    if not previous or previous == getattr(watched_window, "_hWnd", None):
        return
    try:
        from pocket_desk_agent.window_utils import activate_window

        activate_window(int(previous))
    except Exception as exc:
        logger.debug("Could not restore the previous foreground window: %s", exc)


# target -> (prompt signature, approval request id) of the prompt already sent.
_asked_permission_prompts: dict[str, tuple[tuple, str]] = {}
_ask_mode_warned: set[str] = set()


def _find_permission_buttons(target: str, labels: list[str]) -> tuple[list, list]:
    """(approve buttons, decline buttons) agent-desktop sees in the target app.

    "Always allow" and the like are never returned as approve buttons. Raises
    ``agent_desktop.SearchFailed`` when the window couldn't be read.
    """
    app = _AGENT_DESKTOP_APP_NAMES.get(target)
    if not app:
        return [], []
    buttons = _all_buttons(app, [*labels, *DECLINE_PERMISSION_LABELS])

    def called(wanted: list[str]) -> list:
        return list({element.ref: element for label in wanted for element in _buttons_called(buttons, label)}.values())

    return called(labels), called(list(DECLINE_PERMISSION_LABELS))


_MORE_ALLOW_PREFIX = "more allow options"
_ALLOW_ONCE = "allow once"


def _find_more_allow_button(target: str):
    """Claude Code's prompt hides one-time Allow behind a "More allow options" menu."""
    from pocket_desk_agent import agent_desktop

    app = _AGENT_DESKTOP_APP_NAMES.get(target)
    if not app:
        return None
    found = [
        e for e in agent_desktop.find_elements(
            app, role="button", name="More allow options", limit=_PERMISSION_FIND_LIMIT, strict=True)
        if e.name.strip().lower().startswith(_MORE_ALLOW_PREFIX)
    ]
    return found[0] if len(found) == 1 else None


_PROMPT_CHANGED = "The prompt on the PC has changed since this message, so nothing was clicked."
_MENU_WAIT_SECS = 20


def _click_allow_once_from_menu(target: str, unchanged: Callable[[], bool]) -> str:
    """Open "More allow options" and click "Allow once" in it, nothing else.

    ``unchanged`` says whether the prompt is still the one the user answered; it
    is asked last, as close to the click as it gets.
    """
    import time as _time

    from pocket_desk_agent import agent_desktop

    app = _AGENT_DESKTOP_APP_NAMES.get(target, target)
    more = _find_more_allow_button(target)
    if more is None:
        return "The prompt has changed or closed on the PC, so nothing was clicked."
    if not unchanged():
        return _PROMPT_CHANGED
    ok, error = agent_desktop.click(more.ref)
    if not ok:
        return f"Couldn't open the allow options: {error}"
    end = _time.monotonic() + _MENU_WAIT_SECS
    while _time.monotonic() < end:
        _time.sleep(0.25)
        matches = [
            e for e in agent_desktop.find_elements(app, name="Allow once", limit=_PERMISSION_FIND_LIMIT)
            if e.name.strip().lower() == _ALLOW_ONCE
        ]
        if len(matches) == 1:
            ok, error = agent_desktop.click(matches[0].ref)
            return f"Clicked 'Allow once' in {target.title()}." if ok else f"The click failed: {error}"
    return (
        "I opened the allow options but couldn't find a single 'Allow once' entry, so nothing was allowed. "
        "The prompt is still open on the PC."
    )


def _click_permission_button(target: str, labels, exact_name: str, unchanged: Callable[[], bool]) -> str:
    """Find the button named ``exact_name`` again and click it. Returns a result line."""
    from pocket_desk_agent import agent_desktop

    approve, decline = _find_permission_buttons(target, list(labels))
    matches = [e for e in approve + decline if e.name.strip().lower() == exact_name.strip().lower()]
    if len(matches) != 1:
        return "The prompt has changed or closed on the PC, so nothing was clicked."
    if not unchanged():
        return _PROMPT_CHANGED
    ok, error = agent_desktop.click(matches[0].ref)
    return f"Clicked '{matches[0].name}' in {target.title()}." if ok else f"The click failed: {error}"


async def _permission_ask_via_telegram(task: ScheduledTask, bot, target: str, labels: list[str]) -> tuple[bool, Optional[str]]:
    """Send an on-screen approval prompt to Telegram; click only after a tap."""
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.integrations import approvals

    if not await asyncio.to_thread(agent_desktop.is_available):
        if task.id not in _ask_mode_warned:
            _ask_mode_warned.add(task.id)
            await _notify(
                bot, task,
                (
                    f"The {target.title()} approval watcher needs agent-desktop to send prompts here as buttons. "
                    "Send /setup agent-desktop to install it, or start the watcher with mode=auto. Nothing will be clicked."
                ),
            )
        return True, None

    app_name = _AGENT_DESKTOP_APP_NAMES.get(target, target)
    via_menu = False
    context_text = ""
    try:
        approve, decline = await asyncio.to_thread(_find_permission_buttons, target, labels)
        if not approve and len(decline) == 1:
            more = await asyncio.to_thread(_find_more_allow_button, target)
            if more is not None:
                approve, via_menu = [more], True
        if len(approve) == 1:
            context_text = await asyncio.to_thread(agent_desktop.last_text, app_name, max_chars=700, strict=True)
    except agent_desktop.SearchFailed as exc:
        # Not seen is not gone: what was asked before stays open until the next look.
        logger.info("Permission watcher (ask) couldn't read %s: %s", target, exc.code or "no answer")
        return True, None
    if not approve:
        previous = _asked_permission_prompts.pop(target, None)
        if previous and previous[1] != _ANSWERED:
            approvals.withdraw(previous[1], bot, "The prompt closed on the PC.")
        return True, None
    if len(approve) != 1:
        logger.info("Permission watcher (ask) skipped %s: %d possible approve buttons", target, len(approve))
        return True, None

    approve_button = approve[0]
    decline_button = decline[0] if len(decline) == 1 else None
    signature = (approve_button.name, decline_button.name if decline_button else "", context_text[-300:])
    previous = _asked_permission_prompts.get(target)
    if previous and previous[0] == signature and (previous[1] == _ANSWERED or approvals.is_open(previous[1])):
        return True, None  # already asked (or answered) about this very prompt
    if previous and previous[1] != _ANSWERED:
        # A different prompt is showing now: the old buttons must not click it.
        approvals.withdraw(previous[1], bot, "A newer prompt replaced this one, so nothing was clicked.")

    def still_same_prompt() -> bool:
        return agent_desktop.last_text(app_name, max_chars=700, strict=True)[-300:] == signature[2]

    async def on_choice(choice: str) -> str:
        # Don't ask again about this prompt, whatever the answer.
        _asked_permission_prompts[target] = (signature, _ANSWERED)
        if choice != approvals.APPROVE and decline_button is None:
            return "There's no Deny button to press, so nothing was clicked. The prompt is still open on the PC."
        button = approve_button if choice == approvals.APPROVE else decline_button
        try:
            if choice == approvals.APPROVE and via_menu:
                return await asyncio.to_thread(_click_allow_once_from_menu, target, still_same_prompt)
            return await asyncio.to_thread(_click_permission_button, target, labels, button.name, still_same_prompt)
        except agent_desktop.SearchFailed:
            # Nothing was clicked yet, so the prompt may be asked about again.
            if _asked_permission_prompts.get(target) == (signature, _ANSWERED):
                del _asked_permission_prompts[target]
            return (
                f"I couldn't read the {app_name} window in time, so nothing was clicked. "
                "While I'm watching it, I'll ask again if the prompt is still open."
            )

    approve_label = "Allow once" if via_menu else approve_button.name
    options = [(approvals.APPROVE, f"✅ {approve_label}"[:40])]
    options.append((approvals.DECLINE, f"❌ {decline_button.name}"[:40] if decline_button else "❌ Leave it"))
    summary = (context_text.strip() or "A prompt is waiting in the window.")
    request_id = await approvals.offer(
        bot,
        user_id=task.user_id,
        chat_id=task.user_id,
        app=app_name,
        summary=summary,
        options=options,
        on_choice=on_choice,
        ttl=30 * 60,
    )
    _asked_permission_prompts[target] = (signature, request_id)
    return True, None


async def _execute_permission_watch(
    task: ScheduledTask, bot
) -> tuple[bool, Optional[str]]:
    if platform.system() != "Windows":
        return False, "Permission watcher is only available on Windows."

    metadata = task.metadata or {}
    target = str(metadata.get("target", "")).lower()
    labels = _normalize_permission_labels(metadata.get("labels"))
    if target not in _AGENT_DESKTOP_APP_NAMES:
        return False, "Permission watcher target must be 'claude', 'antigravity' or 'codex'."

    try:
        import pyautogui
        from pocket_desk_agent.automation_utils import find_text_in_image, grab_region
    except ImportError as exc:
        return False, f"Missing dependency: {exc}"

    # Tasks saved before ask mode existed keep clicking by themselves.
    if str(metadata.get("mode", "auto")).lower() == "ask" or target in ASK_ONLY_TARGETS:
        return await _permission_ask_via_telegram(task, bot, target, labels)

    window = await asyncio.to_thread(_find_permission_target_window, target)
    if not window:
        logger.info(
            "Permission watcher skipped because %s window was not found", target
        )
        return True, None

    # agent-desktop clicks the button through UI Automation without bringing
    # the window to the front, so try it before the screenshot + OCR route.
    handled = await asyncio.to_thread(_permission_click_via_agent_desktop, target, labels)
    if handled is not None:
        clicked_label = handled
        if clicked_label:
            await _notify(
                bot, task,
                f"{target.title()} permission watcher clicked '{clicked_label}'.",
            )
        return True, None

    previous_foreground = _foreground_handle()
    if not await _activate_window(window):
        # Another window is on top: its text would be read and clicked instead.
        logger.warning("Permission watcher: %s couldn't be brought to the front", target)
        return True, None

    region = _window_region(window)
    if not region:
        logger.info(
            "Permission watcher skipped because %s window bounds were invalid", target
        )
        return True, None

    screenshot = await asyncio.to_thread(grab_region, region)
    # OCR scores single words, so "Allow" also lands on the "allow" inside
    # Claude's "Always allow" button. Find those buttons once and drop any
    # label hit that falls inside one.
    blocked_boxes = []
    for phrase in _NEVER_CLICK_PREFIXES:
        try:
            blocked = await asyncio.to_thread(find_text_in_image, screenshot, phrase)
        except Exception as exc:
            logger.warning("Permission watcher OCR failed for '%s' on %s: %s", phrase, target, exc)
            blocked = []
        blocked_boxes.extend(
            (m.left, m.top, m.left + m.width, m.top + m.height) for m in blocked
        )
    candidates = []
    for label in labels:
        try:
            matches = await asyncio.to_thread(find_text_in_image, screenshot, label)
        except Exception as exc:
            logger.warning(
                "Permission watcher OCR failed for label '%s' on %s: %s",
                label,
                target,
                exc,
            )
            continue

        for match in matches:
            if match.confidence < 87.0:
                continue
            if any(
                left <= match.x <= right and top <= match.y <= bottom
                for left, top, right, bottom in blocked_boxes
            ):
                continue
            candidates.append(
                {
                    "label": label,
                    "x": region[0] + match.x,
                    "y": region[1] + match.y,
                    "confidence": match.confidence,
                }
            )

    if not candidates:
        logger.info("Permission watcher found no approval prompts in %s", target)
        _restore_foreground(previous_foreground, window)
        return True, None

    if len(candidates) != 1:
        logger.info(
            "Permission watcher skipped %s because OCR found %s possible buttons",
            target,
            len(candidates),
        )
        _restore_foreground(previous_foreground, window)
        return True, None

    candidate = candidates[0]
    await asyncio.to_thread(pyautogui.click, candidate["x"], candidate["y"])
    await _notify(
        bot, task,
        (
            f"{target.title()} permission watcher clicked '{candidate['label']}' "
            f"at ({candidate['x']}, {candidate['y']})."
        ),
    )
    logger.info(
        "Permission watcher clicked '%s' in %s at (%s, %s)",
        candidate["label"],
        target,
        candidate["x"],
        candidate["y"],
    )
    return True, None


def _recording_prompt(*, heading: str, timing: str) -> str:
    timeout_minutes = RECORDING_TIMEOUT_SECS // 60
    return (
        f"{heading}\n\n"
        f"{timing}\n\n"
        "Now send the commands you want to record.\n"
        "Nothing executes until you finish with /done.\n\n"
        "Supported recorded actions:\n"
        "- /hotkey <keys>\n"
        "- /clipboard <text>\n"
        "- /findtext <text>\n"
        "- /smartclick <text>\n"
        "- /clicktext <x> <y>\n"
        "- /pasteenter\n"
        "- /typeenter <text>\n"
        "- /scroll up|down [amount]\n\n"
        f"Use /done to save or /cancelrecord to abort. Stops by itself after {timeout_minutes} minutes without a new step."
    )


def _normalize_permission_labels(raw_labels) -> list[str]:
    if isinstance(raw_labels, str):
        source = raw_labels.split(",")
    elif isinstance(raw_labels, (list, tuple, set)):
        source = raw_labels
    else:
        source = DEFAULT_PERMISSION_LABELS

    labels: list[str] = []
    seen: set[str] = set()
    for item in source:
        label = str(item).strip()
        if not label:
            continue
        normalized = label.casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        labels.append(label)
    return labels or list(DEFAULT_PERMISSION_LABELS)


def _find_permission_target_window(target: str):
    return find_adapter_window(target)


async def _activate_window(window) -> bool:
    return await activate_adapter_window(window)


def _window_region(window) -> Optional[tuple[int, int, int, int]]:
    return window_region(window)


def _scroll_active_window(pyautogui, amount: int) -> None:
    from pocket_desk_agent.automation_utils import wheel_delta

    try:
        import pygetwindow as gw

        active_window = gw.getActiveWindow()
    except Exception:
        active_window = None

    if active_window:
        target_x = active_window.left + int(active_window.width * 0.90)
        target_y = active_window.top + int(active_window.height * 0.5)
    else:
        screen_width, screen_height = pyautogui.size()
        target_x = int(screen_width * 0.90)
        target_y = int(screen_height * 0.5)

    pyautogui.moveTo(target_x, target_y, duration=0.1)
    pyautogui.click()
    pyautogui.scroll(wheel_delta(amount))
