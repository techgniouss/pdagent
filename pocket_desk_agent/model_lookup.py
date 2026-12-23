"""Keeps each AI provider on the newest suitable model, without breaking the chat.

About once a day the bot asks every provider that is set up which models it
offers this key or sign-in. When there is a newer version of the kind of model
the bot already uses (Gemini Flash stays Flash, Claude Sonnet stays Sonnet), it
sends that model one small test request with the bot's own tools, and moves to it
only when the answer is good. Anything else (no answer, a slow one, a list that
makes no sense) leaves the current model in place.

* A model that the user picked is kept. Only when the provider has turned it off
  does the bot move to a current one, and it says so.
* A model that is gone always makes way for one that works, also when it was
  the bot's own default: first its own kind, then the default, then what the
  provider offers that comes closest (see ``_stand_ins``).
* A newer model that later refuses requests the older one accepts is dropped
  again, in the middle of the same message.
* Your own (local) models, Claude Code and Codex choose their models themselves.

What was found is kept by ``model_state``. Everything here blocks: call it off
the event loop.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import struct
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Optional

import requests

from pocket_desk_agent import model_state
from pocket_desk_agent.config import Config
from pocket_desk_agent.constants import AUTH_MODE_APIKEY, GEMINI_API_BASE_URL

logger = logging.getLogger(__name__)

LABELS = {
    "gemini": "Gemini", "nvidia": "NVIDIA", "openrouter": "OpenRouter", "openai": "OpenAI", "anthropic": "Claude",
}
SETTINGS: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_MODEL",),
    "nvidia": ("NVIDIA_MODEL", "NVIDIA_VISION_MODEL"),
    "openrouter": ("OPENROUTER_MODEL",),
    "openai": ("OPENAI_MODEL",),
    "anthropic": ("ANTHROPIC_MODEL",),
}
_DAY = 24 * 3600
_RETRY_AFTER = 6 * 3600  # after a list or a test that didn't get through
_FORGET_FAILED = 30 * _DAY
_LIST_TIMEOUT = 15
_MOST_TESTS = 3  # test requests per setting and look-up
_MOST_STAND_INS = 6  # the same, when the current model is gone
_LONGEST_SEARCH = 60  # seconds after which no further stand-in is tried: a message is waiting
_SOON = 5 * 60
_LOOP_SLEEP = 600
_START_DELAY = 45
# On OpenRouter each message costs money and the price is in the list: a newer
# version that costs more than this many times as much isn't taken by itself.
_MOST_EXPENSIVE = 2.0
_ENDING_SOON = 30 * _DAY

_recover_lock = threading.Lock()
_recover_again: dict[str, float] = {}  # when to look again for a stand-in
_notices: list[str] = []


@dataclass(frozen=True)
class Offer:
    """One model from a provider's list."""

    name: str
    pictures: Optional[bool] = None  # None: the list doesn't say
    tools: Optional[bool] = None
    price: Optional[float] = None
    ending: bool = False  # announced to be turned off soon, or closed to new users


# ── What the user is told ───────────────────────────────────────────────
def _tell(text: str) -> None:
    logger.info("[models] %s", text)
    if text not in _notices:
        _notices.append(text)


def take_notices() -> list[str]:
    """What changed since the last call, for the next message to the user."""
    taken, _notices[:] = list(_notices), []
    return taken


# ── The current choice ──────────────────────────────────────────────────
def _configured(setting: str) -> str:
    """The model in the config file (or environment), before any look-up."""
    return Config.CONFIGURED_MODELS.get(setting) or model_state.DEFAULTS[setting]


def _apply() -> None:
    """Use what was just saved, without a restart."""
    state = model_state.read()
    for setting in model_state.DEFAULTS:
        setattr(Config, setting, model_state.effective(setting, _configured(setting), Config.AI_AUTO_MODELS, state))


def _change(edit: Callable[[dict[str, Any]], None]) -> None:
    model_state.change(edit)
    _apply()


def is_automatic(setting: str) -> bool:
    return Config.AI_AUTO_MODELS and not model_state.is_picked(setting, _configured(setting))


