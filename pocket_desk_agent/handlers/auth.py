"""Authentication command handlers (login, authcode, checkauth, logout, setnvidiakey).

/login         — shows an inline keyboard with 2 OAuth options (Antigravity / Gemini CLI)
/authcode      — accepts either a raw auth code or a full callback URL
/checkauth     — checks current auth status
/logout        — signs out with confirmation
/setnvidiakey  — saves the NVIDIA NIM API key to the credentials file
"""

import asyncio
import logging
from urllib.parse import parse_qs, unquote, urlparse
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from pocket_desk_agent.antigravity_auth import decode_state
from pocket_desk_agent.handlers._shared import auth_client, gemini_client
from pocket_desk_agent.config import Config
from pocket_desk_agent.constants import (
    AUTH_MODE_ANTIGRAVITY,
    AUTH_MODE_GEMINI_CLI,
    AUTH_MODE_APIKEY,
)

logger = logging.getLogger(__name__)

# ── Callback data constants ──────────────────────────────────────────────────
_CB_LOGIN_ANTIGRAVITY = "login:antigravity"
_CB_LOGIN_GEMINI_CLI  = "login:gemini-cli"
_CB_PASTE_CODE = "login:paste"
_CB_CONFIRM_LOGOUT    = "confirm_logout"
_CB_CANCEL_LOGOUT     = "cancel_logout"


# ── /login ───────────────────────────────────────────────────────────────────

async def login_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /login — show OAuth method selection (or link if API key mode)."""
    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    # API key mode — no login needed
    if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
        await update.message.reply_text(
            "ℹ️ Gemini uses an *API key* here, so there is nothing to sign in to.\n\n"
            "Just start chatting! /aimodel gemini tests or changes the key.",
            parse_mode="Markdown",
        )
        return

    # Already authenticated
    if await asyncio.to_thread(auth_client.is_authenticated, user_id):
        user_info = await asyncio.to_thread(auth_client.get_user_info, user_id)
        if not user_info:
            await update.message.reply_text(
                "✅ Authentication is active, but user details could not be loaded right now.\n\n"
                "Use /checkauth to retry, or /logout if you want to re-authenticate."
            )
            return
        mode_label = {
            AUTH_MODE_ANTIGRAVITY: "Antigravity OAuth",
            AUTH_MODE_GEMINI_CLI:  "Gemini CLI OAuth",
        }.get(user_info.get("auth_mode", ""), "OAuth")
        await update.message.reply_text(
            f"✅ Already authenticated via *{mode_label}*\n\n"
            f"📧 Email: `{user_info.get('email', 'Unknown')}`\n\n"
            f"Use /logout to sign out.",
            parse_mode="Markdown",
        )
        return

    keyboard = [
        [InlineKeyboardButton("🔑 Use a Gemini API key (recommended)", callback_data="aim:gemini")],
        [
            InlineKeyboardButton(
                "🔵 Antigravity OAuth",
                callback_data=_CB_LOGIN_ANTIGRAVITY,
            ),
            InlineKeyboardButton(
                "🟢 Gemini CLI OAuth",
                callback_data=_CB_LOGIN_GEMINI_CLI,
            ),
        ]
    ]
    await update.message.reply_text(
        "🔐 *Connect Gemini*\n\n"
        "🔑 *API key*: the way that works for everyone. Make one for free on your phone and paste it here.\n\n"
        "The Google sign-ins below are for work accounts that still have access. Google doesn't answer apps like "
        "this one with a personal Antigravity or Gemini CLI sign-in any more, and its rules don't allow an "
        "Antigravity sign-in in other apps.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ── Inline button handler ────────────────────────────────────────────────────

async def login_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle the OAuth method selection button press."""
    query = update.callback_query
    if not query or not query.from_user:
        return

    user_id = query.from_user.id
    data = query.data

    if data == _CB_CONFIRM_LOGOUT:
        await _do_logout(query, user_id)
        return
    if data == _CB_PASTE_CODE:
        from pocket_desk_agent.handlers.menu import ask_for_input

        await ask_for_input(
            context, query.message.chat_id, user_id, "authcode",
            "Paste the code, or the whole address of the page you landed on",
        )
        return
    if data == _CB_CANCEL_LOGOUT:
        await query.answer("Cancelled.")
        await query.edit_message_text("❌ Logout cancelled.")
        return

    if data not in (_CB_LOGIN_ANTIGRAVITY, _CB_LOGIN_GEMINI_CLI):
        await query.answer("Unknown action.")
        return

    if await asyncio.to_thread(auth_client.is_authenticated, user_id):
        # A button on an old message: a new link here would do nothing but confuse.
        await query.answer("Already signed in.")
        await query.edit_message_text("✅ You're already signed in. Use /logout first to sign in another way.")
        return

    auth_mode = AUTH_MODE_ANTIGRAVITY if data == _CB_LOGIN_ANTIGRAVITY else AUTH_MODE_GEMINI_CLI
    mode_label = "Antigravity OAuth" if auth_mode == AUTH_MODE_ANTIGRAVITY else "Gemini CLI OAuth"

    await query.answer(f"Generating {mode_label} link…")
    await query.edit_message_text(f"🔄 Generating *{mode_label}* link… please wait.", parse_mode="Markdown")

    try:
        # Get the right OAuth instance for this mode
        oauth = auth_client.new_sign_in(user_id, auth_mode)
        auth_url, verifier = oauth.build_authorization_url()

        # Store verifier + mode for /authcode
        auth_client.remember_sign_in(user_id, verifier, auth_mode)

        await query.edit_message_text(
            f"🔗 *{mode_label} — Authentication Link*\n\n"
            f"`{auth_url}`\n\n"
            f"📱 *Steps:*\n"
            f"1\\. Open the link above on any device\n"
            f"2\\. Sign in with your Google account\n"
            f"3\\. Grant the requested permissions\n"
            f"4\\. You'll land on a callback page — copy the *full URL* or just the code\n"
            f"5\\. Tap *Paste the code* below, or send `/authcode <code_or_full_url>`\n\n"
            f"⏰ Link expires in 10 minutes",
            parse_mode="MarkdownV2",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🌐 Open Google sign-in", url=auth_url)],
                [InlineKeyboardButton("📋 Paste the code", callback_data=_CB_PASTE_CODE)],
            ]),
        )
        logger.info(f"Generated {auth_mode} auth link for user {user_id}")

    except Exception as e:
        await query.edit_message_text(f"❌ Error generating link: {e}")
        logger.error(f"login_button_callback error: {e}", exc_info=True)


