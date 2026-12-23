"""Core bot command and message handlers."""

import asyncio
import logging
import platform
from typing import Any
from telegram import Update, BotCommand
from telegram.ext import ContextTypes

from pocket_desk_agent.handlers._shared import (
    auth_client,
    ai_router,
    file_manager,
    record_action_if_active,
    register_media_group_item,
    run_beside,
)
from pocket_desk_agent.updater import (
    get_version_string,
    apply_update,
    restart_bot_after_delay,
)
from pocket_desk_agent.async_utils import reply_long_text, spawn_background_task
from pocket_desk_agent.config import Config
from pocket_desk_agent.constants import AUTH_MODE_APIKEY
from pocket_desk_agent.telegram_commands import (
    TELEGRAM_MAX_BOT_COMMANDS,
    trim_registry_for_telegram,
)

logger = logging.getLogger(__name__)


def _get_gemini_auth_context(user_id: int) -> tuple[str, Any | None]:
    """Resolve the active auth mode and OAuth instance for the current user."""
    auth_mode = auth_client.get_auth_mode(user_id, fallback=Config.GEMINI_AUTH_MODE)
    if auth_mode == AUTH_MODE_APIKEY:
        return auth_mode, None
    return auth_mode, auth_client._get_oauth_instance(user_id, auth_mode=auth_mode)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command: greeting plus the button menu.

    ``/start menu_<area>`` (from a ``t.me/<bot>?start=menu_<area>`` deep link)
    opens that menu area directly.
    """
    from pocket_desk_agent.handlers.menu import area_for_payload, area_markup, main_menu_markup

    if update.message and context.args:
        area = area_for_payload(context.args[0])
        if area is not None:
            await update.message.reply_text(area.label, reply_markup=area_markup(area))
            return

    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    # Both calls may refresh an expired token over the network — keep that
    # blocking work off the event loop.
    authenticated = await asyncio.to_thread(auth_client.is_authenticated, user_id)

    if authenticated:
        user_info = await asyncio.to_thread(auth_client.get_user_info, user_id) or {}
        await update.message.reply_text(
            f"Welcome! I'm your personal automation assistant.\n\n"
            f"✅ Gemini AI: Authenticated as {user_info.get('email', 'Unknown')}\n\n"
            f"You have access to:\n"
            f"• 🤖 AI chat, text & image analysis (Gemini, or the other models you set up with /aimodel)\n"
            f"• 🖥️ System control (screenshot, privacy mode, battery, sleep, etc.)\n"
            f"• 📁 File system access\n"
            f"• ⌨️ Automation (hotkeys, clipboard, OCR, etc.)\n"
            f"• 🎯 Custom command sequences\n"
            f"• 💻 Claude desktop control\n"
            f"• 🔨 Build & APK management\n\n"
            f"Tap a button below, or use /help for all commands.",
            reply_markup=main_menu_markup(),
        )
    else:
        await update.message.reply_text(
            f"Welcome! I'm your personal automation assistant.\n\n"
            f"⚠️ Gemini AI: Not authenticated\n\n"
            f"You can use:\n"
            f"• 🖥️ System control (screenshot, privacy mode, battery, sleep, etc.)\n"
            f"• 📁 File system access\n"
            f"• ⌨️ Automation (hotkeys, clipboard, OCR, etc.)\n"
            f"• 🎯 Custom command sequences\n"
            f"• 💻 Claude desktop control\n"
            f"• 🔨 Build & APK management\n\n"
            f"To enable AI chat:\n"
            f"Use /login to authenticate with Gemini, or /aimodel for another AI model\n\n"
            f"Tap a button below, or use /help for all commands.",
            reply_markup=main_menu_markup(),
        )

    from pocket_desk_agent.handlers.guide import offer_tour

    chat_id = update.effective_chat.id if update.effective_chat else user_id
    await offer_tour(context.bot, chat_id, user_id)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /help command."""
    if not update.message:
        return
    if not update.effective_user:
        return

    user_id = update.effective_user.id
    is_authenticated = await asyncio.to_thread(auth_client.is_authenticated, user_id)

    auth_note = (
        ""
        if is_authenticated
        else "\n\n⚠️ AI chat needs /login (Gemini) or a model set up with /aimodel."
    )

    # Split into multiple messages to stay under Telegram's 4096-char limit.
    part1 = (
        "Available commands (1/3):\n\n"
        "🔘 Easiest: /menu shows everything as buttons.\n"
        "Shortcuts: /restart, /scroll up|down, /watch, /schedules, /appbuttons <app>\n\n"
        "🤖 AI Chat (Gemini, or any model from /aimodel):\n"
        "• Chat naturally with text or images\n"
        "/new - Start a new conversation\n"
        "/enhance <text> - Enhance your text prompt\n\n"
        "🔐 Authentication:\n"
        "/start - Initialize the bot\n"
        "/login - Get authentication link\n"
        "/authcode <code> - Submit authorization code\n"
        "/checkauth - Verify authentication status\n"
        "/logout - Sign out and clear tokens\n"
        "/setnvidiakey <key> - Set NVIDIA NIM API key (AI fallback)\n"
        "/aiprovider [order] - View or set AI provider fallback order\n"
        "/status - Check your session status\n\n"
        "🧪 Diagnostics:\n"
        "/selftest - Run non-GUI functional self-checks\n\n"
        "📁 File System Commands:\n"
        "/pwd - Show current directory\n"
        "/cd <path> - Change directory\n"
        "/ls [path] - List directory contents\n"
        "/cat <file> - Read file contents\n"
        "/getfile [path] - Download a file or browse interactively\n"
        "/find <pattern> - Search for files\n"
        "/info <path> - Get file/directory info\n\n"
        "🔌 System Commands:\n"
        "/stopbot - Stop the bot process\n"
        "/shutdown - Shutdown the laptop\n"
        "/sleep - Put PC to sleep (bot stays awake)\n"
        "/privacy <on|off|status> - Blank or wake display without locking\n"
        "/wakeup - Wake the display (a sleeping PC needs Wake-on-LAN)\n"
        "/battery - Check battery status\n"
        "/screenshot - Capture current screen\n"
        "/hotkey <keys> [text] - Execute shortcuts & type text\n"
        "/clipboard <text> - Set PC clipboard content\n"
        "/pasteimage - Paste a replied picture, or its whole album, into the focused app\n"
        "/viewclipboard - View current PC clipboard"
        f"{auth_note}"
    )

    part2 = (
        "Available commands (2/3):\n\n"
        "🖱️ UI Automation:\n"
        "/findtext <text> - Find text on screen and show coordinates\n"
        "/clicktext <x> <y> - Click at screen coordinates\n"
        "/smartclick <text> - Find and click text via OCR\n"
        "/pasteenter - Paste clipboard and press Enter\n"
        "/typeenter <text> - Type text and press Enter\n"
        "/scroll up|down [amount] - Scroll the window under the mouse\n\n"
        "🖥️ Remote Desktop:\n"
        "/remote - Start live browser-based remote control (HTTPS URL + QR)\n"
        "/remote status - Show active remote session details\n"
        "/remote stop - Stop the active remote desktop session\n\n"
        "🎯 Custom Commands:\n"
        "/savecommand <name> - Start recording command sequence\n"
        "/done - Finish recording and save\n"
        "/cancelrecord - Cancel current recording\n"
        "/listcommands - Show all saved commands\n"
        "/deletecommand <name> - Delete a saved command\n"
        "/<custom_name> - Execute a saved custom command\n\n"
        "🧩 Workflow Recipes:\n"
        "/recipe create <name> - Create a workflow recipe\n"
        "/recipe add command <name> <cmd> - Add recorded command step\n"
        "/recipe add claude <name> <prompt> - Add Claude prompt step\n"
        "/recipe add wait <name> <duration> - Add fixed wait step\n"
        "/recipe add waittext <name> <text> - Add OCR wait step\n"
        "/recipe add notify <name> <msg> - Add Telegram notification step\n"
        "/recipe list - List recipes\n"
        "/recipe show <name> - Show recipe steps\n"
        "/recipe run <name> [key=value ...] - Run recipe\n"
        "/recipe delete <name> - Delete recipe"
    )

    part3 = (
        "Available commands (3/3):\n\n"
        "🤖 Claude / Antigravity:\n"
        "/openclaude - Open Claude desktop app\n"
        "/claudescreen - Screenshot of Claude desktop\n"
        "/openantigravity - Open or focus Antigravity\n"
        "/openclaudeinvscode - Run Claude Code in VS Code\n"
        "/claudecli [folder] - Open Claude CLI in a folder\n"
        "/claudeclisend <prompt> - Send prompt to active Claude CLI\n"
        "/antigravityopenfolder [folder] - Open folder in Antigravity\n"
        "/openbrowser <name> - Open Edge/Chrome/Firefox/Brave\n\n"
        "🔨 Build Workflow:\n"
        "/build - Start React Native build workflow\n"
        "/getapk - Retrieve built APK/AAB file\n"
        "/stopbuildscreenshot - Stop build screenshot monitoring\n\n"
        "🕒 Task Scheduling:\n"
        "/schedule <time> - Record automation to run at a time\n"
        "/scheduleshutdown <time> - Schedule a one-shot shutdown\n"
        "/repeatschedule every <interval> for <duration> - Repeat automation\n"
        "/watchperm <target> every <interval> for <dur> - Auto-click approval prompts\n"
        "/watch screen <text> every <interval> press <key> - Watch screen for text\n"
        "/watch notify <text> every <interval> - Watch and notify only\n"
        "/watch - Show active watchers\n"
        "/watch stop [task_id|all] - Stop screen watchers\n"
        "/claudeschedule <time> <msg> - Schedule a Claude prompt\n"
        "/schedules - View all pending scheduled tasks\n"
        "/cancelschedule <id> - Cancel a pending task\n\n"
        "💬 AI Chat:\n"
        "Just send a message or image to chat — Gemini by default, falling back to the other models you set up (see /aimodel and /aiprovider)."
    )

    # Any registered command the hand-written sections above don't mention is
    # listed here from its registry description, so /help can never drift out
    # of sync with the command menu again.
    from pocket_desk_agent.command_map import COMMAND_REGISTRY

    described = part1 + part2 + part3
    extras = [
        f"/{name} - {description}"
        for name, _, description in COMMAND_REGISTRY
        if f"/{name}" not in described
    ]
    if extras:
        part3 += "\n\n🧰 More commands:\n" + "\n".join(extras)

    await update.message.reply_text(part1)
    await update.message.reply_text(part2)
    await update.message.reply_text(part3)


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /new command - start a new conversation."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    ai_router.clear_session(user_id)

    await update.message.reply_text(
        "Started a new conversation. Previous chat history has been cleared."
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /status command."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    is_auth = await asyncio.to_thread(auth_client.is_authenticated, user_id)
    has_session = user_id in ai_router.sessions

    user_info = await asyncio.to_thread(auth_client.get_user_info, user_id)

    status_text = f"📊 *Bot Status*\n\n"
    status_text += f"📦 Version: `{get_version_string()}`\n\n"
    status_text += f"• Authenticated: {'✅' if is_auth else '❌'}\n"

    if user_info:
        status_text += f"• Email: {user_info.get('email', 'Unknown')}\n"
        status_text += f"• Project ID: {user_info.get('project_id', 'Unknown')}\n"

    status_text += f"• Active chat session: {'✅' if has_session else '❌'}\n"
    status_text += f"• User ID: `{user_id}`"

    try:
        await update.message.reply_text(status_text, parse_mode="Markdown")
    except Exception:
        # Fallback to plain text if Markdown fails
        await update.message.reply_text(status_text.replace("*", "").replace("`", ""))


_VALID_AI_PROVIDER_TOKENS = ("gemini", "nvidia", "local", "openrouter", "openai", "anthropic")


async def aiprovider_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /aiprovider — view or set the AI fallback provider order."""
    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    if not context.args:
        order = Config.AI_PROVIDER_ORDER
        usable = ai_router.configured_providers(user_id)
        lines = [
            f"{i}. {p}{' ✅' if p in usable else ' ❌ not configured'}"
            for i, p in enumerate(order, start=1)
        ]
        await update.message.reply_text(
            "🤖 *Current AI provider order:*\n\n"
            + "\n".join(lines)
            + "\n\nTo change it: `/aiprovider local,gemini`\n"
            "Set up providers with /aimodel (OpenAI, Claude, OpenRouter, NVIDIA, your own model).",
            parse_mode="Markdown",
        )
        return

    from pocket_desk_agent.ai_providers import resolve

    raw_tokens = [
        resolve(t) or t.strip().lower()  # also takes names like claude, ollama, lmstudio, chatgpt
        for chunk in context.args for t in chunk.split(",") if t.strip()
    ]
    invalid = [t for t in raw_tokens if t not in _VALID_AI_PROVIDER_TOKENS]
    if invalid or not raw_tokens:
        await update.message.reply_text(
            f"❌ Invalid provider(s): {', '.join(invalid) or '(none given)'}.\n\n"
            f"Valid providers: {', '.join(_VALID_AI_PROVIDER_TOKENS)}.\n"
            "Example: `/aiprovider local,gemini`",
            parse_mode="Markdown",
        )
        return

    new_order = list(dict.fromkeys(raw_tokens))  # de-dupe, keep order

    import configparser
    from pocket_desk_agent import configure as configure_module

    configure_module.ensure_app_dir()
    cfg_parser = configparser.ConfigParser(interpolation=None)
    cfg_path = configure_module.config_path()
    if cfg_path.exists():
        cfg_parser.read(cfg_path, encoding="utf-8-sig")
    if not cfg_parser.has_section("bot"):
        cfg_parser["bot"] = {}
    cfg_parser["bot"]["ai_provider_order"] = ",".join(new_order)

    configure_module.write_config_file(cfg_path, cfg_parser)

    import os
    os.environ["AI_PROVIDER_ORDER"] = ",".join(new_order)
    Config.load()

    await update.message.reply_text(f"✅ AI provider order updated — now: {', '.join(new_order)}")


async def enhance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /enhance command - enhance text prompts using Gemini."""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    # Check that at least one AI provider is usable
    if not ai_router.configured_providers(user_id):
        await update.message.reply_text(
            "No AI provider is configured. Use /login to sign in to Gemini, "
            "or /aimodel to set up another AI model."
        )
        return

    # Get text to enhance
    if not context.args:
        await update.message.reply_text(
            "Usage: /enhance <text>\n\n"
            "Enhance and improve your text prompt using AI.\n\n"
            "Examples:\n"
            "/enhance write a function to sort numbers\n"
            "/enhance explain quantum computing\n"
            "/enhance create a todo app\n\n"
            "The AI will make your prompt more detailed, clear, and effective."
        )
        return

    original_text = " ".join(context.args)

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action="typing"
    )

    # Create enhancement prompt
    enhancement_prompt = f"""You are a prompt enhancement expert. Your task is to take the user's brief prompt and enhance it to be more detailed, clear, and effective.

Original prompt: "{original_text}"

Please enhance this prompt by:
1. Making it more specific and detailed
2. Adding relevant context and requirements
3. Clarifying the expected output or goal
4. Maintaining the original intent

Provide ONLY the enhanced prompt, without any explanations or meta-commentary."""

    async def enhance() -> None:
        auth_mode, oauth = await asyncio.to_thread(_get_gemini_auth_context, user_id)
        note, result = await ai_router.ask(
            user_id,
            enhancement_prompt,
            file_manager,
            auth_mode=auth_mode,
            oauth=oauth,
        )
        if result.is_retryable_error:
            # Only a real answer may replace what's on the PC's clipboard.
            await reply_long_text(update.message, result.text)
            return
        response = result.text
        if note:
            await update.message.reply_text(note.strip())

        # Send enhanced prompt
        await reply_long_text(
            update.message,
            f"✨ Enhanced Prompt:\n\n{response}\n\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"Original: {original_text}",
        )

        # Copy to PC clipboard if on Windows
        if platform.system() == "Windows":
            try:
                import pyperclip

                pyperclip.copy(response)
                await update.message.reply_text(
                    "📋 Copied enhanced prompt to PC clipboard."
                )

                # Also record for custom command if active
                record_action_if_active(user_id, "clipboard", [response])

            except ImportError:
                logger.warning(
                    "pyperclip not installed. Cannot copy enhanced prompt to clipboard."
                )
            except Exception as e:
                logger.error(f"Failed to copy to clipboard: {e}")

        logger.info(f"Enhanced prompt for user {user_id}")

    return run_beside(update, context, "enhance", "ai", enhance)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle regular text messages."""
    if not update.effective_user or not update.message or not update.message.text:
        return

    user_id = update.effective_user.id

    # A menu button asked for input (e.g. the keys for Hotkey): run it now.
    from pocket_desk_agent.handlers.menu import consume_menu_input

    if await consume_menu_input(update, context):
        return

    # Deferred imports to avoid circular dependencies between handler modules.
    from pocket_desk_agent.handlers.build import (
        check_build_selection,
        check_apk_retrieval_selection,
    )
    from pocket_desk_agent.handlers.filesystem import check_getfile_selection
    from pocket_desk_agent.handlers.custom_commands import execute_custom_command

    # Answers to an open /build, /getapk or /getfile list. A saved command
    # (typed with a slash) is never such an answer.
    if not update.message.text.startswith("/"):
        for check in (check_build_selection, check_apk_retrieval_selection, check_getfile_selection):
            if await check(update, context):
                return

    # A key pasted after its prompt ran out would otherwise go to the AI chat.
    from pocket_desk_agent.handlers.ai_models import looks_like_secret

    if looks_like_secret(update.message.text):
        try:
            await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=update.message.message_id)
        except Exception as exc:
            logger.info("Could not delete a message that looked like a key (non-fatal): %s", exc)
        await update.message.reply_text(
            "That looks like an API key or sign-in code, so I didn't send it to the AI and deleted it. "
            "To save a key, open /aimodel and tap Paste API key."
        )
        return

    # Check if this is a custom command (starts with /)
    user_message = update.message.text
    if user_message.startswith("/") and user_message[1:].strip():
        # Remove /, strip optional @botname suffix, take first word
        command_name = user_message[1:].split()[0].split("@")[0]

        # Check if it's a saved custom command
        from pocket_desk_agent.command_registry import get_registry

        registry = get_registry()

        if registry.command_exists(command_name):
            await execute_custom_command(update, context, command_name)
            return

        # Unknown slash command — suggest the closest match instead of
        # silently forwarding it to Gemini as chat text.
        import difflib

        from pocket_desk_agent.command_map import COMMAND_REGISTRY

        known_commands = [cmd for cmd, _, _ in COMMAND_REGISTRY]
        known_commands.extend(registry.list_commands().keys())
        typo = command_name.lower()
        # Match case-insensitively (custom commands may contain uppercase
        # letters) while still displaying suggestions in their saved case.
        lower_to_original: dict = {}
        for cmd in known_commands:
            lower_to_original.setdefault(cmd.lower(), cmd)
        # Anagram pass catches swapped compound words that difflib misses,
        # e.g. /scheduleclaude -> /claudeschedule.
        suggestions = [
            lower_to_original[lc]
            for lc in lower_to_original
            if sorted(lc) == sorted(typo)
        ]
        for match in difflib.get_close_matches(
            typo, list(lower_to_original.keys()), n=3, cutoff=0.6
        ):
            original = lower_to_original[match]
            if original not in suggestions:
                suggestions.append(original)
        suggestions = suggestions[:3]
        reply = f"Unknown command /{command_name}."
        if suggestions:
            reply += "\n\nDid you mean:\n" + "\n".join(
                f"/{name}" for name in suggestions
            )
        reply += "\n\nUse /help to see all commands."
        await update.message.reply_text(reply)
        return

    # Check that at least one AI provider is usable — Gemini OAuth login
    # OR a configured NVIDIA key, not specifically "Gemini is logged in".
    if not ai_router.configured_providers(user_id):
        await update.message.reply_text(
            "🔓 No AI provider is available (Gemini session expired/signed out, "
            "and no other AI model is set up).\n\n"
            "Use /login to sign in to Gemini, or /aimodel for NVIDIA, OpenAI, Claude, OpenRouter or your own model."
        )
        return

    # Show typing indicator
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action="typing"
    )

    async def answer() -> None:
        # Resolving the sign-in may renew it over the network.
        auth_mode, oauth = await asyncio.to_thread(_get_gemini_auth_context, user_id)
        response = await ai_router.send_message(
            user_id,
            user_message,
            file_manager,
            tool_runtime={"bot": context.bot, "chat_id": update.effective_chat.id},
            auth_mode=auth_mode,
            oauth=oauth,
        )
        await reply_long_text(update.message, response)

    return run_beside(update, context, "AI chat", "ai", answer)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle photo messages."""
    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    if update.message.photo and update.message.media_group_id:
        register_media_group_item(
            user_id=user_id,
            media_group_id=str(update.message.media_group_id),
            message_id=update.message.message_id,
            file_id=update.message.photo[-1].file_id,
        )

    if not ai_router.configured_providers(user_id):
        await update.message.reply_text(
            "🔓 No AI provider is available (Gemini session expired/signed out, "
            "and no other AI model is set up).\n\n"
            "Use /login to sign in to Gemini, or /aimodel for NVIDIA, OpenAI, Claude, OpenRouter or your own model."
        )
        return

    # Get the largest photo
    photo = update.message.photo[-1]
    return _analyse_image(update, context, user_id, photo)