def _setting_of(provider: str, model: str, pictures: bool = False) -> Optional[str]:
    names = [s for s in SETTINGS.get(provider, ()) if getattr(Config, s, "") == model]
    if pictures and "NVIDIA_VISION_MODEL" in names:
        return "NVIDIA_VISION_MODEL"  # one model can do both jobs, with a setting for each
    return names[0] if names else None


# ── What each provider offers ───────────────────────────────────────────
def _supported(item: dict[str, Any], name: str) -> Optional[bool]:
    """A yes or no from Claude's ``capabilities``."""
    entry = (item.get("capabilities") or {}).get(name)
    return entry.get("supported") if isinstance(entry, dict) and isinstance(entry.get("supported"), bool) else None


def _is_ending(value: Any) -> bool:
    """Whether a date like 2027-01-14 (or 2027-01-14T00:00:00Z) is less than a month away."""
    if not isinstance(value, str) or not value:
        return False
    try:
        return time.mktime(time.strptime(value[:10], "%Y-%m-%d")) < time.time() + _ENDING_SOON
    except (ValueError, OverflowError):
        return False


def _offer(provider: str, item: Any) -> Optional[Offer]:
    if not isinstance(item, dict):
        return None
    name = item.get("name") if provider == "gemini" else item.get("id")
    if not isinstance(name, str) or not name.strip():
        return None
    if provider == "gemini":
        if "generateContent" not in (item.get("supportedGenerationMethods") or []):
            return None
        return Offer(name.removeprefix("models/"))
    if provider == "anthropic":
        ending = item.get("lifecycle") in ("deprecated", "retired") or _is_ending(item.get("retires_at"))
        return Offer(name, pictures=_supported(item, "image_input"), ending=ending)
    if provider == "openrouter":
        shape = item.get("architecture") or {}
        tools = item.get("supported_parameters")
        try:
            price = item.get("pricing") or {}
            # A chat sends far more text than it gets back.
            cost = 3 * float(price["prompt"]) + float(price["completion"])
        except (KeyError, TypeError, ValueError):
            cost = None
        return Offer(
            name,
            pictures="image" in (shape.get("input_modalities") or []) if shape else None,
            tools="tools" in tools if isinstance(tools, list) else None,
            price=cost,
            ending=_is_ending(item.get("expiration_date")),
        )
    return Offer(name, ending=_is_ending(item.get("shutdown_date")))


def _get(url: str, headers: dict[str, str], params: Optional[dict[str, Any]] = None) -> tuple[Any, str]:
    try:
        answer = requests.get(url, headers=headers, params=params, timeout=(10, _LIST_TIMEOUT))
        if answer.status_code != 200:
            return None, f"HTTP {answer.status_code}"
        return answer.json(), ""
    except (requests.RequestException, ValueError) as exc:
        return None, type(exc).__name__


def _google_sign_in() -> Optional[tuple[str, Any]]:
    """(kind, sign-in) of the first allowed user who is signed in to Google."""
    from pocket_desk_agent.handlers._shared import auth_client

    for user_id in Config.AUTHORIZED_USER_IDS:
        if auth_client.has_credentials(user_id):
            mode = auth_client.get_auth_mode(user_id, fallback=Config.GEMINI_AUTH_MODE)
            return mode, auth_client._get_oauth_instance(user_id, auth_mode=mode)
    return None


def list_offers(provider: str) -> tuple[list[Offer], str]:
    """(the models this key or sign-in can use, why there are none)."""
    if provider == "gemini":
        if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
            if not Config.GOOGLE_API_KEY:
                return [], "no key"
            data, error = _get(
                f"{GEMINI_API_BASE_URL}/v1beta/models", {"x-goog-api-key": Config.GOOGLE_API_KEY}, {"pageSize": 1000})
            items = data.get("models") if isinstance(data, dict) else None
        else:
            # Google doesn't let its own apps' sign-ins be used for this.
            return [], "this sign-in has no list of models"
    else:
        from pocket_desk_agent.ai_providers import normalize_base_url, provider_headers, settings

        current = settings(provider)
        if not current["api_key"]:
            return [], "no key"
        data, error = _get(
            f"{normalize_base_url(current['base_url'])}/models",
            provider_headers(provider, current["api_key"]),
            {"limit": 1000} if provider == "anthropic" else None,
        )
        items = data.get("data") if isinstance(data, dict) else None
    if error:
        return [], error
    if not isinstance(items, list):
        return [], "the list wasn't in the expected form"
    offers: dict[str, Offer] = {}
    for item in items[:5000]:
        try:
            offer = _offer(provider, item)
        except (AttributeError, TypeError):
            continue  # one odd entry doesn't spoil the rest
        if offer is not None:
            offers.setdefault(offer.name, offer)
    return list(offers.values()), "" if offers else "the list is empty"


