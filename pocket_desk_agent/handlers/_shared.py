"""Shared state, clients, and utilities for all handler modules."""

import asyncio
import logging
import platform
import secrets
import time
import functools
from typing import Awaitable, Callable, Optional
from telegram import Update
from telegram.ext import ContextTypes

from pocket_desk_agent.auth import is_user_allowed, AntigravityAuth
from pocket_desk_agent.ai_router import AIRouter
from pocket_desk_agent.gemini_client import GeminiClient
from pocket_desk_agent.nvidia_client import AnthropicClient, LocalModelClient, NvidiaClient, OpenAICompatibleClient
from pocket_desk_agent.file_manager import FileManager

# Check pywinauto availability without loading the heavy modules.
# Actual imports happen lazily inside handler functions that need them,
# so the ~15-20 MB cost is deferred until a UI automation command is used.
if platform.system() == "Windows":
    from importlib.util import find_spec as _find_spec
    PYWINAUTO_AVAILABLE = _find_spec("pywinauto") is not None
    del _find_spec
else:
    PYWINAUTO_AVAILABLE = False

logger = logging.getLogger(__name__)

# ── Shared client instances ─────────────────────────────────────────────────
auth_client = AntigravityAuth()
gemini_client = GeminiClient()
nvidia_client = NvidiaClient()
ai_router = AIRouter(
    gemini_client,
    nvidia_client,
    auth_client,
    others={
        "local": LocalModelClient(),
        "openrouter": OpenAICompatibleClient("openrouter"),
        "openai": OpenAICompatibleClient("openai"),
        "anthropic": AnthropicClient(),
    },
)
file_manager = FileManager()

# ── Recording state for custom command saver AND scheduler ──────────────────
# Structure:
# {
#   user_id: {
#     "command_name": str,
#     "actions": [...],
#     "started_at": float,
#     "scheduled_at": str | None,
#     "interval_seconds": int | None,
#     "repeat_until": str | None,
#     "temporary_command": bool,
#   }
# }
recording_sessions = {}
RECORDING_TIMEOUT_SECS = 600  # 10 minutes

# ── Per-domain state dicts ──────────────────────────────────────────────────
window_switch_options = {}       # {user_id: {num: {"handle": int, "title": str}}}
app_selection_options = {}       # {user_id: {"request_id": str, "action": str, "entries": {index: app_id}}}
app_forceclose_options = {}      # {user_id: {"app_id": str}}
build_state = {}                 # Build workflow state
build_monitor_state = {}         # {request_id|legacy_user_id: pending screenshot monitor params}
build_screenshot_tasks = {}      # {user_id: asyncio.Task} — active screenshot monitors
apk_retrieval_state = {}         # APK retrieval flow
getfile_retrieval_state = {}     # Generic file retrieval flow
recent_media_groups = {}         # {user_id: {media_group_id: {"created_at": float, "items": [{"message_id": int, "file_id": str}]}}}
MEDIA_GROUP_TTL_SECS = 3600
MEDIA_GROUP_MAX_PER_USER = 40

# Default repository base path
from pocket_desk_agent.config import Config
DEFAULT_REPO_PATH = Config.CLAUDE_DEFAULT_REPO_PATH


class RememberedLists:
    """What the buttons under a list stand for.

    A button only has room for a short number, and a chat can hold several
    older lists. Each list gets its own id, so a button always means the item
    it was shown with, never the item at that place in a newer list.
    """

    def __init__(self, ttl_secs: float = 1800, keep: int = 60) -> None:
        self._ttl_secs = ttl_secs
        self._keep = keep
        self._lists: dict[str, tuple[int, list, float]] = {}

    def add(self, user_id: int, items: list) -> str:
        list_id = secrets.token_hex(3)
        while list_id in self._lists:
            list_id = secrets.token_hex(3)
        self._lists[list_id] = (user_id, list(items), time.time())
        while len(self._lists) > self._keep:
            self._lists.pop(next(iter(self._lists)))
        return list_id

    def items(self, user_id: int, list_id: str) -> Optional[list]:
        entry = self._lists.get(list_id)
        if entry is None or entry[0] != user_id or time.time() - entry[2] > self._ttl_secs:
            return None
        return entry[1]

    def item(self, user_id: int, list_id: str, raw_index: str):
        """The item behind a button, or None when the list is too old or not theirs."""
        items = self.items(user_id, list_id)
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            return None
        return items[index] if items is not None and 0 <= index < len(items) else None

    def drop(self, list_id: str) -> None:
        self._lists.pop(list_id, None)


