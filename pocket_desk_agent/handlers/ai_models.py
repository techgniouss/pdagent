"""/aimodel: set up the AI providers besides Gemini, from Telegram.

``/aimodel`` shows every provider with buttons. With arguments:

* ``/aimodel openai <key> [model]`` (also ``openrouter``, ``claude``, ``nvidia``)
* ``/aimodel gemini <key>`` for Gemini; ``/aimodel gemini signin`` goes back to a Google sign-in
* ``/aimodel local <address> [model] [key]`` for Ollama, LM Studio and the like
* ``/aimodel <provider> model <name>``, ``models``, ``test``, ``first``, ``off``
* ``/aimodel <provider> model auto`` lets the bot pick the model again
* ``/aimodel auto on|off|now``: move to each provider's newest model by itself
* ``/aimodel signin claudecode|codex|openrouter``: sign in from the phone

Every step also has a button. A message that carries a key or a sign-in code
is deleted once it's used.

Claude and ChatGPT plans sign in through Claude Code and Codex themselves
(``integrations/cli_login``); their logins are never used by the bot's own AI.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from pocket_desk_agent import ai_providers as providers
from pocket_desk_agent.async_utils import reply_later, spawn_background_task
from pocket_desk_agent.config import Config
from pocket_desk_agent.constants import AUTH_MODE_APIKEY

logger = logging.getLogger(__name__)

AIM_PREFIX = "aim"
GEMINI_KEY_URL = "https://aistudio.google.com/apikey"
_listed: dict[tuple[int, str], list[str]] = {}
_openrouter_pending: dict[int, tuple[str, float]] = {}
_SIGNIN_TTL = 10 * 60
SUBSCRIPTION_TOOLS = {"claudecode": "claude", "codex": "codex"}

USAGE = (
    "Set up an AI provider:\n"
    "/aimodel gemini <key>\n"
    "/aimodel openai <key> [model]\n"
    "/aimodel claude <key> [model]\n"
    "/aimodel openrouter <key> [model]\n"
    "/aimodel nvidia <key> [model]\n"
    "/aimodel local <address> [model] [key]   e.g. /aimodel local ollama qwen3.8:27b\n"
    "/aimodel <provider> model <name> | models | test | first | off\n"
    "/aimodel <provider> model auto   the bot picks the newest one\n"
    "/aimodel auto on | off | now   newest models by itself\n"
    "/aimodel signin claudecode | codex | openrouter\n\n"
    "/aiprovider sets the order they're tried in. "
    "Or just send /aimodel and use the buttons."
)


_SECRET_RE = re.compile(
    r"^\s*(sk-[A-Za-z0-9_-]{16,}|nvapi-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|AQ\.[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z._-]{20,}|"
    r"1//[0-9A-Za-z_-]{20,}|\d{6,12}:[A-Za-z0-9_-]{30,}|4/0[A-Za-z0-9_-]{20,}|"
    r"https?://(?:localhost|127\.0\.0\.1)(?::\d+)?/\S*[?&]code=\S+)\s*$"
)


def looks_like_secret(text: str) -> bool:
    """A message that is only an API key or token (never sent to the AI chat)."""
    return bool(text) and bool(_SECRET_RE.match(text))


def _label(provider: str) -> str:
    return "Gemini" if provider == "gemini" else providers.PROVIDERS[provider].label


def _picked_for_you(provider: str) -> str:
    from pocket_desk_agent import model_lookup

    if provider == "local":
        return ""
    return " (kept newest for you)" if model_lookup.is_automatic(providers.model_setting(provider)) else ""


def _status_line(provider: str) -> str:
    spec = providers.PROVIDERS[provider]
    current = providers.settings(provider)
    ok = providers.provider_configured(provider)
    place = Config.AI_PROVIDER_ORDER.index(provider) + 1 if provider in Config.AI_PROVIDER_ORDER else None
    where = f" · #{place} in order" if place and ok else (" · not in the order" if ok else "")
    if provider == "local":
        detail = f"{current['model']} at {current['base_url']}" if ok else "not set"
    else:
        detail = current["model"] + _picked_for_you(provider) if ok else "no key"
    return f"{'✅' if ok else '➖'} {spec.label}: {detail}{where}"


def _gemini_line() -> str:
    place = Config.AI_PROVIDER_ORDER.index("gemini") + 1 if "gemini" in Config.AI_PROVIDER_ORDER else None
    if Config.GEMINI_AUTH_MODE != AUTH_MODE_APIKEY:
        return "🔑 Gemini: works best with an API key now, tap Gemini below"
    if not Config.GOOGLE_API_KEY:
        return "➖ Gemini: no key"
    return f"✅ Gemini: {Config.GEMINI_MODEL}{_picked_for_you('gemini')}" + (f" · #{place} in order" if place else " · not in the order")


def gemini_text() -> str:
    how = (
        "Tap Paste API key, or send: /aimodel gemini <API key>\n"
        f"Make a key at {GEMINI_KEY_URL}. A free one is enough to start; Google may use what you send with a free key "
        "to improve its products."
    )
    if Config.GEMINI_AUTH_MODE != AUTH_MODE_APIKEY:
        how += (
            "\n\nNow set to a Google sign-in (/login). Google doesn't allow Antigravity and Gemini CLI sign-ins from "
            "personal accounts in apps like this one any more, so a key is the way that works."
        )
    return f"{_gemini_line()}\n\n{how}\n\nModel now: {Config.GEMINI_MODEL}{_picked_for_you('gemini')}"


def gemini_markup() -> InlineKeyboardMarkup:
    from pocket_desk_agent import model_lookup

    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(label, callback_data=f"{AIM_PREFIX}:gemini:{action}")

    rows = [
        [InlineKeyboardButton("🌐 Get a key", url=GEMINI_KEY_URL), button("🔑 Paste API key", "key")],
        [button("📋 Pick a model", "models"), button("🧪 Test", "test")],
        [button("⬆️ Try it first", "first")],
    ]
    if Config.AI_AUTO_MODELS and not model_lookup.is_automatic("GEMINI_MODEL"):
        rows.append([button("🔄 Let the bot pick the newest", "newest")])
    if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
        rows.append([button("↩️ Use a Google sign-in instead", "signin")])
    rows.append([InlineKeyboardButton("⬅️ All providers", callback_data=f"{AIM_PREFIX}:all")])
    return InlineKeyboardMarkup(rows)


async def test_gemini() -> str:
    from pocket_desk_agent import gemini_client as gemini_module
    from pocket_desk_agent import model_lookup

    if not model_lookup.is_set_up("gemini"):
        return "Gemini isn't set up yet. Send /aimodel gemini and tap Paste API key."

    def ask() -> tuple[str, dict]:
        gemini_module.allow_one_try()  # the user asked to know now
        model = Config.GEMINI_MODEL
        data = model_lookup._ask("gemini", "GEMINI_MODEL", model)
        if model_lookup.is_gone(data.get("error")):
            other = model_lookup.find_replacement("gemini", "GEMINI_MODEL", model)
            if other:
                return other, model_lookup._ask("gemini", "GEMINI_MODEL", other)
        return model, data

    model, data = await asyncio.to_thread(ask)
    if data.get("error"):
        return "❌ " + (data["error"] if data.get("rate_limited") else gemini_module._gemini_problem(str(data["error"])))
    return "\n\n".join([f"✅ Gemini answers, with the model {model}.", *model_lookup.take_notices()])


async def _gemini_command(update: Update, context: ContextTypes.DEFAULT_TYPE, rest: list[str]) -> None:
    message, sub = update.message, rest[0].lower() if rest else ""
    if not rest:
        await message.reply_text(gemini_text(), reply_markup=gemini_markup())
    elif sub == "model" and len(rest) == 2:
        await _set_model(message, "gemini", rest[1])
    elif sub == "models" and len(rest) == 1:
        text, markup = await _models_markup(update.effective_user.id, "gemini")
        await message.reply_text(text, reply_markup=markup)
    elif sub == "test" and len(rest) == 1:
        reply_later(message, test_gemini())
    elif sub == "first" and len(rest) == 1:
        await message.reply_text(f"✅ Order now: {', '.join(_move_first('gemini'))}")
    elif sub == "signin" and len(rest) == 1:
        await asyncio.to_thread(providers.use_google_sign_in)
        await message.reply_text("✅ Gemini uses a Google sign-in again. Send /login to sign in. Your key stays saved on the PC.")
    else:
        await _delete(context, update)  # it may be a key, whatever its form
        key = rest[0]
        if len(rest) > 1 or len(key) < 20:
            await message.reply_text(
                "That doesn't look like a Gemini API key, so I deleted the message and saved nothing.\n\n" + gemini_text(),
                reply_markup=gemini_markup())
            return
        problem = await asyncio.to_thread(providers.check_gemini_key, key)
        if problem:
            await message.reply_text(
                f"❌ {problem} I saved nothing. Copy the whole key and try again.", reply_markup=gemini_markup())
            return
        order = await asyncio.to_thread(providers.save_gemini_key, key)
        await message.reply_text(f"✅ Gemini key saved. Order: {', '.join(order)}\n\nTesting it now…")
        reply_later(message, test_gemini())


def overview_text() -> str:
    lines = ["AI providers (tried in this order: " + ", ".join(Config.AI_PROVIDER_ORDER) + ")\n", 
             _gemini_line()]
    lines += [_status_line(p) for p in providers.PROVIDERS]
    lines.append(
        "\nYour Claude or ChatGPT plan: sign in to Claude Code or Codex below, then use /claudecode or /codex. "
        "Claude and OpenAI only allow their plans in their own apps, so the bot's chat uses an API key for them."
    )
    lines.append(
        "\nNewest models: on. Once a day I look for a newer version of each model, test it, and move to it. "
        "A model you picked yourself stays." if Config.AI_AUTO_MODELS else
        "\nNewest models: off. I keep the models set here."
    )
    lines.append("\nPick one to set it up, test it or move it first.")
    return "\n".join(lines)


def overview_markup() -> InlineKeyboardMarkup:
    rows, row = [], [InlineKeyboardButton("Gemini", callback_data=f"{AIM_PREFIX}:gemini")]
    for provider, spec in providers.PROVIDERS.items():
        row.append(InlineKeyboardButton(spec.label, callback_data=f"{AIM_PREFIX}:{provider}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("🟠 Sign in: Claude plan", callback_data=f"{AIM_PREFIX}:sub:claude"),
        InlineKeyboardButton("⚫ Sign in: ChatGPT plan", callback_data=f"{AIM_PREFIX}:sub:codex"),
    ])
    rows.append([InlineKeyboardButton("⬆️ Try Gemini first", callback_data=f"{AIM_PREFIX}:gemini:first")])
    on = Config.AI_AUTO_MODELS
    rows.append([InlineKeyboardButton(
        f"🔄 Newest models: turn {'off' if on else 'on'}", callback_data=f"{AIM_PREFIX}:auto:{'off' if on else 'on'}")])
    if on:
        rows[-1].append(InlineKeyboardButton("🔎 Look now", callback_data=f"{AIM_PREFIX}:auto:now"))
    return InlineKeyboardMarkup(rows)


def provider_text(provider: str) -> str:
    spec = providers.PROVIDERS[provider]
    current = providers.settings(provider)
    if provider == "local":
        how = (
            "Your own model on a server that speaks the OpenAI chat format, such as Ollama or LM Studio.\n"
            "Tap Set server, or send: /aimodel local <address> <model>\n"
            "Addresses: ollama (http://localhost:11434/v1), lmstudio (http://localhost:1234/v1), or your own.\n\n"
            "Open models that handle tools and screenshots best:\n"
            + "\n".join(f"• {name}: {note}" for name, note in providers.SUGGESTED_MODELS)
        )
    else:
        how = f"Tap Paste API key, or send: /aimodel {provider} <API key> [model]\nGet a key at {spec.key_url}"
        if provider == "openrouter":
            how += "\nOr tap Sign in with OpenRouter: it makes a key for this bot from your phone."
    model = f"Model now: {current['model'] or '(not set)'}{_picked_for_you(provider) if current['model'] else ''}"
    return f"{_status_line(provider)}\n\n{how}\n\n{model}"


def provider_markup(provider: str) -> InlineKeyboardMarkup:
    if provider == "local":
        setup = [InlineKeyboardButton("🖥 Set server", callback_data=f"{AIM_PREFIX}:{provider}:server")]
    else:
        setup = [InlineKeyboardButton("🔑 Paste API key", callback_data=f"{AIM_PREFIX}:{provider}:key")]
        if provider == "openrouter":
            setup.append(InlineKeyboardButton("🌐 Sign in with OpenRouter", callback_data=f"{AIM_PREFIX}:{provider}:signin"))
    buttons = [
        setup,
        [InlineKeyboardButton("📋 Pick a model", callback_data=f"{AIM_PREFIX}:{provider}:models"),
         InlineKeyboardButton("🧪 Test", callback_data=f"{AIM_PREFIX}:{provider}:test")],
        [InlineKeyboardButton("⬆️ Try it first", callback_data=f"{AIM_PREFIX}:{provider}:first"),
         InlineKeyboardButton("⏹ Turn off", callback_data=f"{AIM_PREFIX}:{provider}:off")],
        *([] if provider == "local" or _picked_for_you(provider) or not Config.AI_AUTO_MODELS else [
            [InlineKeyboardButton("🔄 Let the bot pick the newest", callback_data=f"{AIM_PREFIX}:{provider}:newest")]]),
        [InlineKeyboardButton("⬅️ All providers", callback_data=f"{AIM_PREFIX}:all")],
    ]
    return InlineKeyboardMarkup(buttons)


def _client(provider: str):
    from pocket_desk_agent.handlers._shared import ai_router

    return ai_router.clients.get(provider)


async def test_provider(provider: str) -> str:
    if not providers.provider_configured(provider):
        return f"{providers.PROVIDERS[provider].label} isn't set up yet."
    client = _client(provider)
    payload = {
        "model": providers.settings(provider)["model"],
        "messages": [{"role": "user", "content": "Reply with the single word: ready"}],
        # Room for models that think first; the answer itself is one word.
        "max_tokens": 500,
    }
    allow = getattr(client, "allow_one_try", None)
    if allow is not None:
        allow()  # the user asked to know now, even during a pause
    data = await asyncio.to_thread(client._call_raw, payload)
    if data.get("rate_limited"):
        return f"❌ {data['error']}"
    if data.get("error"):
        return f"❌ {client._error_text(str(data['error']))}"
    try:
        reply = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        return "❌ The answer wasn't in the expected format."
    return f"✅ {providers.PROVIDERS[provider].label} answered: {reply[:200] or '(empty)'}"


async def _models_markup(user_id: int, provider: str) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    if provider == "gemini":
        from pocket_desk_agent import model_lookup

        offers, error = await asyncio.to_thread(model_lookup.list_offers, provider)
        names = [offer.name for offer in offers if not any(word in offer.name for word in model_lookup.NOT_FOR_CHAT)]
        names.sort(key=lambda name: (not name.startswith("gemini"), [-part for part in model_lookup._version(name)], name))
    else:
        names, error = await asyncio.to_thread(providers.list_provider_models, provider)
    if error:
        return f"Couldn't list models: {error}.\nYou can still set one: /aimodel {provider} model <name>", None
    if not names:
        return "No models found. For Ollama, download one first, e.g. ollama pull qwen3.8:27b", None
    shown = names[:30]
    _listed[(user_id, provider)] = shown
    rows = [[InlineKeyboardButton(name[:60], callback_data=f"{AIM_PREFIX}:{provider}:pick:{i}")] for i, name in enumerate(shown)]
    more = f"\n…and {len(names) - 30} more; set any with /aimodel {provider} model <name>" if len(names) > 30 else ""
    return f"Models on {_label(provider)}:{more}", InlineKeyboardMarkup(rows)


async def look_for_newer(provider: Optional[str] = None) -> str:
    """Look for newer models now, and say what came of it."""
    from pocket_desk_agent import model_lookup

    if provider is None:
        await asyncio.to_thread(model_lookup.look_at_all, True)
    else:
        await asyncio.to_thread(model_lookup.look, provider)
    news = model_lookup.take_notices()
    if news:
        return "\n\n".join(news)
    lines = [
        f"• {label}: {getattr(Config, providers.model_setting(name))}"
        for name, label in model_lookup.LABELS.items()
        if (name == provider or provider is None) and model_lookup.is_set_up(name)
    ]
    if not lines:
        return "No AI provider with a list of models is set up yet. /aimodel shows them all."
    return "✅ Nothing newer to move to right now. In use:\n" + "\n".join(lines)


def _look_beside(message, provider: Optional[str] = None) -> None:
    """The look-up asks each provider, so it runs beside the bot's other work."""
    reply_later(message, look_for_newer(provider))


