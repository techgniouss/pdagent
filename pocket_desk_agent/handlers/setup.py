"""/setup: finish setting up this PC from Telegram, one step at a time.

``/setup`` lists the parts of the bot with what is ready and what is missing.
The first missing part is explained, and each has a button that does it or
opens where it's done. ``/setup agent-desktop`` installs agent-desktop right
away (``/setup agent-desktop remove`` takes the bot's own copy out again).

Installing agent-desktop needs nobody at the PC: one tap downloads, checks and
tries it, and the same message says how far it is. Nothing is installed before
that tap.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent import agent_desktop, agent_desktop_install
from pocket_desk_agent.async_utils import spawn_background_task
from pocket_desk_agent.config import Config

logger = logging.getLogger(__name__)

SETUP_PREFIX = "su"
INSTALL_CALLBACK = f"{SETUP_PREFIX}:ad"
INSTALL_LABEL = "⬇️ Install agent-desktop"
WHAT_IT_DOES = (
    "It lets me press buttons, read text and type in your apps (Claude, Codex, Antigravity and others) directly, "
    "without taking over your screen."
)
HOW_IT_INSTALLS = (
    f"One tap installs it by itself: a {agent_desktop_install.DOWNLOAD_MB} MB download, nothing to do at the PC."
)

_STEPS = {
    "downloading": "⬇️ Installing agent-desktop (1 of 3): downloading…",
    "checking": "🔍 Installing agent-desktop (2 of 3): checking the download…",
    "trying": "🧪 Installing agent-desktop (3 of 3): trying it out…",
}


@dataclass
class Part:
    """One thing /setup looks at."""

    name: str
    ready: bool
    now: str
    # What to do when it isn't ready, and the button that does it.
    advice: str = ""
    button: Optional[InlineKeyboardButton] = None


# ── agent-desktop ───────────────────────────────────────────────────────
def agent_desktop_markup() -> Optional[InlineKeyboardMarkup]:
    """The install button, when this PC could have agent-desktop and doesn't."""
    if not agent_desktop_install.is_offered():
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(INSTALL_LABEL, callback_data=INSTALL_CALLBACK)]])


async def offer_agent_desktop(message: Any) -> None:
    """Answer a command that can't work without agent-desktop."""
    if agent_desktop.is_turned_off():
        await message.reply_text("This needs agent-desktop, and it's turned off on this PC (AGENT_DESKTOP_ENABLED).")
        return
    markup = await asyncio.to_thread(agent_desktop_markup)
    if markup is None:
        await message.reply_text("This needs agent-desktop, which only works on 64-bit Windows.")
        return
    await message.reply_text(
        f"This needs agent-desktop, which isn't on this PC yet. {HOW_IT_INSTALLS}\n\n"
        "Until then, /smartclick and /findtext work by reading the screen.",
        reply_markup=markup,
    )