folder_lists = RememberedLists()  # /claudecli and /antigravityopenfolder pickers
window_lists = RememberedLists()  # /windows
upload_offers = RememberedLists(ttl_secs=600)  # large files waiting for a choice


def reset_selection_workflows(user_id: int, keep: Optional[str] = None) -> None:
    """Drop every number-reply workflow for ``user_id`` except ``keep``.

    /build, /getapk and /getfile are all driven by a bare number typed into the
    chat, and ``handle_message`` offers each reply to the workflows in a fixed
    order. A forgotten /build selection would otherwise swallow the number meant
    for /getfile and go on to run an npm script. Starting one workflow must
    therefore cancel the others. ``keep`` is "build", "apk" or "getfile".
    """
    for name, state in (
        ("build", build_state),
        ("apk", apk_retrieval_state),
        ("getfile", getfile_retrieval_state),
    ):
        if name != keep:
            state.pop(user_id, None)


def _prune_media_groups(user_id: int) -> None:
    groups = recent_media_groups.get(user_id)
    if not groups:
        return

    cutoff = time.time() - MEDIA_GROUP_TTL_SECS
    expired = [group_id for group_id, data in groups.items() if data.get("created_at", 0) < cutoff]
    for group_id in expired:
        groups.pop(group_id, None)

    if len(groups) <= MEDIA_GROUP_MAX_PER_USER:
        return

    ordered = sorted(
        groups.items(),
        key=lambda item: float(item[1].get("created_at", 0)),
        reverse=True,
    )
    keep = dict(ordered[:MEDIA_GROUP_MAX_PER_USER])
    recent_media_groups[user_id] = keep


def register_media_group_item(
    user_id: int,
    media_group_id: Optional[str],
    message_id: int,
    file_id: str,
) -> None:
    """Record one photo message that belongs to a Telegram media group."""
    group_id = str(media_group_id or "").strip()
    if not group_id or not file_id:
        return

    user_groups = recent_media_groups.setdefault(user_id, {})
    group = user_groups.setdefault(
        group_id,
        {"created_at": time.time(), "items": []},
    )
    if any(item.get("message_id") == message_id for item in group["items"]):
        return

    group["items"].append({"message_id": message_id, "file_id": file_id})
    group["items"].sort(key=lambda item: int(item.get("message_id", 0)))
    group["created_at"] = time.time()
    _prune_media_groups(user_id)


def get_media_group_file_ids(user_id: int, media_group_id: Optional[str]) -> list[str]:
    """Return ordered file_ids for a recently seen Telegram media group."""
    _prune_media_groups(user_id)
    group_id = str(media_group_id or "").strip()
    if not group_id:
        return []

    user_groups = recent_media_groups.get(user_id, {})
    group = user_groups.get(group_id)
    if not group:
        return []
    return [str(item.get("file_id", "")).strip() for item in group.get("items", []) if item.get("file_id")]

def raw_argument_text(message, args: list, skip: int = 0) -> str:
    """The words after a command as they were typed, with their line breaks.

    ``skip`` leaves out that many words at the start. Falls back to the
    split words when the message isn't where ``args`` came from.
    """
    text = getattr(message, "text", None) or ""
    for candidate in (text, (text.split(None, 1) + [""])[1] if text.split() else ""):
        if candidate.split() == list(args):
            parts = candidate.split(None, skip) if skip else [candidate.strip()]
            return parts[-1] if len(parts) > skip else ""
    return " ".join(args[skip:])