def _move_first(provider: str) -> list[str]:
    order = [provider] + [p for p in Config.AI_PROVIDER_ORDER if p != provider]
    return providers.set_order(order)


async def aimodel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    args = list(context.args or [])
    if not args:
        await update.message.reply_text(overview_text(), reply_markup=overview_markup())
        return
    if args[0].lower() in {"signin", "login"}:
        await _signin_command(update, context, args[1:])
        return
    if args[0].lower() == "auto" and len(args) == 2 and args[1].lower() in {"on", "off", "now"}:
        await _auto(update.message, args[1].lower())
        return
    provider = providers.resolve(args[0])
    if provider == "gemini":
        await _gemini_command(update, context, args[1:])
        return
    if provider is None:
        await update.message.reply_text(USAGE)
        return
    spec = providers.PROVIDERS[provider]
    rest = args[1:]
    sub = rest[0].lower() if rest else ""
    user_id = update.effective_user.id

    if not rest:
        await update.message.reply_text(provider_text(provider), reply_markup=provider_markup(provider))
        return
    if sub == "model" and len(rest) == 2:
        await _set_model(update.message, provider, rest[1])
        return
    if sub == "models" and len(rest) == 1:
        text, markup = await _models_markup(user_id, provider)
        await update.message.reply_text(text, reply_markup=markup)
        return
    if sub == "test" and len(rest) == 1:
        await update.message.reply_text(await test_provider(provider))
        return
    if sub == "first" and len(rest) == 1:
        order = _move_first(provider)
        await update.message.reply_text(f"✅ Order now: {', '.join(order)}")
        return
    if sub == "off" and len(rest) == 1:
        order = providers.remove_provider(provider)
        await update.message.reply_text(f"⏹ {spec.label} is off. Order now: {', '.join(order)}")
        return

    if provider != "local" or len(rest) > 2:
        # The message carries a key: take it out of the chat before anything
        # else, so a bad format or an error can't leave it there.
        await _delete(context, update)
    if provider == "local":
        address = rest[0]
        error = providers.validate_base_url(address)
        if error:
            await update.message.reply_text(f"❌ {error}\n\n{USAGE}")
            return
        model = rest[1] if len(rest) > 1 else None
        key = rest[2] if len(rest) > 2 else None
        if key is None and providers.normalize_base_url(address) != providers.settings("local")["base_url"].rstrip("/"):
            key = ""  # the saved key belongs to the old server; never hand it to another one
        if model is None:
            names, list_error = await asyncio.to_thread(providers.list_models, address, providers.settings("local")["api_key"] if key is None else key)
            if list_error:
                await update.message.reply_text(f"❌ {list_error}. Check that the server is running, then try again.")
                return
            if not names:
                await update.message.reply_text("That server has no models yet. For Ollama: ollama pull qwen3.8:27b")
                return
            model = names[0]
        order = providers.save_provider("local", base_url=address, model=model, api_key=key)
        text = f"✅ Your own model is set: {model} at {providers.normalize_base_url(address)}.\nOrder: {', '.join(order)}"
    else:
        key = rest[0]
        if len(key) < 12 or " " in key:
            await update.message.reply_text(f"That doesn't look like a {spec.label} API key, so I deleted the message and saved nothing.\n\n{USAGE}")
            return
        model = rest[1] if len(rest) > 1 else None
        order = providers.save_provider(provider, api_key=key, model=model)
        text = f"✅ {spec.label} key saved (model {providers.settings(provider)['model']}).\nOrder: {', '.join(order)}"
    await update.message.reply_text(text + f"\n\nTest it: /aimodel {provider} test. Move it first: /aimodel {provider} first")