# ── Trying a model before using it ──────────────────────────────────────
def _test_picture() -> bytes:
    """A plain 64x64 PNG; some models refuse smaller ones."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + b"\x30\x80\xd0" * 64 for _ in range(64))
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    )


_TEST_TEXT = "This is a connection test. Don't use any tool. Reply with the single word: ready"


def _ask(provider: str, setting: str, model: str) -> dict[str, Any]:
    """Send ``model`` one short request with what the bot needs from it."""
    from pocket_desk_agent import gemini_client as gc
    from pocket_desk_agent.handlers._shared import ai_router

    picture = base64.b64encode(_test_picture()).decode("ascii")
    if provider == "gemini":
        history = [{"role": "user", "parts": [
            {"text": _TEST_TEXT}, {"inlineData": {"mimeType": "image/png", "data": picture}}]}]
        mode, token, project = AUTH_MODE_APIKEY, "", ""
        if Config.GEMINI_AUTH_MODE != AUTH_MODE_APIKEY:
            login = _google_sign_in()
            if login is None or not login[1].ensure_valid_token():
                return {"error": "not signed in"}
            mode, token, project = login[0], login[1].access_token, login[1].project_id or ""
        wrapped, resolved = gc._build_wrapped_body_with_tools(project, model, history)
        return ai_router.gemini._call_api_raw(mode, token, project, wrapped, resolved)

    from pocket_desk_agent.ai_history import gemini_tools_to_openai

    content: Any = _TEST_TEXT
    if setting != "NVIDIA_MODEL":  # NVIDIA has a separate model for pictures
        content = [
            {"type": "text", "text": _TEST_TEXT},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{picture}"}},
        ]
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 2000,  # room for models that think first
        "temperature": 0.7,
        "top_p": 0.95,
    }
    if setting != "NVIDIA_VISION_MODEL":
        payload["tools"] = gemini_tools_to_openai(gc._get_api_tools()[0]["functionDeclarations"])
        payload["tool_choice"] = "auto"
    return ai_router.clients[provider]._request(payload)


def try_model(provider: str, setting: str, model: str) -> Optional[bool]:
    """True: it answers. False: it refuses the bot's requests. None: can't tell now."""
    try:
        data = _ask(provider, setting, model)
    except Exception as exc:
        logger.warning("[models] testing %s failed: %s", model, exc)
        return None
    error = data.get("error")
    if error:
        refused = not data.get("rate_limited") and _status(error) in (400, 403, 404, 410, 422)
        logger.info("[models] %s isn't usable%s: %s", model, "" if refused else " right now", str(error)[:200])
        return False if refused else None
    if provider == "gemini":
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return any(part.get("functionCall") or (part.get("text") or "").strip() for part in parts)
    from pocket_desk_agent.ai_history import message_text

    message = (data.get("choices") or [{}])[0].get("message") or {}
    return bool(message.get("tool_calls") or message_text(message.get("content")).strip())


def _status(error: Any) -> int:
    text = str(error or "")
    return int(text[5:8]) if text.startswith("HTTP ") and text[5:8].isdigit() else 0


def _suitable(setting: str, offers: list[Offer], like: str, state: dict[str, Any]) -> list[Offer]:
    """Released models of the same kind as ``like``, newest first."""
    kind = model_state.family(like)
    if kind is None:
        return []
    now = time.time()
    found = [
        offer for offer in offers
        if (other := model_state.family(offer.name)) is not None and other[0] == kind[0]
        and not offer.ending and offer.tools is not False
        and not (offer.pictures is False and setting != "NVIDIA_MODEL")
        and now - float(state["failed"].get(offer.name) or 0) > _FORGET_FAILED
    ]
    return sorted(found, key=lambda offer: model_state.family(offer.name)[1], reverse=True)


# Models that do something else than chat, by the words in their names.
NOT_FOR_CHAT = (
    "embed", "rerank", "guard", "safety", "reward", "retriev", "parse", "clip", "ocr", "asr", "tts", "speech",
    "voice", "audio", "realtime", "live", "transcri", "translate", "whisper", "image", "imagen", "banana", "video",
    "veo", "sora", "dall", "music", "lyria", "moderation", "search", "research", "detector", "topic-control", "bge-",
    "deplot", "calibration", "pii", "gliner", "starcoder", "cosmos", "robotics", "computer-use", "decision", "aqa",
)
_DEAR_WORDS = frozenset({"pro", "opus", "fable", "mythos", "ultra", "max", "large"})
_SMALL_WORDS = frozenset({"flash", "lite", "luna", "mini", "nano", "small", "haiku", "sonnet"})
# OpenRouter lists prices. This is about twice what the bot's default costs
# there, in dollars per token, three parts question to one part answer.
_FAIR_PRICE = 7e-6


def _words(name: str) -> set[str]:
    return {word for word in re.split(r"[^a-z]+", name.lower()) if len(word) > 1}


def _version(name: str) -> tuple[int, ...]:
    found = re.search(r"(?<![a-z0-9])(\d{1,2})(?:\.(\d{1,2}))?(?![0-9bB])", name)
    return tuple(int(part or 0) for part in found.groups()) if found else (0, 0)


def _stand_ins(provider: str, setting: str, offers: list[Offer], gone: str, state: dict[str, Any]) -> list[str]:
    """What to try in place of ``gone``, the best match first.

    Its own kind and the bot's default come first. After those, any chat model
    of the provider's list, the ones named most like the two before the rest:
    a default can be turned off too, and then nothing of its kind may be left.
    Where each message is paid for, only models from the cheaper ranges count.
    """
    default = model_state.DEFAULTS[setting]
    names = [offer.name for like in (gone, default) for offer in _suitable(setting, offers, like, state)]
    names.append(default)
    names += [getattr(Config, other) for other in SETTINGS[provider] if other != setting]
    alike = _words(gone) | _words(default)
    rest = []
    for offer in offers:
        words = _words(offer.name)
        if (
            any(word in offer.name.lower() for word in NOT_FOR_CHAT)
            or offer.tools is False or (offer.pictures is False and setting != "NVIDIA_MODEL")
            or time.time() - float(state["failed"].get(offer.name) or 0) <= _FORGET_FAILED
        ):
            continue
        if provider == "openrouter":
            if offer.price is None or not 0 <= offer.price <= _FAIR_PRICE:
                continue
        elif _may_cost_more(provider) and (words & _DEAR_WORDS or not words & _SMALL_WORDS):
            continue
        rest.append((
            offer.ending, bool(words & model_state.NOT_RELEASED), -len(words & alike), bool(words & _DEAR_WORDS),
            tuple(-part for part in _version(offer.name)), offer.name,
        ))
    names += [entry[-1] for entry in sorted(rest)]
    return [name for name in dict.fromkeys(names) if name and name != gone]


# ── The daily look ──────────────────────────────────────────────────────
def is_set_up(provider: str) -> bool:
    if provider == "gemini":
        if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
            return bool(Config.GOOGLE_API_KEY)
        from pocket_desk_agent.handlers._shared import auth_client

        return any(auth_client.has_credentials(user_id) for user_id in Config.AUTHORIZED_USER_IDS)
    from pocket_desk_agent.ai_providers import provider_configured

    return provider_configured(provider)


def _limited_now(provider: str) -> bool:
    """Whether the provider just said "too many requests": then leave it alone."""
    if provider != "nvidia":
        return False
    from pocket_desk_agent.handlers._shared import ai_router

    client = ai_router.clients.get(provider)
    limiter = getattr(client, "limiter", None)
    return limiter is not None and limiter.paused_for(client._limit_key()) > 0


def look(provider: str) -> bool:
    """Look for newer models at one provider. False when it should be tried again soon."""
    if _limited_now(provider):
        return False
    offers, error = list_offers(provider)
    if error:
        logger.info("[models] no list from %s (%s); keeping the current model", LABELS[provider], error)
        return False
    complete = True
    for setting in SETTINGS[provider]:
        if is_automatic(setting):
            complete = _look_for(provider, setting, offers) and complete
        _replace_if_gone(provider, setting, offers)
    return complete


def _replace_if_gone(provider: str, setting: str, offers: list[Offer]) -> None:
    """Find out that a model was turned off before a message runs into it."""
    current = getattr(Config, setting)
    if any(offer.name == current for offer in offers):
        return
    try:
        error = _ask(provider, setting, current).get("error")
    except Exception as exc:
        logger.info("[models] could not check %s: %s", current, exc)
        return
    if is_gone(error):
        find_replacement(provider, setting, current, offers)


def _look_for(provider: str, setting: str, offers: list[Offer]) -> bool:
    current = getattr(Config, setting)
    default = model_state.DEFAULTS[setting]
    price = next((offer.price for offer in offers if offer.name == current), None)
    tests = 0
    for offer in _suitable(setting, offers, default, model_state.read()):
        if not model_state.newer(offer.name, default) or (
            offer.name == current or model_state.newer(current, offer.name)
        ):
            break  # the rest of the list is older than what is used now
        if price and offer.price is not None and offer.price > price * _MOST_EXPENSIVE:
            logger.info("[models] %s costs over %.0f times as much as %s; not taken", offer.name, _MOST_EXPENSIVE, current)
            continue
        if tests == _MOST_TESTS:
            break
        tests += 1
        works = try_model(provider, setting, offer.name)
        if works is None:
            return False
        if not works:
            _change(lambda state, name=offer.name: state["failed"].update({name: time.time()}))
            continue
        _change(lambda state, name=offer.name: state["latest"].update({setting: name}))
        cost = " On a paid plan it can cost more." if _may_cost_more(provider) else ""
        what = "looks at pictures with" if setting == "NVIDIA_VISION_MODEL" else "uses"
        _tell(
            f"🔄 {LABELS[provider]} now {what} {offer.name}, the newest of its kind (it was {current}). "
            f"I tested it first.{cost} To go back: /aimodel {provider} model {current}"
            if setting != "NVIDIA_VISION_MODEL" else
            f"🔄 {LABELS[provider]} now {what} {offer.name}, the newest of its kind (it was {current}). I tested it first."
        )
        break
    return True


def _may_cost_more(provider: str) -> bool:
    """Whether messages are paid for one by one, at a price the list doesn't give."""
    if provider == "gemini":
        return Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY
    return provider in ("openai", "anthropic")


