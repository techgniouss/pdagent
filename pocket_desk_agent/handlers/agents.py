"""Coding agents from Telegram: Codex, Claude Code, Antigravity, and more.

Commands (each works only when its tool is installed; /agents shows which):

* ``/codex <prompt>`` — Codex through its app-server. ``/codex`` alone lists
  your Codex threads as buttons; ``/codex new`` starts fresh; ``/codex stop``.
* ``/claudecode <prompt>`` — Claude Code through the Agent SDK.
  ``/claudecode continue`` picks up your latest session, ``new``, ``stop``,
  ``remote`` (Remote Control link), ``remote stop``.
* ``/agy <prompt>`` — Antigravity through ``agy acp``. ``new``, ``stop``.
* ``/deskdive <task>`` — DeskDive screen control, after an Approve tap.
  ``status``, ``stop``.
* ``/t3 <prompt>`` — a T3 Code thread. ``list``, ``new``.
* ``/agents`` — what is installed.

Every approval an agent asks for arrives as one message naming the agent and
what it wants, with Approve and Decline buttons. Nothing is approved without
a tap; no answer within 15 minutes counts as Decline.

Agent turns run in the background, because Telegram updates are handled one
at a time and the approval taps must still get through while an agent works.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import ContextTypes

from pocket_desk_agent.async_utils import reply_later, spawn_background_task, split_message
from pocket_desk_agent.handlers.setup import agent_desktop_markup, offer_agent_desktop
from pocket_desk_agent.integrations import approvals, tools
from pocket_desk_agent.integrations.base import SessionInfo, TurnResult, short
from pocket_desk_agent.integrations.rpc import RpcError

logger = logging.getLogger(__name__)

AGENT_PREFIX = "agt"
_EDIT_EVERY_SECS = 1.5
_LIVE_TAIL_CHARS = 3500
_RETRY_SECS = 3.0

CODEX, CLAUDE, AGY = "cdx", "cc", "agy"
NAMES = {CODEX: "Codex", CLAUDE: "Claude Code", AGY: "Antigravity"}
COMMANDS = {CODEX: "codex", CLAUDE: "claudecode", AGY: "agy"}


@dataclass
class _UserAgent:
    session_id: Optional[str] = None
    continue_last: bool = False
    task: Optional["asyncio.Task[Any]"] = None
    listed: list[SessionInfo] = field(default_factory=list)
    list_id: str = ""  # which list the buttons belong to
    # Folder the conversation works in; agents keep conversations per folder.
    cwd: Optional[str] = None
    # Goes up when the user picks another conversation, so a turn that ends
    # later doesn't switch back to its own.
    version: int = 0
    group: str = ""  # approvals of the turn that's running


_state: dict[tuple[int, str], _UserAgent] = {}
_t3_threads: dict[int, str] = {}
_SESSIONS_FILE = "agent_sessions.json"
_saved_sessions: Optional[dict[str, Any]] = None


def _sessions_path():
    from pocket_desk_agent.app_paths import app_path

    return app_path(_SESSIONS_FILE)


def _load_saved() -> dict[str, Any]:
    """Conversation ids kept across restarts (an /update restarts the bot)."""
    global _saved_sessions
    if _saved_sessions is None:
        try:
            data = json.loads(_sessions_path().read_text(encoding="utf-8"))
            _saved_sessions = {
                str(k): v for k, v in data.items() if isinstance(v, str) or (isinstance(v, dict) and v.get("id"))
            } if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _saved_sessions = {}
    return _saved_sessions


def _remember(user_id: int, key: str, session_id: Optional[str], cwd: Optional[str] = None) -> None:
    saved = _load_saved()
    slot = f"{user_id}:{key}"
    if session_id:
        saved[slot] = {"id": session_id, "cwd": cwd} if cwd else session_id
    else:
        saved.pop(slot, None)
    try:
        path = _sessions_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(saved, indent=1), encoding="utf-8")
    except OSError as exc:
        logger.debug("Couldn't save agent conversation ids: %s", exc)


def _get(user_id: int, key: str) -> _UserAgent:
    state = _state.get((user_id, key))
    if state is None:
        saved = _load_saved().get(f"{user_id}:{key}")
        if isinstance(saved, dict):
            state = _UserAgent(session_id=str(saved["id"]), cwd=saved.get("cwd") or None)
        else:
            state = _UserAgent(session_id=saved)
        _state[(user_id, key)] = state
    return state


def _set_session(user_id: int, key: str, session_id: Optional[str], continue_last: bool = False) -> None:
    state = _get(user_id, key)
    state.session_id, state.continue_last, state.cwd = session_id, continue_last, None
    state.version += 1
    _remember(user_id, key, session_id)


def _cwd(user_id: int) -> str:
    from pocket_desk_agent.handlers._shared import file_manager

    return str(file_manager.get_current_dir(user_id))


def _turn_cwd(user_id: int, state: _UserAgent) -> str:
    """The folder for the next turn: the conversation's own, else the current one."""
    if state.session_id and state.cwd and Path(state.cwd).is_dir():
        return state.cwd
    return _cwd(user_id)