async def _set_model(message, provider: str, name: str) -> None:
    label = _label(provider)
    if name.lower() != "auto":
        providers.set_model(provider, name)
        await message.reply_text(f"✅ {label} will use {name}. /aimodel {provider} test checks it.")
        return
    if provider == "local":
        await message.reply_text("Your own server has no newest model to follow. Name one: /aimodel local model <name>")
        return
    model = providers.set_model(provider, None)
    if not Config.AI_AUTO_MODELS:
        await message.reply_text(f"✅ {label} uses {model}. Newest models are off; /aimodel auto on turns them on.")
        return
    await message.reply_text(f"✅ I pick {label}'s model from now on. It's {model}; looking for a newer one…")
    _look_beside(message, provider)


async def _auto(message, action: str) -> None:
    if action == "now":
        if not Config.AI_AUTO_MODELS:
            await message.reply_text("Newest models are off. /aimodel auto on turns them on.")
            return
        await message.reply_text("🔎 Asking your AI providers for their models…")
        _look_beside(message)
        return
    providers.set_auto_models(action == "on")
    if action == "on":
        await message.reply_text("✅ I'll move to the newest suitable models by myself. Looking now…")
        _look_beside(message)
    else:
        await message.reply_text("✅ Newest models are off. I use the models from your settings, and only replace one that was turned off.")