def look_at_all(force: bool = False) -> None:
    """Look at every provider that is set up and due."""
    if not Config.AI_AUTO_MODELS:
        return
    for provider in SETTINGS:
        now = time.time()
        due = float(model_state.read()["due"].get(provider) or 0)
        # A time too far ahead was written with a wrong clock.
        if not force and now < due < now + 2 * _DAY:
            continue
        try:
            if not is_set_up(provider):
                continue
            done = look(provider)
        except Exception:
            logger.exception("[models] the look at %s failed", provider)
            done = False
        model_state.change(lambda state: state["due"].update({provider: time.time() + (_DAY if done else _RETRY_AFTER)}))


async def model_lookup_loop(tell: Callable[[str], Any]) -> None:
    """Runs beside the bot. ``tell`` sends one message to the bot's users."""
    await asyncio.sleep(_START_DELAY)
    while True:
        try:
            await asyncio.to_thread(look_at_all)
            for text in take_notices():
                await tell(text)
        except Exception:
            logger.exception("[models] the look-up failed; trying again later")
        await asyncio.sleep(_LOOP_SLEEP)


# ── When a model stops working in the middle of a chat ──────────────────
_GONE_WORDS = (
    "model_not_found", "does not exist", "not found", "no longer available", "decommissioned", "deprecated",
    "retired", "end of life", "not a valid model", "do not have access", "does not have access",
)