async def report_error(update: Update, context: ContextTypes.DEFAULT_TYPE, label: str, exc: BaseException) -> None:
    """Tell the user that ``label`` failed. Never raises."""
    chat_id = None
    try:
        if update and update.effective_chat:
            chat_id = update.effective_chat.id
        elif update and update.effective_message:
            chat_id = update.effective_message.chat_id
    except Exception:
        pass

    if chat_id is None:
        return  # No way to reply, just log

    short = f"{type(exc).__name__}: {str(exc)[:400]}"
    # Try Markdown first, fall back to plain text
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"\u2620\ufe0f *Error in* `{label}`\n\n"
                f"`{short}`\n\n"
                f"_The bot is still running. Try again or check /help._"
            ),
            parse_mode="Markdown",
        )
    except Exception:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"\u2620\ufe0f Error in [{label}]: {short}\n\n"
                    f"The bot is still running. Try again or check /help."
                ),
            )
        except Exception as send_err:
            logger.error(f"[safe_command] Could not send error reply: {send_err}")


_lanes: dict[tuple[asyncio.AbstractEventLoop, int, str], asyncio.Lock] = {}


def run_beside(
    update: Update, context: ContextTypes.DEFAULT_TYPE, label: str, lane: str,
    work: Callable[[], Awaitable[None]],
) -> "asyncio.Task":
    """Do slow ``work`` beside the bot's message handling.

    Telegram updates are handled one at a time: while a handler waits for an AI
    answer or an upload, no Stop, Approve or other command gets through. Work
    in the same ``lane`` of one user still runs in the order it was sent.
    """
    lock = _lanes.setdefault((asyncio.get_running_loop(), update.effective_user.id, lane), asyncio.Lock())

    async def run() -> None:
        async with lock:
            try:
                await work()
            except Exception as exc:
                logger.error("%s failed: %s", label, exc, exc_info=True)
                await report_error(update, context, label, exc)

    from pocket_desk_agent.async_utils import spawn_background_task

    return spawn_background_task(run())