def _backend(key: str):
    if key == CODEX:
        from pocket_desk_agent.integrations.codex import backend
    elif key == CLAUDE:
        from pocket_desk_agent.integrations.claude_code import backend
    else:
        from pocket_desk_agent.integrations.antigravity_acp import backend
    return backend


_INSTALL = {
    CODEX: "Codex isn't installed on this PC. Install the Codex CLI (npm install -g @openai/codex), sign in from here with /codex login, then try again.",
    CLAUDE: "Claude Code control needs the Claude Agent SDK on this PC: pip install claude-agent-sdk, and sign in from here with /claudecode login. Or use /claudecode remote with Claude Code installed.",
    AGY: "The Antigravity CLI (agy) isn't installed on this PC. Install it from antigravity.google, sign in once with: agy, then try again.",
}


_APP_KEYS = {CODEX: "codex", CLAUDE: "claude", AGY: "antigravity"}


def _missing_message(key: str) -> str:
    """What to say when the command line route is missing, pointing to the app when it's there."""
    app_key = _APP_KEYS[key]
    if tools.desktop_apps().get(app_key):
        app = {"codex": "Codex", "claude": "Claude", "antigravity": "Antigravity"}[app_key]
        return (
            f"The {app} app is installed, so you can message it with /appsend {app_key} <message>; "
            f"its approval prompts come here as buttons. {_INSTALL[key]}"
        ).replace("isn't installed on this PC.", "command line isn't on this PC; with it, every approval would come here with its exact command.")
    return _INSTALL[key]


class LiveMessage:
    """One Telegram message that shows the reply as it streams in."""

    def __init__(self, bot, chat_id: int, title: str) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.title = title
        self.message_id: Optional[int] = None
        self._last_edit = 0.0
        self._latest = ""
        self._shown = ""
        self._done = False
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        message = await self.bot.send_message(chat_id=self.chat_id, text=f"⏳ {self.title} is working…")
        self.message_id = getattr(message, "message_id", None)

    async def update(self, text: str) -> None:
        self._latest = text
        if time.monotonic() - self._last_edit < _EDIT_EVERY_SECS:
            return
        await self._flush()

    async def _flush(self) -> None:
        async with self._lock:
            body = self._latest.strip()
            body = ("…" + body[-_LIVE_TAIL_CHARS:]) if len(body) > _LIVE_TAIL_CHARS else body
            text = f"⏳ {self.title} is working…\n\n{body}" if body else f"⏳ {self.title} is working…"
            if text == self._shown or self.message_id is None or self._done:
                return
            self._last_edit = time.monotonic()
            try:
                await self.bot.edit_message_text(chat_id=self.chat_id, message_id=self.message_id, text=text)
                self._shown = text
            except RetryAfter as exc:
                # Telegram asks for a pause; go on with the live text after it.
                self._last_edit = time.monotonic() + _pause_secs(exc)
            except Exception as exc:
                logger.debug("Live message edit skipped: %s", exc)

    async def finish(self, result: TurnResult) -> None:
        status_line = {
            "completed": f"✅ {self.title} finished.",
            "interrupted": f"⏹ {self.title} was stopped.",
            "failed": f"⚠️ {self.title} reported a problem.",
        }.get(result.status, f"{self.title}: {result.status}")
        body = (result.text or "").strip()
        notes = "\n".join(result.notes)
        if not body and not (notes and result.status == "failed"):
            body = "(no text reply)"
        full = "\n\n".join(part for part in (status_line, body, notes) if part)
        chunks = split_message(full)
        async with self._lock:
            self._done = True
            await self._deliver_first(chunks[0])
        for chunk in chunks[1:]:
            await _send_patiently(lambda text=chunk: self.bot.send_message(chat_id=self.chat_id, text=text))

    async def _deliver_first(self, text: str) -> None:
        """Put the result in the live message, or in a new one when that can't be edited."""
        if self.message_id is not None:
            try:
                await _send_patiently(
                    lambda: self.bot.edit_message_text(chat_id=self.chat_id, message_id=self.message_id, text=text)
                )
                return
            except Exception as exc:
                if "not modified" in str(exc).lower():
                    return
                logger.info("The live message couldn't be edited, so the reply goes in a new one: %s", exc)
        await _send_patiently(lambda: self.bot.send_message(chat_id=self.chat_id, text=text))