def is_gone(error: Any) -> bool:
    """Whether a provider's error says that it doesn't offer this model (any more)."""
    status = _status(error)
    text = str(error).lower()
    if status in (404, 410):
        # OpenRouter says 404 too when it's the picture that no model takes.
        return "image input" not in text and "support tool use" not in text
    return status in (400, 403) and "model" in text and any(word in text for word in _GONE_WORDS)


def _previous(setting: str, model: str) -> Optional[str]:
    """What was used before the bot moved to ``model`` by itself, or None if it didn't."""
    state = model_state.read()
    if state["latest"].get(setting) != model:
        return None
    before = model_state.effective(setting, _configured(setting), auto=False, state=state)
    return before if before != model else None


def model_before(setting: str, model: str, error: Any) -> Optional[str]:
    """The model to try once more after ``model`` refused a request, if the bot moved to it by itself."""
    return _previous(setting, model) if _status(error) in (400, 403, 404, 410, 422) else None


def drop_newer(provider: str, setting: str, model: str, before: str) -> None:
    """Go back from ``model`` to ``before``, and leave ``model`` alone for a month."""
    def drop(state: dict[str, Any]) -> None:
        state["latest"].pop(setting, None)
        state["failed"][model] = time.time()

    _change(drop)
    _tell(f"↩️ {LABELS[provider]}'s newer model {model} refused a request, so I went back to {before}.")