async def handle_image_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle image document messages (including document-based Telegram albums)."""
    if not update.effective_user or not update.message or not update.message.document:
        return

    document = update.message.document
    mime_type = str(document.mime_type or "").lower()
    if not mime_type.startswith("image/"):
        return

    user_id = update.effective_user.id

    if update.message.media_group_id:
        register_media_group_item(
            user_id=user_id,
            media_group_id=str(update.message.media_group_id),
            message_id=update.message.message_id,
            file_id=document.file_id,
        )

    if not ai_router.configured_providers(user_id):
        await update.message.reply_text(
            "🔓 No AI provider is available (Gemini session expired/signed out, "
            "and no other AI model is set up).\n\n"
            "Use /login to sign in to Gemini, or /aimodel for NVIDIA, OpenAI, Claude, OpenRouter or your own model."
        )
        return

    return _analyse_image(update, context, user_id, document)


def _analyse_image(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, picture) -> "asyncio.Task":
    async def analyse() -> None:
        telegram_file = await picture.get_file()
        await _reply_with_gemini_image_analysis(
            update=update,
            context=context,
            user_id=user_id,
            image_bytes=bytes(await telegram_file.download_as_bytearray()),
        )

    return run_beside(update, context, "picture", "ai", analyse)


async def _reply_with_gemini_image_analysis(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    image_bytes: bytes,
) -> None:
    """Send image bytes + caption to Gemini and relay response to Telegram."""
    if not update.message:
        return

    caption = update.message.caption or "What's in this image?"

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action="typing"
    )

    auth_mode, oauth = await asyncio.to_thread(_get_gemini_auth_context, user_id)
    response = await ai_router.send_message_with_image(
        user_id,
        caption,
        image_bytes,
        auth_mode=auth_mode,
        oauth=oauth,
    )
    await reply_long_text(update.message, response)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Global fallback handler for any exception that escapes a handler.

    safe_command catches errors in registered handlers first.
    This handler covers edge cases: polling errors, network blips, etc.
    """
    import traceback

    error = context.error
    logger.error(f"Global error_handler caught: {error}", exc_info=error)

    tb_list = traceback.format_exception(
        None, error, error.__traceback__ if error else None
    )
    tb_string = "".join(tb_list)
    short_error = f"{type(error).__name__}: {str(error)}"

    # Resolve chat id
    chat_id = None

    from telegram import Update as _Update

    if isinstance(update, _Update):
        if update.effective_message:
            chat_id = update.effective_message.chat_id
        elif update.effective_chat:
            chat_id = update.effective_chat.id
    if not chat_id:
        return  # Nothing we can do without a destination

    # --- Notify user (Markdown, then plain-text fallback) ---
    md_msg = (
        f"\U0001f6a8 *An unexpected error occurred!*\n\n"
        f"`{short_error[:500]}`\n\n"
        f"_The bot is still running and ready for your next command._"
    )
    try:
        await context.bot.send_message(
            chat_id=chat_id, text=md_msg, parse_mode="Markdown"
        )
    except Exception:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"\U0001f6a8 Unexpected error: {short_error[:500]}\n\nThe bot is still running.",
            )
        except Exception as last_err:
            logger.error(f"error_handler: could not notify user: {last_err}")
            return

    # Tracebacks are logged locally only — never sent to external services
    # as they may contain file paths, env values, or token fragments.
    logger.debug(f"Full traceback for error_handler:\n{tb_string}")