def _pause_secs(exc: RetryAfter) -> float:
    wait = exc.retry_after
    return float(wait.total_seconds() if hasattr(wait, "total_seconds") else wait)


async def _send_patiently(call) -> None:
    """Run one Telegram call; try again after a flood pause or a network error."""
    for attempt in range(3):
        try:
            await call()
            return
        except RetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(min(_pause_secs(exc) + 1, 120))
        except NetworkError as exc:
            # BadRequest is a NetworkError too, and trying that again is useless.
            if attempt == 2 or isinstance(exc, BadRequest):
                raise
            await asyncio.sleep(_RETRY_SECS)


def _make_approve(bot, user_id: int, chat_id: int, app: str, group: Optional[str] = None):
    async def approve(summary: str) -> bool:
        choice = await approvals.ask(bot, user_id=user_id, chat_id=chat_id, app=app, summary=summary, group=group)
        return choice == approvals.APPROVE

    return approve


def _make_choose(bot, user_id: int, chat_id: int, app: str, group: Optional[str] = None):
    async def choose(question: str, options: list[str]) -> Optional[str]:
        keyed = [(f"o{i}", label[:40]) for i, label in enumerate(options[:4])]
        choice = await approvals.ask(
            bot, user_id=user_id, chat_id=chat_id, app=app,
            summary=f"{app} asks: {question}", options=keyed, group=group,
        )
        if choice is None:
            return None
        return options[int(choice[1:])]

    return choose


async def _run_turn(bot, key: str, user_id: int, chat_id: int, prompt: str) -> None:
    state = _get(user_id, key)
    backend = _backend(key)
    name = NAMES[key]
    live = LiveMessage(bot, chat_id, name)
    # Approvals from this turn share a group, so any still open when the turn
    # ends (stopped, crashed, timed out) are withdrawn instead of left live.
    group = state.group = f"{key}:{user_id}:{secrets.token_hex(4)}"
    approve = _make_approve(bot, user_id, chat_id, name, group)
    version, asked_for = state.version, state.session_id
    cwd = _turn_cwd(user_id, state)
    try:
        try:
            await live.open()
        except Exception as exc:
            logger.warning("Couldn't show the live message; the reply comes when it's done: %s", exc)
        extra: dict[str, Any] = {}
        if key == CLAUDE:
            extra = {
                "continue_last": state.continue_last,
                "choose": _make_choose(bot, user_id, chat_id, name, group),
            }
        result = await backend.run(
            prompt, cwd=cwd, session_id=asked_for, on_text=live.update, approve=approve, user_id=user_id, **extra
        )
        if state.version == version:  # else the user picked another conversation meanwhile
            state.session_id = result.session_id or state.session_id
            state.continue_last = False
            if key != CODEX or not asked_for:
                state.cwd = cwd
            _remember(user_id, key, state.session_id, state.cwd)
        if asked_for and cwd != _cwd(user_id):
            result.notes.append(
                f"This conversation works in {cwd}. For {_cwd(user_id)}, send /{COMMANDS[key]} new first."
            )
    except (RpcError, OSError, tools.UnsafeArgument) as exc:
        result = TurnResult(session_id=asked_for, text=str(exc), status="failed")
    except Exception as exc:
        logger.exception("%s turn failed", name)
        result = TurnResult(session_id=asked_for, text=f"{type(exc).__name__}: {exc}", status="failed")
        if asked_for and "no conversation found" in str(exc).lower() and state.version == version:
            _set_session(user_id, key, None)
            result.notes.append("That conversation isn't there any more, so your next message starts a new one.")
    finally:
        state.task = None
        approvals.withdraw_group(group, bot, "The turn ended before an answer, so nothing was done.")
    await live.finish(result)


