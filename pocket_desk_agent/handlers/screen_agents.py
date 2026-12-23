"""/freefall and /localdive: optional screen agents, each task approved in Telegram.

``/freefall`` or ``/localdive`` alone shows what's set up, with buttons.
``/freefall <task>`` asks for Approve, then runs it for real.
``preview <task>`` runs it in the program's dry-run mode (plans, clicks nothing).
``stop`` ends the run, ``check`` runs the program's own doctor.
``/localdive`` also suggests the largest model profile this PC can run.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent.async_utils import reply_later, spawn_background_task, split_message
from pocket_desk_agent.integrations import approvals
from pocket_desk_agent.integrations import screen_agents as sa

logger = logging.getLogger(__name__)

SAG_PREFIX = "sag"


def _raw_task(update: Update, command: str, skip: int) -> str:
    """The text after ``/command`` (and ``skip`` words), keeping its spacing."""
    text = (update.message.text or "").strip()
    for _ in range(skip + text.startswith("/")):
        words = text.split(None, 1)  # the task may start on the next line
        text = words[1] if len(words) > 1 else ""
    return text.strip()


_QUESTION_GROUP = "screen-agent"


async def _stop(bot) -> str:
    text = await sa.stop()
    approvals.withdraw_group(_QUESTION_GROUP, bot, "Stopped before an answer, so nothing was done.")
    return text


async def status_text(agent: sa.Agent) -> str:
    exe = agent.executable()
    if not exe:
        return agent.install_hint
    lines = [f"{agent.label} is installed ({exe})."]
    if agent is sa.FREEFALL:
        provider, _env, note = sa.freefall_provider()
        lines.append(f"Model: {provider or 'none yet'}" + (f". {note}" if note else ""))
    else:
        gpu, ram = await asyncio.to_thread(sa.gpu_memory_gb), await asyncio.to_thread(sa.ram_gb)
        best = sa.recommended_profile(gpu, ram)
        lines.append(
            f"This PC: {ram:.0f} GB memory" + (f", {gpu:.0f} GB graphics card" if gpu else ", no NVIDIA graphics card found")
            + f". The largest profile it can run: {best}."
        )
        lines.append("Profiles: " + "; ".join(f"{name} ({about})" for name, about in sa.PROFILES))
    lines.append(
        "\nEach task waits for your Approve. Questions it asks while it works come here as buttons; "
        "no answer means no. Questions it shows only on the PC screen stay there."
    )
    return "\n".join(lines)


def status_markup(agent: sa.Agent, best_profile: Optional[str] = None) -> InlineKeyboardMarkup:
    key = agent.key
    rows = [
        [InlineKeyboardButton("▶️ Run a task", callback_data=f"{SAG_PREFIX}:{key}:run"),
         InlineKeyboardButton("👀 Preview a task", callback_data=f"{SAG_PREFIX}:{key}:preview")],
        [InlineKeyboardButton("⏹ Stop", callback_data=f"{SAG_PREFIX}:{key}:stop"),
         InlineKeyboardButton("🩺 Check", callback_data=f"{SAG_PREFIX}:{key}:check")],
    ]
    if agent is sa.LOCALDIVE and best_profile:
        rows.append([InlineKeyboardButton(f"🧠 Use the {best_profile} profile", callback_data=f"{SAG_PREFIX}:{key}:profile:{best_profile}")])
        rows.append([InlineKeyboardButton(f"⬇️ Download the {best_profile} models", callback_data=f"{SAG_PREFIX}:{key}:pull:{best_profile}")])
    return InlineKeyboardMarkup(rows)


async def _best_profile() -> str:
    gpu, ram = await asyncio.to_thread(sa.gpu_memory_gb), await asyncio.to_thread(sa.ram_gb)
    return sa.recommended_profile(gpu, ram)


async def offer_task(bot, user_id: int, chat_id: int, agent: sa.Agent, task: str, preview: bool) -> None:
    """Approve / Decline for this exact task, then run it in the background."""
    if sa.running():
        await bot.send_message(chat_id=chat_id, text=f"{sa.running().agent.label} is already doing a task. Stop it first.")
        return
    try:
        _argv, _env, note = sa.build_argv(agent, task, preview)
    except (FileNotFoundError, ValueError) as exc:
        await bot.send_message(chat_id=chat_id, text=str(exc))
        return
    except Exception as exc:  # e.g. a .cmd launcher refusing special characters
        await bot.send_message(chat_id=chat_id, text=f"{agent.label} can't take that task: {exc}")
        return

    async def ask(question: str) -> bool:
        choice = await approvals.ask(
            bot, user_id=user_id, chat_id=chat_id, app=agent.label, summary=f"{agent.label} asks:\n\n{question}",
            group=_QUESTION_GROUP,
        )
        return choice == approvals.APPROVE

    async def on_choice(choice: str) -> str:
        if choice != approvals.APPROVE:
            return "Nothing was done."
        if sa.running():
            return f"{sa.running().agent.label} is already doing a task, so this one didn't start."

        async def go() -> None:
            try:
                result = await sa.run(agent, task, preview, ask)
            except Exception as exc:
                result = f"couldn't run: {exc}"
            for chunk in split_message(f"{agent.label}{' preview' if preview else ''}: {result}"):
                await bot.send_message(chat_id=chat_id, text=chunk)

        spawn_background_task(go())
        return (
            f"{agent.label} is {'planning (nothing will be clicked)' if preview else 'working'}. "
            f"/{agent.key} stop ends it." + (f"\n{note}" if note else "")
        )

    mode = "Preview (plan only, click nothing)" if preview else "Control the screen to do this"
    await approvals.offer(
        bot, user_id=user_id, chat_id=chat_id, app=agent.label,
        summary=f"{mode}?\n\n{task}", on_choice=on_choice,
    )


async def _command(update: Update, context: ContextTypes.DEFAULT_TYPE, agent: sa.Agent) -> None:
    if not update.message or not update.effective_user:
        return
    args = list(context.args or [])
    sub = args[0].lower() if args else ""
    user_id, chat_id, bot = update.effective_user.id, update.effective_chat.id, context.bot
    if not sub or sub == "status":
        best = await _best_profile() if agent is sa.LOCALDIVE and agent.executable() else None
        markup = status_markup(agent, best) if agent.executable() else None
        await update.message.reply_text(await status_text(agent), reply_markup=markup)
    elif sub == "stop" and len(args) == 1:
        await update.message.reply_text(await _stop(bot))
    elif sub == "check" and len(args) == 1:
        reply_later(update.message, sa.check(agent))
    elif sub in ("preview", "run") and len(args) > 1:
        await offer_task(bot, user_id, chat_id, agent, _raw_task(update, agent.key, 1), preview=sub == "preview")
    else:
        await offer_task(bot, user_id, chat_id, agent, _raw_task(update, agent.key, 0), preview=False)


async def freefall_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _command(update, context, sa.FREEFALL)


async def localdive_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _command(update, context, sa.LOCALDIVE)


def is_sag_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(SAG_PREFIX + ":")


async def handle_sag_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_sag_callback(query.data):
        return False
    parts = query.data.split(":")
    agent = sa.AGENTS.get(parts[1]) if len(parts) > 2 else None
    if agent is None:
        return True
    action = parts[2]
    user_id, chat_id, bot = update.effective_user.id, query.message.chat_id, context.bot
    if action in ("run", "preview"):
        from pocket_desk_agent.handlers.menu import ask_for_input

        await ask_for_input(
            context, chat_id, user_id, agent.key,
            "Describe the task" + (" to preview" if action == "preview" else ""),
            prefix_args=(action,),
        )
    elif action == "stop":
        await query.message.reply_text(await _stop(bot))
    elif action == "check":
        reply_later(query.message, sa.check(agent))
    elif action == "profile" and len(parts) == 4 and agent is sa.LOCALDIVE:
        path = await sa.config_path()
        if not path:
            await query.message.reply_text("localdive didn't say where its settings file is. Run: localdive config path")
            return True
        try:
            await asyncio.to_thread(sa.set_profile_in, path, parts[3])
        except (OSError, ValueError) as exc:
            await query.message.reply_text(f"Couldn't change the profile: {exc}")
            return True
        await query.message.reply_text(
            f"✅ localdive will use the {parts[3]} profile (set in {path}). "
            "If its models aren't downloaded yet, tap Download."
        )
    elif action == "pull" and len(parts) == 4 and parts[3] in {p for p, _ in sa.PROFILES}:
        profile = parts[3]

        async def on_choice(choice: str) -> str:
            if choice != approvals.APPROVE:
                return "Nothing was downloaded."

            async def go() -> None:
                try:
                    result = await sa.pull_models(profile)
                except OSError as exc:
                    result = f"❌ The download couldn't start: {exc}"
                await bot.send_message(chat_id=chat_id, text=result)

            spawn_background_task(go())
            return "Downloading through Ollama. I'll say here when it's done."

        await approvals.offer(
            bot, user_id=user_id, chat_id=chat_id, app="localdive",
            summary=(
                f"Download the {profile} profile's models through Ollama? "
                + ("That is roughly 20 GB." if profile == "max" else "That is a few GB.")
            ),
            on_choice=on_choice,
        )
    return True