# File System Commands


def _run_selftest_checks(user_id: int) -> list[tuple[str, bool, str]]:
    """Run non-GUI functional checks and return (name, ok, detail)."""
    checks: list[tuple[str, bool, str]] = []

    try:
        from pocket_desk_agent.command_map import COMMAND_REGISTRY, RETIRED_COMMANDS

        required = {
            "remote",
            "watch",
            "schedules",
            "pasteimage",
            "recipe",
            "agents",
            "appsend",
            "selftest",
            # Retired names still answer for one release.
            "remoteinfo",
            "pasteimages",
            "reciperun",
        }
        registered = {cmd for cmd, _, _ in COMMAND_REGISTRY} | {cmd for cmd, _, _ in RETIRED_COMMANDS}
        missing = sorted(required - registered)
        checks.append(
            (
                "command_registry",
                not missing,
                "all required commands registered"
                if not missing
                else f"missing commands: {', '.join(missing)}",
            )
        )
    except Exception as exc:
        checks.append(("command_registry", False, f"registry check error: {exc}"))

    try:
        bot_commands = get_bot_commands()
        from pocket_desk_agent.command_map import COMMAND_REGISTRY

        expected_menu_size = min(len(COMMAND_REGISTRY), TELEGRAM_MAX_BOT_COMMANDS)
        dropped = max(0, len(COMMAND_REGISTRY) - TELEGRAM_MAX_BOT_COMMANDS)
        ok = len(bot_commands) == expected_menu_size
        detail = (
            (
                "menu size matches Telegram API cap: "
                f"menu={len(bot_commands)}, registry={len(COMMAND_REGISTRY)}, "
                f"dropped={dropped}"
            )
            if ok
            else (
                "menu size mismatch: "
                f"menu={len(bot_commands)}, expected={expected_menu_size}, "
                f"registry={len(COMMAND_REGISTRY)}"
            )
        )
        checks.append(("telegram_menu", ok, detail))
    except Exception as exc:
        checks.append(("telegram_menu", False, f"menu check error: {exc}"))

    try:
        from pocket_desk_agent.handlers.scheduling import parse_screen_notify_request

        cases = [
            (
                "Usage limit reached every 30s in claude cooldown 2m",
                ("Usage limit reached", 30, "claude", 120),
            ),
            (
                "text every 10s on antigravity",
                ("text", 10, "antigravity", 0),
            ),
            (
                "text every 10s",
                ("text", 10, "screen", 0),
            ),
        ]
        parsed_ok = True
        for raw, expected in cases:
            if parse_screen_notify_request(raw) != expected:
                parsed_ok = False
                break
        checks.append(
            (
                "watchnotify_parser",
                parsed_ok,
                "suffix parsing for scope/cooldown works"
                if parsed_ok
                else "unexpected parse result for watchnotify expression",
            )
        )
    except Exception as exc:
        checks.append(
            ("watchnotify_parser", False, f"watchnotify parser check error: {exc}")
        )

    try:
        from pocket_desk_agent.remote.session import ACTIVE_SESSIONS
        from pocket_desk_agent.handlers.remote import sanitized_status

        status = sanitized_status(user_id)
        is_dict = isinstance(status, dict)
        has_active_key = "active" in status if is_dict else False
        active_count = len(ACTIVE_SESSIONS)
        checks.append(
            (
                "remote_status",
                is_dict and has_active_key,
                f"status shape valid; active_sessions={active_count}",
            )
        )
    except Exception as exc:
        checks.append(("remote_status", False, f"remote status check error: {exc}"))

    try:
        from pocket_desk_agent.recipe_registry import get_recipe_registry

        recipes = get_recipe_registry().list_recipes()
        checks.append(
            (
                "recipe_registry",
                True,
                f"recipe registry loaded ({len(recipes)} recipes)",
            )
        )
    except Exception as exc:
        checks.append(
            ("recipe_registry", False, f"recipe registry check error: {exc}")
        )

    return checks


