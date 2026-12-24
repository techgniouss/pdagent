"""Guide: a short how-to for each menu area, and a quick first-run tour.

The main menu has a 📖 Guide button. The tour is a few messages edited in
place (Next / Skip), shown once to each allowed user, at /start or when the
bot first starts after an update that added it, and it can be opened again
from the Guide. Only inline buttons and message edits are used, so nothing
needs Telegram Premium.
"""

from __future__ import annotations

import json
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

GUIDE_PREFIX = "gd"
_SEEN_FILE = "guide_seen.json"

# One short how-to per menu area (keys match handlers.menu.AREAS).
AREA_GUIDES: dict[str, str] = {
    "screen": (
        "🖥️ Screen\n\n"
        "• Screenshot shows the PC screen now.\n"
        "• Remote desktop gives a link to see and control the PC from your phone: tap to click, "
        "long-press to right-click, two fingers to scroll. Apps, Files, Sound and Keys are in its bottom bar.\n"
        "• Hotkey, Type + Enter and the clipboard buttons work without opening the remote view.\n"
        "• Media and lock has volume, play/pause and Lock the PC."
    ),
    "apps": (
        "🧩 Apps\n\n"
        "• Open app and Close app start or close a program by name.\n"
        "• App buttons and Read an app let you press an app's buttons or read its text from here.\n"
        "• Type into an app sends text to any app's message box."
    ),
    "agents": (
        "🤖 Coding agents\n\n"
        "• Ask Claude Code, Ask Codex or Ask Antigravity gives a task to that agent on the PC.\n"
        "• Everything an agent wants to run or change comes to you as Approve / Decline buttons.\n"
        "• Sign in with your Claude or ChatGPT plan from the Sign in buttons; no API key needed.\n"
        "• What works here shows which agents this PC has."
    ),
    "files": (
        "📁 Files\n\n"
        "• List files, Change folder and Show file move around your approved folders.\n"
        "• Send any file to this chat to save it on the PC; Download file sends one to you.\n"
        "• New folder, Rename, Move and Delete are under /file (delete asks first)."
    ),
    "schedules": (
        "⏰ Schedules\n\n"
        "• Schedule actions or Shutdown later runs something at a time you pick.\n"
        "• Watch screen and Notify on text tell you when something appears.\n"
        "• Record command saves a series of steps to run again with one tap."
    ),
    "system": (
        "⚙️ System\n\n"
        "• Finish setup shows what is ready on this PC and helps with the rest.\n"
        "• Status and PC health show what the PC is doing, with Close buttons for busy programs.\n"
        "• Settings and log: start with Windows, update notices and how long approvals wait.\n"
        "• Update installs a new version and tells you what changed."
    ),
    "account": (
        "🔐 AI & account\n\n"
        "• Just type a message to talk to the AI; it can also see pictures you send.\n"
        "• /aimodel sets up Gemini, OpenAI, Claude, OpenRouter, NVIDIA or your own model, "
        "and picks which one answers first.\n"
        "• Keys you paste are saved on the PC and your message is deleted."
    ),
}

TOUR_STEPS: tuple[str, ...] = (
    "👋 Quick tour (1/4)\n\n"
    "Everything this bot does is in /menu as buttons, grouped by area. "
    "You rarely need to type a command.",
    "🖥️ Quick tour (2/4)\n\n"
    "Screen → Remote desktop opens your PC on the phone. While it runs, a Remote button "
    "sits next to the message box.",
    "🤖 Quick tour (3/4)\n\n"
    "Type any message to talk to the AI. Coding agents (Claude Code, Codex, Antigravity) "
    "ask before they act, with Approve / Decline buttons.",
    "📁 Quick tour (4/4)\n\n"
    "Send a file here to save it on the PC. System → Settings has start with Windows and "
    "update notices.\n\nStill something to set up? /setup shows what is left, step by step.\n\nOpen this tour again any time: /menu → 📖 Guide.",
)


def guide_markup() -> InlineKeyboardMarkup:
    from pocket_desk_agent.handlers.menu import AREAS, MENU_PREFIX

    rows, row = [], []
    for area in AREAS:
        if area.key not in AREA_GUIDES:
            continue
        row.append(InlineKeyboardButton(area.label, callback_data=f"{GUIDE_PREFIX}:a:{area.key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("▶️ Quick tour", callback_data=f"{GUIDE_PREFIX}:t:0")])
    rows.append([InlineKeyboardButton("⬅️ Menu", callback_data=f"{MENU_PREFIX}:m")])
    return InlineKeyboardMarkup(rows)


GUIDE_TEXT = "📖 Guide\n\nPick an area for a short how-to, or take the quick tour."


def tour_markup(step: int) -> InlineKeyboardMarkup:
    last = step >= len(TOUR_STEPS) - 1
    buttons = []
    if last:
        buttons.append(InlineKeyboardButton("✅ Done", callback_data=f"{GUIDE_PREFIX}:x"))
    else:
        buttons.append(InlineKeyboardButton("Next ▶️", callback_data=f"{GUIDE_PREFIX}:t:{step + 1}"))
        buttons.append(InlineKeyboardButton("Skip", callback_data=f"{GUIDE_PREFIX}:x"))
    return InlineKeyboardMarkup([buttons])


# ── Shown once ──────────────────────────────────────────────────────────
def _seen_path():
    from pocket_desk_agent.app_paths import app_path

    return app_path(_SEEN_FILE)


def _seen() -> set[int]:
    try:
        data = json.loads(_seen_path().read_text(encoding="utf-8"))
        return {int(x) for x in data}
    except Exception:
        return set()


def has_seen_tour(user_id: int) -> bool:
    return int(user_id) in _seen()


def mark_tour_seen(user_id: int) -> None:
    seen = _seen()
    if int(user_id) in seen:
        return
    seen.add(int(user_id))
    try:
        from pocket_desk_agent.json_store import atomic_write_json

        path = _seen_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, sorted(seen))
    except Exception as exc:
        logger.debug("[guide] could not save that the tour was shown: %s", exc)


async def offer_tour(bot, chat_id: int, user_id: int) -> bool:
    """Send the tour's first step once per user. True when it was sent now."""
    if has_seen_tour(user_id):
        return False
    try:
        await bot.send_message(chat_id=chat_id, text=TOUR_STEPS[0], reply_markup=tour_markup(0))
    except Exception as exc:
        logger.debug("[guide] tour not sent to %s: %s", user_id, exc)
        return False
    mark_tour_seen(user_id)
    return True


# ── Buttons ─────────────────────────────────────────────────────────────
def is_guide_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(GUIDE_PREFIX + ":")


async def handle_guide_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_guide_callback(query.data):
        return False
    parts = query.data.split(":")
    kind = parts[1] if len(parts) > 1 else ""
    back = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Guide", callback_data=f"{GUIDE_PREFIX}:g")]])
    if kind == "a" and len(parts) == 3 and parts[2] in AREA_GUIDES:
        await query.edit_message_text(AREA_GUIDES[parts[2]], reply_markup=back)
    elif kind == "t" and len(parts) == 3 and parts[2].isdigit() and int(parts[2]) < len(TOUR_STEPS):
        step = int(parts[2])
        await query.edit_message_text(TOUR_STEPS[step], reply_markup=tour_markup(step))
    elif kind == "x":
        if update.effective_user:
            mark_tour_seen(update.effective_user.id)
        await query.edit_message_text(
            "👍 You're set. Open the tour again any time from /menu → 📖 Guide.", reply_markup=None
        )
    else:
        await query.edit_message_text(GUIDE_TEXT, reply_markup=guide_markup())
    return True