def _available(key: str) -> bool:
    return _backend(key).available()


async def _start_turn(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str, prompt: str) -> None:
    user_id = update.effective_user.id
    state = _get(user_id, key)
    if state.task is not None and not state.task.done():
        await update.message.reply_text(
            f"{NAMES[key]} is still working on your last message. Send /{COMMANDS[key]} stop to stop it."
        )
        return
    state.task = spawn_background_task(
        _run_turn(context.bot, key, user_id, update.effective_chat.id, prompt)
    )


async def _stop(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str) -> None:
    user_id = update.effective_user.id
    state = _get(user_id, key)
    backend = _backend(key)
    stopped = False
    if state.task is not None and not state.task.done():
        # A new conversation has no id until its first reply, so this goes by
        # user, not by conversation.
        stopped = await (backend.stop(user_id) if key == CLAUDE else backend.stop_running(user_id))
        if stopped:
            # An agent that waits for an answer stops only once it has one.
            approvals.withdraw_group(state.group, context.bot, "Stopped, so nothing was done.")
    await update.message.reply_text("Asked it to stop." if stopped else f"{NAMES[key]} isn't working on anything.")


def _session_markup(key: str, sessions: list[SessionInfo], list_id: str = "") -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(short(s.title, 50), callback_data=f"{AGENT_PREFIX}:{key}:t:{i}:{list_id}")]
        for i, s in enumerate(sessions[:8])
    ]
    rows.append([InlineKeyboardButton("➕ New", callback_data=f"{AGENT_PREFIX}:{key}:new")])
    return InlineKeyboardMarkup(rows)