async def selftest_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /selftest - run safe non-GUI functional checks."""
    if not update.message or not update.effective_user:
        return

    await update.message.reply_text("Running non-GUI selftest checks...")
    results = _run_selftest_checks(update.effective_user.id)

    passed = sum(1 for _, ok, _ in results if ok)
    failed = len(results) - passed
    status = "PASS" if failed == 0 else "FAIL"

    lines = [f"Selftest: {status} ({passed}/{len(results)} checks passed)", ""]
    for name, ok, detail in results:
        marker = "OK" if ok else "FAIL"
        lines.append(f"- {marker} {name}: {detail}")

    if failed:
        lines.extend(
            [
                "",
                "Note: this command validates non-GUI functional paths only.",
                "Use live commands (/claudescreen, /watchnotify, /remoteinfo) for desktop-level validation.",
            ]
        )

    await update.message.reply_text("\n".join(lines))


async def sync_commands_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /sync command - manual sync of bot commands with Telegram."""
    if not update.message or not update.effective_user:
        return

    await update.message.reply_text("🔄 Syncing bot commands with Telegram...")

    try:
        from pocket_desk_agent.telegram_ux import sync_command_menu

        await sync_command_menu(context.bot, get_bot_commands(), Config.AUTHORIZED_USER_IDS)
        await update.message.reply_text(
            "✅ Successfully synced commands with Telegram!"
        )
        logger.info(f"Bot commands manually synced by user {update.effective_user.id}")
    except Exception as e:
        await update.message.reply_text(f"❌ Error syncing commands: {str(e)}")
        logger.error(f"Manual sync failed: {e}")