# ── /authcode ────────────────────────────────────────────────────────────────

async def authcode_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /authcode — accepts a raw code or full callback URL."""
    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    if await asyncio.to_thread(auth_client.is_authenticated, user_id):
        await update.message.reply_text(
            "✅ You're already authenticated!\n\n"
            "Use /logout to sign out first if you want to re-authenticate."
        )
        return

    if not context.args:
        await update.message.reply_text(
            "ℹ️ *Usage:* `/authcode <code_or_callback_url>`\n\n"
            "*Examples:*\n"
            "`/authcode 4/0AanRRrtT…`\n"
            "`/authcode http://localhost:51121/oauth-callback?code=4/0AanRRrtT…`\n\n"
            "Start with `/login` to get your authentication link.",
            parse_mode="Markdown",
        )
        return

    raw_input = " ".join(context.args).strip()

    # The authorization code is a credential: don't leave it in the chat
    # history (best effort — same treatment as /setnvidiakey).
    try:
        await context.bot.delete_message(
            chat_id=update.effective_chat.id, message_id=update.message.message_id
        )
    except Exception as exc:
        logger.info("Could not delete /authcode message (non-fatal): %s", exc)

    # Auto-detect and extract code from callback URL
    auth_code = unquote(raw_input)  # copied out of an address, its "/" reads %2F
    callback_state = None
    if raw_input.startswith("http://") or raw_input.startswith("https://"):
        try:
            parsed = urlparse(raw_input)
            params = parse_qs(parsed.query)
            if "code" in params:
                auth_code = params["code"][0]
                callback_state = params.get("state", [None])[0]
                logger.info(f"Extracted auth code from callback URL for user {user_id}")
            elif "error" in params:
                await update.message.reply_text(
                    "❌ Google didn't finish that sign-in (it was cancelled or refused). Use /login to try again."
                )
                return
            else:
                await update.message.reply_text(
                    "❌ The URL doesn't contain a `code` parameter.\n\n"
                    "Please paste the correct callback URL or just the authorization code."
                )
                return
        except Exception as exc:
            logger.warning(f"Failed to parse URL, treating as raw code: {exc}")

    started_auth_mode = None
    verifier = auth_client._pending_verifiers.get(user_id)
    if callback_state:
        # The address says which sign-in it answers; with two links open, the
        # newest one isn't always the one they finished.
        decoded_verifier, _ = decode_state(callback_state)
        if decoded_verifier:
            # Anyone can write an address with their own code and verifier in it.
            # Accepting it would sign the bot in to their Google account.
            started_auth_mode = auth_client.started_sign_in_mode(user_id, decoded_verifier)
            if not started_auth_mode:
                logger.warning("Refused a sign-in address user %s did not start here", user_id)
                await update.message.reply_text(
                    "❌ That address isn't from a sign-in you started here, or it's too old.\n\n"
                    "Use /login to get a new link, and only paste the address you land on yourself."
                )
                return
            verifier = decoded_verifier

    if not verifier:
        await update.message.reply_text(
            "❌ No pending authentication found.\n\n"
            "Please use /login first to start the authentication process. "
            "If you're pasting a callback URL, make sure it includes both `code` and `state`."
        )
        return

    auth_mode = (
        started_auth_mode
        or auth_client._pending_auth_modes.get(user_id)
        or auth_client.get_auth_mode(user_id, fallback=Config.GEMINI_AUTH_MODE)
    )

    await update.message.reply_text("🔄 Processing authorization code… please wait.")

    try:
        oauth = auth_client.new_sign_in(user_id, auth_mode)
        # Network calls: keep them off the event loop so the bot stays responsive.
        success = await asyncio.to_thread(oauth.exchange_code, auth_code, verifier)

        if success:
            auth_client.use_sign_in(user_id, oauth)
            # Clean up pending state
            auth_client.forget_sign_ins(user_id)

            user_info = await asyncio.to_thread(auth_client.get_user_info, user_id, auth_mode=auth_mode) or {
                "email": oauth.email,
                "project_id": getattr(oauth, "project_id", None),
            }
            mode_label = "Gemini CLI OAuth" if auth_mode == AUTH_MODE_GEMINI_CLI else "Antigravity OAuth"
            project_line = ""
            if user_info.get("project_id"):
                project_line = f"\n🏗️ Project: `{user_info['project_id']}`"

            await update.message.reply_text(
                f"✅ *Authentication successful!*\n\n"
                f"🔑 Mode: *{mode_label}*\n"
                f"📧 Email: `{user_info.get('email', 'Unknown')}`"
                f"{project_line}\n\n"
                f"You can now use all bot features! Try /help.",
                parse_mode="Markdown",
            )
            logger.info(f"User {user_id} authenticated via {auth_mode}")

            # Refresh GeminiClient oauth if it matches the mode
            try:
                if gemini_client._auth_mode == auth_mode and gemini_client._oauth:
                    gemini_client._oauth = oauth
            except Exception:
                pass

        elif getattr(oauth, "last_error", ""):
            await update.message.reply_text(f"⚠️ {oauth.last_error}")

        else:
            await update.message.reply_text(
                "❌ Authentication failed.\n\n"
                "Possible reasons:\n"
                "• Invalid or expired authorization code\n"
                "• Code already used\n"
                "• Network error\n\n"
                "Please use /login to get a new link."
            )

    except Exception as e:
        await update.message.reply_text(
            f"❌ Error processing authorization code: {e}\n\nPlease try /login again."
        )
        logger.error(f"authcode_command error: {e}", exc_info=True)


# ── /checkauth ───────────────────────────────────────────────────────────────

async def checkauth_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /checkauth — display current authentication status."""
    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
        key_set = bool(Config.GOOGLE_API_KEY)
        await update.message.reply_text(
            f"{'✅' if key_set else '❌'} *API Key Mode*\n\n"
            f"API key: {'configured ✓' if key_set else 'not set, add it with /aimodel gemini'}",
            parse_mode="Markdown",
        )
        return

    if await asyncio.to_thread(auth_client.is_authenticated, user_id):
        user_info = await asyncio.to_thread(auth_client.get_user_info, user_id)
        if not user_info:
            await update.message.reply_text(
                "✅ Authentication is active, but user details could not be loaded right now."
            )
            return
        mode_label = {
            AUTH_MODE_ANTIGRAVITY: "Antigravity OAuth",
            AUTH_MODE_GEMINI_CLI:  "Gemini CLI OAuth",
        }.get(user_info.get("auth_mode", ""), "OAuth")
        project_line = ""
        if user_info.get("project_id"):
            project_line = f"\n🏗️ Project: `{user_info['project_id']}`"

        await update.message.reply_text(
            f"✅ *Authenticated*\n\n"
            f"🔑 Mode: *{mode_label}*\n"
            f"📧 Email: `{user_info.get('email', 'Unknown')}`"
            f"{project_line}\n\n"
            f"You can use all bot features!",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(
            "⏳ *Not authenticated yet.*\n\n"
            "Use /login to start the authentication process.",
            parse_mode="Markdown",
        )


# ── /logout ──────────────────────────────────────────────────────────────────

async def logout_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /logout — confirm then clear authentication."""
    if not update.effective_user or not update.message:
        return

    user_id = update.effective_user.id

    if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
        await update.message.reply_text(
            "ℹ️ Gemini uses an API key on this PC, so there is no sign-in to end.\n\n"
            "To change the key or go back to a Google sign-in, send /aimodel gemini."
        )
        return

    if not await asyncio.to_thread(auth_client.is_authenticated, user_id):
        await update.message.reply_text(
            "ℹ️ You're not currently authenticated.\n\nUse /login to authenticate."
        )
        return

    keyboard = [[
        InlineKeyboardButton("✅ Yes, logout", callback_data=_CB_CONFIRM_LOGOUT),
        InlineKeyboardButton("❌ Cancel",      callback_data=_CB_CANCEL_LOGOUT),
    ]]
    await update.message.reply_text(
        "⚠️ Are you sure you want to logout?\n\n"
        "This clears your Google sign-in on this bot. Other allowed users keep theirs.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def _do_logout(query, user_id: int):
    """Execute the actual logout after confirmation."""
    auth_client.logout_user(user_id)
    await query.answer("Logged out.")
    await query.edit_message_text(
        "✅ Logged out successfully.\n\nUse /login to authenticate again."
    )
    logger.info(f"User {user_id} logged out")


# ── /setnvidiakey ───────────────────────────────────────────────────────────

async def setnvidiakey_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /setnvidiakey — save the NVIDIA NIM API key from chat.

    Writes to the same ~/.pdagent/credentials file `pdagent configure` uses,
    reloads Config immediately, and deletes the user's message afterward
    (best-effort) so the raw key doesn't sit in chat history.
    """
    if not update.effective_user or not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "ℹ️ *Usage:* `/setnvidiakey <key>`\n\n"
            "Get a key from build.nvidia.com (NVIDIA NIM). Keys start with `nvapi-`.\n\n"
            "This lets the bot fall back to NVIDIA when Gemini's quota runs out. "
            "See /aiprovider to control which provider is tried first.",
            parse_mode="Markdown",
        )
        return

    key = context.args[0].strip()
    if not key.startswith("nvapi-"):
        await update.message.reply_text(
            "❌ That doesn't look like an NVIDIA API key — keys start with `nvapi-`.\n\n"
            "Get one from build.nvidia.com and try again.",
            parse_mode="Markdown",
        )
        return

    from pocket_desk_agent import configure as configure_module
    from pocket_desk_agent.config import Config

    configure_module.ensure_app_dir()
    cred_path = configure_module.credentials_path()
    cred_parser = configure_module.read_ini(cred_path)
    if not cred_parser.has_section("default"):
        cred_parser["default"] = {}
    cred_parser["default"]["nvidia_api_key"] = key
    configure_module.write_credentials(cred_path, cred_parser)

    configure_module.set_saved_env(NVIDIA_API_KEY=key)
    Config.load()

    await update.message.reply_text(
        "✅ NVIDIA API key saved. It's now available as a fallback provider — see /aiprovider."
    )

    try:
        await context.bot.delete_message(
            chat_id=update.effective_chat.id, message_id=update.message.message_id
        )
    except Exception as exc:
        logger.info("Could not delete /setnvidiakey message (non-fatal): %s", exc)