def safe_command(func):
    """
    Decorator that wraps every command/message/callback handler to:
      1. Enforce authorization — silently reject unauthorized users
      2. Enforce per-user rate limits — politely reject if over quota
      3. Catch any Exception that escapes the wrapped handler
      4. Send a sanitized error message to the user's chat
      5. Never re-raise, so the bot process never crashes
    """
    from pocket_desk_agent.rate_limiter import rate_limiter

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        # ── Centralized auth check ──────────────────────────────────
        # Replaces 60+ per-handler is_user_allowed() calls.
        # Fail closed: an update with no identifiable sender (anonymous
        # admin, channel post, ...) must not reach a handler.
        if not update or not update.effective_user or not is_user_allowed(update):
            sender = update.effective_user.id if update and update.effective_user else "unknown"
            logger.debug(f"Unauthorized access attempt by user {sender}")
            return

        # ── Private chats only ──────────────────────────────────────
        # Output (screenshots, clipboard, remote links) goes to the chat the
        # command came from; in a group every member could read it.
        chat = getattr(update, "effective_chat", None)
        if chat is not None and getattr(chat, "type", "private") != "private" and not Config.ALLOW_GROUP_CHATS:
            logger.warning(
                "Ignoring command from non-private chat %s (type=%s); set ALLOW_GROUP_CHATS=true to allow.",
                getattr(chat, "id", "?"), chat.type,
            )
            try:
                await context.bot.send_message(
                    chat_id=chat.id,
                    text="🔒 For safety this bot only works in a private chat with you. "
                         "(Set ALLOW_GROUP_CHATS=true in the config to override.)",
                )
            except Exception:
                pass
            return

        # ── Rate limiting ───────────────────────────────────────────
        # The command name is derived from the handler function name
        # (e.g. "screenshot_command" → "screenshot").  For message
        # handlers that don't follow the pattern, fall back to the
        # raw function name so they still get the default limit.
        user_id = update.effective_user.id if update and update.effective_user else 0
        cmd_key = func.__name__.replace("_command", "")
        # An Approve / Decline tap answers a request the bot itself sent, and
        # an agent may send many in a minute; limiting them would leave the
        # agent waiting until the request expires.
        query = getattr(update, "callback_query", None)
        query_data = getattr(query, "data", None) if query is not None else None
        is_approval_tap = isinstance(query_data, str) and query_data.startswith("apv:")
        if not is_approval_tap and not rate_limiter.check(user_id, cmd_key):
            chat_id = None
            try:
                if update and update.effective_chat:
                    chat_id = update.effective_chat.id
            except Exception:
                pass
            if chat_id:
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"⏳ Rate limited — please wait before using /{cmd_key} again."
                            if func.__name__.endswith("_command")
                            else "⏳ That was a lot in one minute, so I didn't take this one. Wait a little, then send it again."
                        ),
                    )
                except Exception:
                    pass
            return

        # Typing another slash command abandons a menu prompt that was waiting
        # for input, so a later message isn't taken as that input by surprise.
        message = getattr(update, "message", None)
        text = getattr(message, "text", None) if message is not None else None
        is_command = isinstance(text, str) and text.startswith("/") and func.__name__ != "handle_message"
        # A button tap abandons a waiting prompt too; a button that asks for
        # input sets a fresh one while it runs.
        # /cancel does this itself, so it can say whether anything stopped.
        if func.__name__ != "cancel_command" and (
            is_command or getattr(update, "callback_query", None) is not None
        ):
            from pocket_desk_agent.handlers.menu import drop_menu_input

            # Also deletes the prompt, or Telegram keeps showing its reply bar.
            await drop_menu_input(getattr(context, "bot", None), user_id)
        if is_command:

            # 👀 on the command right away, so the user sees it arrived even
            # when the work takes a while (a standard, non-Premium reaction).
            from pocket_desk_agent.async_utils import spawn_background_task
            from pocket_desk_agent.telegram_ux import REACTION_RECEIVED, react

            spawn_background_task(
                react(context.bot, message.chat_id, message.message_id, REACTION_RECEIVED)
            )

        try:
            await func(update, context)
        except Exception as exc:
            if is_command:
                from pocket_desk_agent.telegram_ux import REACTION_FAILED, react

                await react(context.bot, message.chat_id, message.message_id, REACTION_FAILED)
            logger.error(
                f"[safe_command] Unhandled error in {func.__name__}: {exc}",
                exc_info=True,
            )
            await report_error(update, context, func.__name__.replace("_command", "").replace("_", " "), exc)

    return wrapper


def _recording_expired(session: dict) -> bool:
    last = session.get("last_step_at") or session.get("started_at") or time.time()
    return time.time() - last > RECORDING_TIMEOUT_SECS


def end_expired_recordings() -> list[tuple[int, str]]:
    """Drop recordings nobody added a step to for a while: [(user id, name)]."""
    ended = [(user_id, session.get("command_name", "")) for user_id, session in recording_sessions.items()
             if _recording_expired(session)]
    for user_id, _name in ended:
        recording_sessions.pop(user_id, None)
    return ended


def record_action_if_active(user_id: int, action_type: str, args: list) -> bool:
    """
    Record an action if user has an active recording session.
    Returns True if recorded (caller should NOT execute the action).
    Returns False if no session (caller should execute normally).
    A session without a new step for RECORDING_TIMEOUT_SECS no longer counts.
    """
    session = recording_sessions.get(user_id)
    if session is None or _recording_expired(session):
        return False  # The scheduler loop tells the user about an expired one.
    session["last_step_at"] = time.time()

    from pocket_desk_agent.command_registry import CommandAction
    action = CommandAction(type=action_type, args=[str(arg) for arg in args])
    session["actions"].append(action)
    logger.info("Recorded action for user %s: %s (%d arg(s))", user_id, action_type, len(args))
    return True