async def update_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /update — apply an update and restart when code changed.

    One message is edited as the update moves on, instead of a new message
    per step.
    """
    if not update.message:
        return

    from pocket_desk_agent.telegram_ux import ProgressMessage

    async def install() -> None:
        progress = ProgressMessage(context.bot, update.effective_chat.id)
        await progress.update("🔄 Checking PyPI and installing the update… this can take a minute.")
        success, msg = await asyncio.to_thread(apply_update)
        if success:
            await progress.update(msg + "\n\n♻️ Restarting bot… it will say here when it's back.", parse_mode="Markdown")
            spawn_background_task(restart_bot_after_delay(bot=context.bot, chat_id=update.effective_chat.id))
        else:
            await progress.update(msg, parse_mode="Markdown")

    return run_beside(update, context, "update", "update", install)


def get_bot_commands():
    """Return a list of BotCommand objects for the Telegram menu."""
    from pocket_desk_agent.command_map import COMMAND_REGISTRY

    command_specs, dropped = trim_registry_for_telegram(COMMAND_REGISTRY)
    if dropped:
        logger.warning(
            "Telegram command menu capped at %d: registry=%d, dropped=%d",
            TELEGRAM_MAX_BOT_COMMANDS,
            len(COMMAND_REGISTRY),
            dropped,
        )
    return [BotCommand(cmd, desc) for cmd, desc in command_specs]


# Antigravity Automation Commands