async def _show_sessions(update: Update, key: str) -> None:
    user_id = update.effective_user.id
    state = _get(user_id, key)
    current = f"Current: {short(state.session_id or '', 20)}" if state.session_id else "No conversation picked yet; your next message starts a new one."
    if key == CODEX:
        try:
            sessions = await _backend(key).list_sessions()
        except (RpcError, OSError) as exc:
            await update.message.reply_text(f"Couldn't list Codex threads: {exc}")
            return
        state.listed, state.list_id = sessions, secrets.token_hex(3)
        await update.message.reply_text(
            f"Codex threads (folder for new ones: {_cwd(user_id)}).\n{current}\n\nPick one to continue, or send /codex <message>.",
            reply_markup=_session_markup(key, sessions, state.list_id),
        )
        return
    buttons = [[InlineKeyboardButton("➕ New", callback_data=f"{AGENT_PREFIX}:{key}:new")]]
    if key == CLAUDE:
        buttons.insert(0, [InlineKeyboardButton("↩️ Continue my latest session", callback_data=f"{AGENT_PREFIX}:{key}:last")])
        buttons.append([InlineKeyboardButton("📱 Remote Control link", callback_data=f"{AGENT_PREFIX}:{key}:remote")])
    await update.message.reply_text(
        f"{NAMES[key]} in {_cwd(user_id)}.\n{current}\n\nSend /{COMMANDS[key]} <message> to talk to it.",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def _agent_command(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str) -> None:
    if not update.message or not update.effective_user:
        return
    args = list(context.args or [])
    sub = args[0].lower() if args else ""
    if key == CLAUDE and sub == "remote":
        await _claude_remote(update, stop=len(args) > 1 and args[1].lower() == "stop")
        return
    if key in (CODEX, CLAUDE) and sub == "login" and len(args) == 1:
        from pocket_desk_agent.handlers import ai_models

        ai_models._bot_for_announce = context.bot
        ai_models.begin_subscription_signin(
            update.message, update.effective_user.id, "codex" if key == CODEX else "claude",
            chat_id=update.effective_chat.id,
        )
        return
    if not await asyncio.to_thread(_available, key):
        await update.message.reply_text(await asyncio.to_thread(_missing_message, key))
        return
    if not args:
        await _show_sessions(update, key)
    elif sub == "stop" and len(args) == 1:
        await _stop(update, context, key)
    elif sub == "new" and len(args) == 1:
        _set_session(update.effective_user.id, key, None)
        await update.message.reply_text(f"Your next /{COMMANDS[key]} message starts a new conversation in {_cwd(update.effective_user.id)}.")
    elif key == CLAUDE and sub == "continue" and len(args) == 1:
        _set_session(update.effective_user.id, key, None, continue_last=True)
        await update.message.reply_text("Your next /claudecode message continues your latest Claude Code session in this folder.")
    else:
        prompt = _raw_args(update, COMMANDS[key]) or " ".join(args)
        await _start_turn(update, context, key, prompt)


def _raw_args(update: Update, command: str) -> str:
    """The text after ``/command``, with its line breaks kept."""
    text = update.message.text or ""
    if not text.startswith("/"):
        return ""
    words = text.split(None, 1)  # the text may start on the next line
    return words[1].strip() if len(words) > 1 else ""


async def codex_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _agent_command(update, context, CODEX)


async def claudecode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _agent_command(update, context, CLAUDE)


async def agy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _agent_command(update, context, AGY)


async def _claude_remote(update: Update, stop: bool, message=None) -> None:
    from pocket_desk_agent.integrations import claude_remote

    target = message or update.message
    user_id = update.effective_user.id
    if stop:
        stopped = await claude_remote.stop(user_id)
        await target.reply_text("Remote Control stopped." if stopped else "Remote Control wasn't running.")
        return
    if not await asyncio.to_thread(claude_remote.available):
        await target.reply_text("Claude Code isn't installed on this PC, so Remote Control can't start.")
        return
    folder = _cwd(user_id)
    await target.reply_text(f"Starting Claude Code Remote Control in {folder}…")

    async def start() -> str:
        try:
            ok, detail = await claude_remote.start(user_id, folder, name=_remote_name(folder))
        except (OSError, tools.UnsafeArgument) as exc:
            return f"Remote Control didn't start: {exc}"
        if not ok:
            return detail
        return (
            f"Open this in the Claude app to continue there (approvals happen in the app):\n{detail}\n\n"
            "Send /claudecode remote stop to end it."
        )

    reply_later(target, start())


def _remote_name(folder: str) -> str:
    """A session name safe to pass to a .cmd launcher: letters, digits, - and _."""
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(folder).name or "home").strip("-") or "home"
    return f"pdagent-{base[:40]}"


def is_agent_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(AGENT_PREFIX + ":")


async def handle_agent_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_agent_callback(query.data):
        return False
    parts = query.data.split(":")
    if len(parts) < 3 or parts[1] not in NAMES:
        return True
    key, action = parts[1], parts[2]
    user_id = update.effective_user.id
    state = _get(user_id, key)
    if action == "new":
        _set_session(user_id, key, None)
        await query.edit_message_text(f"Your next /{COMMANDS[key]} message starts a new conversation in {_cwd(user_id)}.")
    elif action == "last" and key == CLAUDE:
        _set_session(user_id, key, None, continue_last=True)
        await query.edit_message_text("Your next /claudecode message continues your latest Claude Code session in this folder.")
    elif action == "remote" and key == CLAUDE:
        await _claude_remote(update, stop=False, message=query.message)
    elif action == "t" and len(parts) >= 4:
        try:
            if parts[4:] != [state.list_id]:
                raise ValueError("an older list")
            picked = state.listed[int(parts[3])]
        except (IndexError, ValueError):
            await query.edit_message_text("This list is out of date. Send /codex again.")
            return True
        _set_session(user_id, key, picked.id)
        await query.edit_message_text(f"Continuing: {picked.title}\n\nSend /{COMMANDS[key]} <message>.")
    return True