# ── Sign-ins from the phone ─────────────────────────────────────────────
async def _delete(context, update) -> None:
    try:
        await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=update.message.message_id)
    except Exception as exc:
        logger.info("Could not delete the message with a code (non-fatal): %s", exc)


def _paste_markup(which: str) -> list[list[InlineKeyboardButton]]:
    return [[InlineKeyboardButton("📋 Paste the code or address", callback_data=f"{AIM_PREFIX}:paste:{which}")]]


async def start_openrouter_signin(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    url, verifier = providers.openrouter_signin()
    _openrouter_pending[user_id] = (verifier, time.time())
    text = (
        "🌐 Sign in with OpenRouter\n\n"
        "1. Open the link and sign in on your phone.\n"
        "2. Approve the key for Pocket Desk Agent. The page then shows a code.\n"
        "3. Copy it, tap Paste the code, and send it here.\n\n"
        "The code works for 10 minutes. The key uses your OpenRouter credits."
    )
    rows = [[InlineKeyboardButton("🌐 Open OpenRouter", url=url)]] + _paste_markup("openrouter")
    return text, InlineKeyboardMarkup(rows)


async def start_subscription_signin(
    user_id: int, tool: str, device: bool = False, chat_id: Optional[int] = None,
) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    from pocket_desk_agent.integrations import cli_login

    if not cli_login.executable(tool):
        return cli_login.missing_text(tool), None
    try:
        run = await cli_login.start(user_id, tool, device=device)
    except (OSError, RuntimeError) as exc:
        return f"❌ {exc}", None
    label = cli_login.LABELS[tool]
    if device:
        asyncio.create_task(_announce_when_done(user_id, chat_id or user_id, run))
        text = (
            f"🔐 Sign in to {label} with a one-time code\n\n"
            f"1. Open the link and sign in.\n2. Enter this code: {run.device_code}\n\n"
            "Nothing to paste back: I'll tell you here when it's done. The code works for 15 minutes. "
            "If ChatGPT says device codes are off, turn on device code sign-in for Codex in ChatGPT's security settings."
        )
        return text, InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Open sign-in", url=run.url)]])
    text = (
        f"🔐 Sign in to {label}\n\n"
        "1. Open the link and sign in on your phone.\n"
        "2. If the page shows a code, copy it. If it tries to open a localhost address and fails, copy that whole address.\n"
        "3. Tap Paste the code or address and send it here. I hand it to "
        f"{'Claude Code' if tool == 'claude' else 'Codex'} on your PC, which signs itself in.\n\n"
        "A browser tab may also open on the PC; you can ignore it."
    )
    rows = [[InlineKeyboardButton("🌐 Open sign-in", url=run.url)]] + _paste_markup(tool)
    if tool == "codex":
        rows.append([InlineKeyboardButton("🔢 Use a one-time code instead", callback_data=f"{AIM_PREFIX}:sub:codex:device")])
    return text, InlineKeyboardMarkup(rows)


def begin_subscription_signin(
    message, user_id: int, tool: str, device: bool = False, chat_id: Optional[int] = None,
) -> "asyncio.Task":
    """Start the sign-in beside the bot's other work; its link can take most of a minute."""

    async def run() -> None:
        text, markup = await start_subscription_signin(user_id, tool, device=device, chat_id=chat_id)
        await message.reply_text(text, reply_markup=markup)

    return spawn_background_task(run())


_bot_for_announce = None


async def _announce_when_done(user_id: int, chat_id: int, run) -> None:
    """Tell the user how a one-time-code sign-in ended (nothing is pasted back)."""
    from pocket_desk_agent.integrations import cli_login

    ok, text = await cli_login.wait_done(user_id, 15 * 60, run=run)
    if run.cancelled and not ok:
        return  # a newer sign-in replaced this one
    if _bot_for_announce is not None:
        try:
            await _bot_for_announce.send_message(chat_id=chat_id, text=text if ok else f"{text}\nStart again from /aimodel.")
        except Exception as exc:
            logger.info("Could not announce the sign-in result: %s", exc)
    if not ok:
        await cli_login.cancel(user_id, run)


async def _signin_command(update: Update, context: ContextTypes.DEFAULT_TYPE, args: list[str]) -> None:
    """``/aimodel signin <claudecode|codex|openrouter> [code or address]``."""
    global _bot_for_announce
    _bot_for_announce = context.bot
    user_id = update.effective_user.id
    which = (args[0].lower() if args else "")
    which = {"claude": "claudecode", "chatgpt": "codex"}.get(which, which)
    pasted = " ".join(args[1:]).strip()
    if which == "openrouter":
        if not pasted:
            text, markup = await start_openrouter_signin(user_id)
            await update.message.reply_text(text, reply_markup=markup)
            return
        pending = _openrouter_pending.pop(user_id, None)
        await _delete(context, update)
        if not pending or time.time() - pending[1] > _SIGNIN_TTL:
            await update.message.reply_text("That sign-in has expired. Tap Sign in with OpenRouter again.")
            return
        key, error = await asyncio.to_thread(providers.openrouter_exchange, pasted, pending[0])
        if error:
            await update.message.reply_text(f"❌ {error}. Try the sign-in again.")
            return
        order = providers.save_provider("openrouter", api_key=key)
        await update.message.reply_text(f"✅ Signed in to OpenRouter and saved its key. Order: {', '.join(order)}")
        return
    if which in SUBSCRIPTION_TOOLS:
        tool = SUBSCRIPTION_TOOLS[which]
        if not pasted:
            begin_subscription_signin(update.message, user_id, tool, chat_id=update.effective_chat.id)
            return
        from pocket_desk_agent.integrations import cli_login

        await _delete(context, update)
        await update.message.reply_text("Handing it to the sign-in on your PC…")

        async def finish() -> str:
            return (await cli_login.finish(user_id, pasted))[1]

        reply_later(update.message, finish())
        return
    await update.message.reply_text("Sign in to: /aimodel signin claudecode, /aimodel signin codex or /aimodel signin openrouter")


def is_aimodel_callback(data: Optional[str]) -> bool:
    return bool(data) and data.startswith(AIM_PREFIX + ":")


async def handle_aimodel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    query = update.callback_query
    if not query or not is_aimodel_callback(query.data):
        return False
    parts = query.data.split(":")
    user_id = update.effective_user.id
    if parts[1] == "all":
        await query.edit_message_text(overview_text(), reply_markup=overview_markup())
        return True
    if parts[1] == "auto" and len(parts) == 3 and parts[2] in ("on", "off", "now"):
        await _auto(query.message, parts[2])
        if parts[2] != "now":
            await query.edit_message_text(overview_text(), reply_markup=overview_markup())
        return True
    if parts[1] == "gemini" and parts[2:] == ["first"]:
        order = _move_first("gemini")
        await query.edit_message_text(overview_text(), reply_markup=overview_markup())
        await query.message.reply_text(f"✅ Order now: {', '.join(order)}")
        return True
    if parts[1] == "sub" and len(parts) >= 3 and parts[2] in ("claude", "codex"):
        global _bot_for_announce
        _bot_for_announce = context.bot
        await query.message.reply_text("Starting the sign-in on your PC…")
        begin_subscription_signin(
            query.message, user_id, parts[2], device=parts[3:] == ["device"], chat_id=query.message.chat_id,
        )
        return True
    if parts[1] == "paste" and len(parts) == 3 and parts[2] in ("claude", "codex", "openrouter"):
        from pocket_desk_agent.handlers.menu import ask_for_input

        which = {"claude": "claudecode"}.get(parts[2], parts[2])
        await ask_for_input(context, query.message.chat_id, user_id, "aimodel",
                            "Paste the code or the whole address", prefix_args=("signin", which))
        return True
    provider = parts[1]
    if provider not in providers.ALL_PROVIDER_IDS:
        return True
    action = parts[2] if len(parts) > 2 else ""
    if provider == "gemini" and action in ("", "signin", "test"):
        if action == "test":
            reply_later(query.message, test_gemini())
            return True
        if action == "signin":
            await asyncio.to_thread(providers.use_google_sign_in)
            await query.message.reply_text("Gemini uses a Google sign-in again. Send /login to sign in. Your key stays saved on the PC.")
        await query.edit_message_text(gemini_text(), reply_markup=gemini_markup())
        return True
    if not action:
        await query.edit_message_text(provider_text(provider), reply_markup=provider_markup(provider))
    elif action == "models":
        text, markup = await _models_markup(user_id, provider)
        await query.message.reply_text(text, reply_markup=markup)
    elif action == "pick" and len(parts) == 4:
        try:
            model = _listed[(user_id, provider)][int(parts[3])]
        except (KeyError, IndexError, ValueError):
            await query.edit_message_text("This list is out of date. Open /aimodel again.")
            return True
        providers.set_model(provider, model)
        await query.edit_message_text(f"✅ {_label(provider)} will use {model}.")
    elif action == "key":
        from pocket_desk_agent.handlers.menu import ask_for_input

        await ask_for_input(context, query.message.chat_id, user_id, "aimodel",
                            f"Paste your {_label(provider)} API key (I delete your message after saving it)",
                            prefix_args=(provider,))
    elif action == "server":
        from pocket_desk_agent.handlers.menu import ask_for_input

        await ask_for_input(context, query.message.chat_id, user_id, "aimodel",
                            "Send the server and model, e.g. ollama qwen3.8:27b or http://192.168.1.20:1234/v1 gemma4:31b",
                            prefix_args=("local",))
    elif action == "signin" and provider == "openrouter":
        text, markup = await start_openrouter_signin(user_id)
        await query.message.reply_text(text, reply_markup=markup)
    elif action == "newest":
        await _set_model(query.message, provider, "auto")
    elif action == "test":
        await query.message.reply_text(await test_provider(provider))
    elif action == "first":
        order = _move_first(provider)
        await query.edit_message_text(f"✅ Order now: {', '.join(order)}", reply_markup=provider_markup(provider))
    elif action == "off":
        order = providers.remove_provider(provider)
        await query.edit_message_text(f"⏹ {providers.PROVIDERS[provider].label} is off. Order now: {', '.join(order)}")
    return True