def step_back(
    provider: str, model: str, error: Any, ask: Callable[[str], dict[str, Any]], pictures: bool = False,
) -> Optional[dict[str, Any]]:
    """The answer from another model after ``model`` refused a request, or None.

    ``ask`` sends the same request to the model it is given. A newer model the
    bot moved to by itself is dropped when the one before it answers. For a
    model that is gone, a current one is looked up. When the other model fails
    too, the request was the problem, and nothing changes.
    """
    setting = _setting_of(provider, model, pictures)
    if setting is None:
        return None
    before = model_before(setting, model, error)
    if before is not None:
        answer = ask(before)
        if not answer.get("error"):
            drop_newer(provider, setting, model, before)
            return answer
        if not is_gone(answer["error"]):
            return None
    if not is_gone(error):
        return None
    replacement = find_replacement(provider, setting, model)
    return ask(replacement) if replacement else None


def find_replacement(
    provider: str, setting: str, model: str, offers: Optional[list[Offer]] = None,
) -> Optional[str]:
    """A current model that answers, in place of one the provider turned off."""
    with _recover_lock:  # two messages at once must not both look
        current = getattr(Config, setting)
        if current != model:
            return current
        key = f"{provider}:{setting}:{model}"
        if time.monotonic() < _recover_again.get(key, 0):
            return None
        if offers is None:
            offers, error = list_offers(provider)
            if error:
                logger.info("[models] %s is gone and %s gave no list (%s)", model, LABELS[provider], error)
        unsure = not offers
        deadline = time.monotonic() + _LONGEST_SEARCH
        for name in _stand_ins(provider, setting, offers, model, model_state.read())[:_MOST_STAND_INS]:
            works = try_model(provider, setting, name)
            if works:
                note_replaced(provider, setting, model, name)
                return name
            unsure = unsure or works is None
            if time.monotonic() > deadline or _limited_now(provider):
                unsure = True
                break
        # A provider that was only busy gets another chance soon.
        _recover_again[key] = time.monotonic() + (_SOON if unsure else 3600)
        return None


def note_replaced(provider: str, setting: str, old: str, new: str) -> None:
    """Remember that ``new`` stands in for ``old``, and tell the user once."""
    configured = _configured(setting)

    def edit(state: dict[str, Any]) -> None:
        if state["latest"].get(setting) == old:
            state["latest"].pop(setting)
        state["replaced"][setting] = {"old": configured, "new": new}
        state["failed"][old] = time.time()

    picked = model_state.is_picked(setting, configured)
    _change(edit)
    _tell(
        f"🔄 {LABELS[provider]} no longer offers {old}{', the model you picked,' if picked else ''} to this account, "
        f"so I use {new} now. Change it with /aimodel {provider}."
    )