# ── DeskDive ───────────────────────────────────────────────────────────
async def deskdive_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from pocket_desk_agent.integrations import deskdive

    if not update.message or not update.effective_user:
        return
    if not deskdive.available():
        await update.message.reply_text(
            "DeskDive isn't installed. It's an optional, separate program (github.com/lymvista/DeskDive) that "
            "controls the screen from screenshots with your own model API key or a local model, tested mainly on Linux.\n\n"
            "To try it on Windows: download deskdive-x86_64-pc-windows-msvc.zip from its GitHub Releases, put "
            "deskdive.exe on PATH, run: deskdive doctor, then restart the bot.\n\n"
            "For most apps you don't need it: /appbuttons taps an app's buttons, /appread reads it, /appsend types "
            "into it, and /remote gives you the whole screen."
        )
        return
    args = list(context.args or [])
    sub = args[0].lower() if args else "status"
    if sub == "status" and len(args) <= 1:
        async def check() -> str:
            return "DeskDive check:\n\n" + await deskdive.doctor()

        reply_later(update.message, check())
        return
    if sub == "stop" and len(args) == 1:
        await update.message.reply_text(await deskdive.stop())
        return
    task = _raw_args(update, "deskdive") or " ".join(args)
    if deskdive.running():
        await update.message.reply_text("DeskDive is already doing a task. /deskdive stop ends it.")
        return
    user_id, chat_id, bot = update.effective_user.id, update.effective_chat.id, context.bot

    async def on_choice(choice: str) -> str:
        if choice != approvals.APPROVE:
            return "Nothing was done."
        if deskdive.running():
            return "DeskDive is already doing a task, so this one didn't start."

        async def run() -> None:
            try:
                result = await deskdive.run_task(task)
            except Exception as exc:  # launcher refused the text, program vanished…
                result = f"couldn't run: {exc}"
            for chunk in split_message(f"DeskDive: {result}"):
                await bot.send_message(chat_id=chat_id, text=chunk)

        spawn_background_task(run())
        return (
            "DeskDive is working. Steps it thinks are destructive wait for Confirm on its overlay on the PC "
            "(DeskDive lets only the PC answer those); /deskdive stop ends the task."
        )

    await approvals.offer(
        bot, user_id=user_id, chat_id=chat_id, app="DeskDive",
        summary=f"Control the screen to do this?\n\n{task}", on_choice=on_choice,
    )


# ── T3 Code ────────────────────────────────────────────────────────────
_T3_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")

async def t3_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from pocket_desk_agent.integrations import t3code

    if not update.message or not update.effective_user:
        return
    if not t3code.available():
        await update.message.reply_text(
            "T3 Code isn't installed. It's an optional, separate app (github.com/pingdotgg/t3code) that runs "
            "Claude Code, Codex and Antigravity; with its t3 command installed, /t3 can message its threads."
        )
        return
    user_id, chat_id, bot = update.effective_user.id, update.effective_chat.id, context.bot
    args = list(context.args or [])
    sub = args[0].lower() if args else "list"
    if sub == "list" and len(args) <= 1:
        async def threads() -> str:
            return "T3 Code threads:\n\n" + await t3code.list_threads()

        reply_later(update.message, threads())
        return
    if sub == "new" and len(args) == 1:
        _t3_threads.pop(user_id, None)
        await update.message.reply_text("Your next /t3 message starts a new T3 Code thread in this folder.")
        return
    if sub == "use" and len(args) == 2:
        if not _T3_ID_RE.fullmatch(args[1]):
            await update.message.reply_text("That doesn't look like a T3 Code thread id. Send /t3 list to see them.")
            return
        _t3_threads[user_id] = args[1]
        await update.message.reply_text(f"Your /t3 messages now go to thread {args[1]}.")
        return
    prompt = _raw_args(update, "t3") or " ".join(args)
    cwd = _cwd(user_id)

    async def run() -> None:
        try:
            thread = _t3_threads.get(user_id)
            if not thread:
                code, output = await t3code.start(cwd, prompt)
                thread = t3code.thread_id(output) if code == 0 else None
                if not thread:
                    await bot.send_message(chat_id=chat_id, text=f"T3 Code couldn't start a thread: {output[:800]}")
                    return
                _t3_threads[user_id] = thread
                code, output = 0, f"Started thread {thread}. T3 Code is working; send /t3 <message> to follow up."
            else:
                code, output = await t3code.send(thread, prompt)
            prefix = "T3 Code is waiting for your answer or approval in its app.\n\n" if code == t3code.EXIT_NEEDS_INPUT else ""
            for chunk in split_message(prefix + t3code.reply_text(output)):
                await bot.send_message(chat_id=chat_id, text=chunk)
        except tools.UnsafeArgument as exc:
            await bot.send_message(chat_id=chat_id, text=str(exc))
        except Exception as exc:
            logger.exception("T3 Code request failed")
            await bot.send_message(chat_id=chat_id, text=f"T3 Code request failed: {exc}")

    await update.message.reply_text("⏳ Sent to T3 Code…")
    spawn_background_task(run())