async def install_agent_desktop(message: Any) -> None:
    """Install it, with every step shown in one message."""
    loop = asyncio.get_running_loop()
    shown = await message.reply_text("⬇️ Installing agent-desktop…")
    steps: asyncio.Queue = asyncio.Queue()

    async def show(text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
        try:
            await shown.edit_text(text, reply_markup=markup)
        except Exception as exc:
            logger.info("Could not show an install step: %s", exc)

    async def follow() -> None:
        while True:
            await show(_STEPS[await steps.get()])

    follower = asyncio.create_task(follow())
    try:
        await asyncio.to_thread(
            agent_desktop_install.install, lambda step: loop.call_soon_threadsafe(steps.put_nowait, step))
        problem = ""
    except agent_desktop_install.InstallError as exc:
        problem = str(exc)
    except Exception as exc:
        logger.exception("agent-desktop install failed")
        problem = f"Something went wrong ({type(exc).__name__}). The details are in the bot log (/settings)."
    finally:
        follower.cancel()
        await asyncio.gather(follower, return_exceptions=True)
    if problem:
        text = (
            f"❌ agent-desktop isn't installed.\n\n{problem}\n\n"
            "Everything else keeps working; I read the screen instead."
        )
        markup = await asyncio.to_thread(agent_desktop_markup)
    else:
        text = (
            "✅ agent-desktop is ready, no restart needed.\n\n"
            "Try /appbuttons Claude to tap an app's buttons from here, or /appread Claude to read its last reply."
        )
        markup = None
    await show(text, markup)


# ── The checklist ───────────────────────────────────────────────────────
def _ai_part(user_id: int) -> Part:
    from pocket_desk_agent.ai_router import _PROVIDER_LABELS
    from pocket_desk_agent.handlers._shared import ai_router

    names = [_PROVIDER_LABELS.get(p, p) for p in ai_router.configured_providers(user_id)]
    return Part(
        "AI chat", bool(names), ", ".join(names) or "no AI is connected",
        "Connect an AI, so you can ask me things in your own words: sign in to Gemini with /login, "
        "or use another AI with the button.",
        InlineKeyboardButton("🧠 Connect an AI", callback_data="aim:all"),
    )


def _apps_part() -> Optional[Part]:
    if agent_desktop.is_available():
        return Part("Your apps", True, "agent-desktop is installed")
    if not agent_desktop_install.is_offered():
        return None  # not Windows, or turned off on purpose
    return Part(
        "Your apps", False, "agent-desktop isn't installed (recommended)",
        f"Add agent-desktop. {WHAT_IT_DOES} {HOW_IT_INSTALLS}",
        InlineKeyboardButton(INSTALL_LABEL, callback_data=INSTALL_CALLBACK),
    )


def _remote_part() -> Optional[Part]:
    from pocket_desk_agent.setup_check import Report, _check_remote

    if not Config.REMOTE_ENABLED:
        return None
    report = Report()
    _check_remote(report)
    problem = report.todo.get("remote") or report.todo.get("remote_settings")
    return Part(
        "Remote desktop", problem is None, "ready, open it with /remote" if problem is None else "needs one more thing",
        problem or "", InlineKeyboardButton("🖥️ Set up remote desktop", callback_data="rmt:start"),
    )


def _reading_part() -> Part:
    from pocket_desk_agent.cli import _tesseract_available

    ready = _tesseract_available()
    return Part(
        "Reading the screen", ready, "Tesseract is installed" if ready else "Tesseract isn't installed",
        "Tesseract finds text on the screen for /findtext, /smartclick and /watch. Its installer asks for permission "
        "on the PC, so this step is done there: run pdagent setup.",
    )


def _startup_part() -> Optional[Part]:
    from pocket_desk_agent.handlers.pc_tools import _startup_state

    on = _startup_state()
    if on is None:
        return None
    return Part(
        "Start with Windows", on, "on" if on else "off",
        "Turn on start with Windows, so I'm back by myself after the PC restarts.",
        InlineKeyboardButton("🪟 Start with Windows", callback_data="pc:set:startup:on"),
    )


def parts(user_id: int) -> list[Part]:
    """What is ready and what isn't, in the order to do it. Blocking."""
    found = []
    for look in (lambda: _ai_part(user_id), _apps_part, _remote_part, _reading_part, _startup_part):
        try:
            part = look()
        except Exception:
            logger.exception("[setup] one part couldn't be checked")
            continue
        if part is not None:
            found.append(part)
    return found


def checklist(found: list[Part]) -> tuple[str, InlineKeyboardMarkup]:
    missing = [part for part in found if not part.ready]
    lines = [f"{'✅' if part.ready else '⬜'} {part.name}: {part.now}" for part in found]
    if missing:
        count = "1 step is left" if len(missing) == 1 else f"{len(missing)} steps are left"
        text = f"🔧 Setting up this PC: {count}\n\n" + "\n".join(lines) + f"\n\nNext: {missing[0].advice}"
        if len(missing) > 1:
            text += "\n\nYou can do these in any order, or leave out what you don't need."
    else:
        text = "🔧 This PC is all set up\n\n" + "\n".join(lines) + "\n\nOpen /menu to use it, or /agents for your coding agents."
    rows = [[part.button] for part in missing if part.button is not None]
    rows.append([InlineKeyboardButton("🔄 Check again", callback_data=f"{SETUP_PREFIX}:list")])
    return text, InlineKeyboardMarkup(rows)


# ── Telegram ────────────────────────────────────────────────────────────
async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    words = [word.lower() for word in (context.args or [])]
    if words[:1] in (["agent-desktop"], ["agentdesktop"]) or words[:2] == ["agent", "desktop"]:
        if words[-1] == "remove":
            removed = await asyncio.to_thread(agent_desktop_install.remove)
            await update.message.reply_text(
                "✅ Removed my copy of agent-desktop. I read the screen instead." if removed else
                "I haven't installed agent-desktop here. A copy you installed with npm is yours to remove: "
                "npm uninstall -g agent-desktop"
            )
            return
        await _install_or_say(update.message)
        return
    text, markup = checklist(await asyncio.to_thread(parts, update.effective_user.id))
    await update.message.reply_text(text, reply_markup=markup)


async def _install_or_say(message: Any) -> None:
    if await asyncio.to_thread(agent_desktop.is_available):
        await message.reply_text("✅ agent-desktop is already installed. Try /appbuttons Claude.")
        return
    # The download takes a while, and the bot must go on answering meanwhile.
    spawn_background_task(install_agent_desktop(message))


def is_setup_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(SETUP_PREFIX + ":")


async def handle_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_setup_callback(query.data) or not update.effective_user:
        return False
    if query.data == INSTALL_CALLBACK:
        await _install_or_say(query.message)
    elif query.data == f"{SETUP_PREFIX}:list":
        text, markup = checklist(await asyncio.to_thread(parts, update.effective_user.id))
        await query.edit_message_text(text, reply_markup=markup)
    return True