# ── The desktop apps themselves ────────────────────────────────────────
_app_runs: dict[int, tuple["asyncio.Task[Any]", asyncio.Event]] = {}

APPSEND_USAGE = (
    "Send a message to a desktop app and get its reply here:\n"
    "/appsend claude <message>\n/appsend codex <message>\n/appsend antigravity <message>\n"
    "/appsend <any app name> <text> types into that app's only text box\n\n"
    "Approval prompts Claude, Codex and Antigravity show meanwhile come here as buttons. "
    "/appsend stop stops waiting for the reply."
)


async def _app_turn(bot, spec, user_id: int, chat_id: int, text: str, stop: asyncio.Event) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.handlers import scheduling
    from pocket_desk_agent.integrations import app_chat

    live = LiveMessage(bot, chat_id, f"{spec.title} app")
    try:
        before = await asyncio.to_thread(agent_desktop.last_text, spec.app, max_chars=6000)
        ok, error = await asyncio.to_thread(app_chat.send, spec, text)
        if not ok:
            await bot.send_message(chat_id=chat_id, text=error)
            return
        await live.open()
        task = SimpleTask(id=f"appsend_{spec.key}_{user_id}", user_id=user_id)

        async def check_prompts() -> bool:
            if spec.key not in scheduling._AGENT_DESKTOP_APP_NAMES:
                return False  # other apps: no approval prompts to look for
            await scheduling._permission_ask_via_telegram(task, bot, spec.key, list(scheduling.DEFAULT_PERMISSION_LABELS))
            entry = scheduling._asked_permission_prompts.get(spec.key)
            return bool(entry) and entry[1] != scheduling._ANSWERED

        reply, status = await app_chat.follow_reply(spec, before, on_text=live.update, check_prompts=check_prompts, stop=stop)
        note = [] if reply else [f"I couldn't read a reply in the {spec.title} window. /appread {spec.app} shows what it shows now."]
        await live.finish(TurnResult(session_id=None, text=reply, status=status, notes=note))
    except Exception as exc:
        logger.exception("%s app turn failed", spec.title)
        await live.finish(TurnResult(session_id=None, text=f"{type(exc).__name__}: {exc}", status="failed"))
    finally:
        _app_runs.pop(user_id, None)


@dataclass
class SimpleTask:
    id: str
    user_id: int


async def appsend_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.integrations import app_chat

    if not update.message or not update.effective_user:
        return
    user_id = update.effective_user.id
    args = list(context.args or [])
    if args and args[0].lower() == "stop" and len(args) == 1:
        running = _app_runs.get(user_id)
        if running:
            running[1].set()
        await update.message.reply_text("Stopped waiting for the reply." if running else "Nothing is waiting for an app's reply.")
        return
    spec = (app_chat.resolve(args[0]) or app_chat.any_app(args[0])) if args else None
    if spec is None or len(args) < 2:
        await update.message.reply_text(APPSEND_USAGE)
        return
    if not await asyncio.to_thread(agent_desktop.is_available):
        await offer_agent_desktop(update.message)
        return
    if user_id in _app_runs:
        await update.message.reply_text("I'm still waiting for the last reply. Send /appsend stop to stop waiting.")
        return
    raw = _raw_args(update, "appsend")
    text = raw.split(None, 1)[1] if raw and len(raw.split(None, 1)) > 1 else " ".join(args[1:])
    stop = asyncio.Event()
    task = spawn_background_task(_app_turn(context.bot, spec, user_id, update.effective_chat.id, text, stop))
    _app_runs[user_id] = (task, stop)


# ── Status ─────────────────────────────────────────────────────────────
_APP_ROUTES = {
    "claude": ("Claude", "/appsend claude, /appread Claude, /watchperm claude"),
    "codex": ("Codex", "/appsend codex, /appread Codex, /watchperm codex"),
    "antigravity": ("Antigravity", "/appsend antigravity, /appread Antigravity, /watchperm antigravity"),
}


def agents_report(apps: dict[str, bool], infos: list, agent_desktop_found: bool) -> str:
    """What works on this PC, app by app, then the optional extras."""
    by_key = {info.key: info for info in infos}
    lines = ["What works on this PC:\n"]
    cli_adds = {
        "claude": [("claudecode", "/claudecode with approvals from the Agent SDK"), ("claude", "/claudecode remote for the Claude phone app")],
        "codex": [("codex", "/codex with each command and file change approved here")],
        "antigravity": [("agy", "/agy with approvals from agy acp")],
    }
    for key, (title, routes) in _APP_ROUTES.items():
        app = apps.get(key, False)
        clis = [(by_key[k], what) for k, what in cli_adds[key] if k in by_key]
        found_clis = [what for info, what in clis if info.found]
        if app and agent_desktop_found:
            lines.append(f"✅ {title} app: {routes}")
        elif app:
            lines.append(f"🟡 {title} app is installed; install agent-desktop to message it and get its prompts here")
        else:
            lines.append(f"➖ {title} app not found")
        if found_clis:
            lines.append("    Also: " + "; ".join(found_clis))
        elif not app:
            lines.append("    " + "; or ".join(f"{info.install_hint}" for info, _ in clis[:1]))
    lines.append("")
    ad = by_key.get("agentdesktop")
    if ad is not None:
        lines.append(("✅ " if ad.found else "➖ ") + ad.label + ("" if ad.found else f"\n    {ad.install_hint}"))
    for key in ("deskdive", "freefall", "localdive", "t3"):
        info = by_key.get(key)
        if info is not None:
            lines.append(("✅ " if info.found else "➖ ") + info.label + ("" if info.found else f"\n    {info.install_hint}"))
    lines.append(
        "\nEvery approval comes here as Approve / Decline buttons, whether it comes from an app window or a command line."
    )
    return "\n".join(lines)


async def agents_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    infos = await asyncio.to_thread(tools.status)
    apps = await asyncio.to_thread(tools.desktop_apps)
    ad = next((i.found for i in infos if i.key == "agentdesktop"), False)
    await update.message.reply_text(
        agents_report(apps, infos, ad),
        reply_markup=await asyncio.to_thread(agent_desktop_markup),
    )


# ── Shutdown ───────────────────────────────────────────────────────────
async def shutdown(bot) -> None:
    """On bot exit: mark open approvals, and stop the agent processes we started.

    Agents waiting on an approval get a decline. Conversations stay on disk
    (Codex threads, Claude Code sessions), and their ids are saved, so after a
    restart the next message continues them.
    """
    await approvals.close_all(bot)
    from pocket_desk_agent.integrations import claude_remote
    from pocket_desk_agent.integrations.antigravity_acp import backend as agy_backend
    from pocket_desk_agent.integrations.codex import backend as codex_backend

    from pocket_desk_agent.integrations import cli_login, deskdive, screen_agents

    async def step(close) -> None:
        try:
            await asyncio.wait_for(close(), 10)
        except Exception as exc:
            logger.debug("Agent shutdown step failed: %s", exc)

    # Side by side: a restart waits only a few seconds for all of them.
    await asyncio.gather(*(step(close) for close in (
        codex_backend.close, agy_backend.close, claude_remote.stop_all, screen_agents.stop, deskdive.stop,
        cli_login.cancel_all,
    )))
