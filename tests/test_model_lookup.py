"""Moving to a provider's newest suitable model without breaking the chat."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from pocket_desk_agent import ai_providers, model_lookup, model_state
from pocket_desk_agent.app_paths import app_path
from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers._shared import ai_router, gemini_client

OK = {"choices": [{"message": {"content": "ready"}, "finish_reason": "stop"}]}
GONE = {"error": "HTTP 404: model not found"}


@pytest.fixture
def bot(monkeypatch, tmp_path):
    """OpenAI set up with a key; ``lists`` and ``answers`` play the provider."""
    from pocket_desk_agent import configure

    # What a test saves stays in the test.
    for name in ("PDAGENT_OPENAI_MODEL", "PDAGENT_OPENAI_API_KEY", "GEMINI_MODEL", "AI_AUTO_MODELS", "AI_PROVIDER_ORDER"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(configure, "config_path", lambda *a, **k: tmp_path / "config")
    monkeypatch.setattr(configure, "credentials_path", lambda *a, **k: tmp_path / "credentials")
    monkeypatch.setattr(Config, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(Config, "AI_AUTO_MODELS", True)
    monkeypatch.setattr(Config, "CONFIGURED_MODELS", dict(model_state.DEFAULTS))
    for setting, default in model_state.DEFAULTS.items():
        monkeypatch.setattr(Config, setting, default)
    world = SimpleNamespace(lists={}, answers={}, asked=[])

    def get(url, headers, params=None):
        for part, answer in world.lists.items():
            if part in url:
                return answer if isinstance(answer, tuple) else (answer, "")
        return None, "Timeout"

    def request(self, payload):
        world.asked.append(payload["model"])
        return world.answers.get(payload["model"], GONE)

    monkeypatch.setattr(model_lookup, "_get", get)
    for client in ("openai", "openrouter", "nvidia", "anthropic"):
        monkeypatch.setattr(type(ai_router.clients[client]), "_request", request)
    return world


def _names(*names):
    return {"data": [{"id": name, "shutdown_date": None} for name in names]}


# ── Which model is the newest suitable one ────────────────────────────────
@pytest.mark.parametrize("name, than, is_newer", [
    ("gemini-3.8-flash", "gemini-2.5-flash", True),
    ("gemini-4-flash", "gemini-3.8-flash", True),
    ("claude-sonnet-6", "claude-sonnet-5-6", True),
    ("gpt-6.1-luna", "gpt-6-luna", True),
    ("nvidia/nemotron-3.5-super-150b-a12b", "nvidia/nemotron-3-super-120b-a12b", True),
    ("gemini-2.5-flash", "gemini-2.5-flash", False),
    # Another kind, price or purpose
    ("gemini-3.8-flash-lite", "gemini-2.5-flash", False),
    ("gemini-4-pro", "gemini-2.5-flash", False),
    ("gemini-3.8-flash-image", "gemini-2.5-flash", False),
    ("claude-opus-6", "claude-sonnet-5-6", False),
    ("gpt-6.3-astra", "gpt-6-luna", False),
    ("nvidia/nemotron-4-super-vl-120b-a12b", "nvidia/nemotron-3-super-120b-a12b", False),
    # Not a plain released name
    ("gemini-4-flash-preview", "gemini-2.5-flash", False),
    ("gemini-flash-latest", "gemini-2.5-flash", False),
    ("gpt-7-luna-2027-01-05", "gpt-6-luna", False),
    ("google/gemini-3.8-flash:free", "google/gemini-2.5-flash", False),
    ("", "gpt-6-luna", False),
])
def test_only_a_later_version_of_the_same_kind_counts(name, than, is_newer) -> None:
    assert model_state.newer(name, than) is is_newer


# ── The daily look ────────────────────────────────────────────────────────
def test_a_newly_released_model_is_tested_and_used(bot) -> None:
    bot.lists["openai"] = _names("gpt-6-luna", "gpt-6.1-luna", "gpt-6.2-luna", "gpt-6.3-astra", "gpt-6.2-luna-preview")
    bot.answers = {"gpt-6.2-luna": OK, "gpt-6.1-luna": OK}
    assert model_lookup.look("openai") is True
    assert Config.OPENAI_MODEL == "gpt-6.2-luna" and bot.asked == ["gpt-6.2-luna"]
    news = model_lookup.take_notices()
    assert len(news) == 1 and "gpt-6.2-luna" in news[0] and "/aimodel openai model gpt-6-luna" in news[0]
    # It stays after a restart, and isn't tested or told again.
    Config.load()
    assert Config.OPENAI_MODEL == "gpt-6.2-luna"
    Config.OPENAI_API_KEY = "sk-test"
    assert model_lookup.look("openai") is True
    assert bot.asked == ["gpt-6.2-luna"] and model_lookup.take_notices() == []


def test_the_test_request_has_what_the_bot_needs(bot, monkeypatch) -> None:
    seen = []
    for client in ("openai", "nvidia"):
        monkeypatch.setattr(
            type(ai_router.clients[client]), "_request", lambda self, payload: seen.append(payload) or OK)
    assert model_lookup.try_model("openai", "OPENAI_MODEL", "gpt-7-luna") is True
    assert seen[0]["tools"] and "image_url" in json.dumps(seen[0]["messages"])
    model_lookup.try_model("nvidia", "NVIDIA_MODEL", "nvidia/nemotron-4-super-1b")
    assert seen[1]["tools"] and "image_url" not in json.dumps(seen[1]["messages"])


def test_a_model_that_refuses_the_test_is_not_used_nor_asked_again(bot) -> None:
    bot.lists["openai"] = _names("gpt-7-luna", "gpt-6.1-luna")
    bot.answers = {"gpt-7-luna": {"error": "HTTP 400: tools aren't supported"}, "gpt-6.1-luna": OK}
    assert model_lookup.look("openai") is True
    assert Config.OPENAI_MODEL == "gpt-6.1-luna"
    model_lookup.look("openai")
    assert bot.asked == ["gpt-7-luna", "gpt-6.1-luna"]


@pytest.mark.parametrize("answer", [
    {"error": "limit", "rate_limited": True}, {"error": "HTTP 503: busy"}, {"error": "read timed out"},
])
def test_a_test_that_did_not_get_through_changes_nothing_and_is_repeated(bot, answer) -> None:
    bot.lists["openai"] = _names("gpt-7-luna")
    bot.answers = {"gpt-7-luna": answer}
    assert model_lookup.look("openai") is False
    assert Config.OPENAI_MODEL == "gpt-6-luna" and model_lookup.take_notices() == []
    bot.answers = {"gpt-7-luna": OK}
    assert model_lookup.look("openai") is True and Config.OPENAI_MODEL == "gpt-7-luna"


@pytest.mark.parametrize("answer", [
    (None, "Timeout"), (None, "HTTP 500"), {}, [], "text", {"data": None}, {"data": []}, {"data": "x"},
    {"data": [None, 5, "gpt-9-luna", {"id": None}, {"id": 7}, {"name": "gpt-9-luna"}]},
    {"error": {"message": "no"}},
])
def test_a_failed_or_odd_list_keeps_the_current_model(bot, answer) -> None:
    bot.lists["openai"] = answer
    model_lookup.look("openai")
    assert Config.OPENAI_MODEL == "gpt-6-luna" and bot.asked == [] and model_lookup.take_notices() == []


def test_an_odd_entry_does_not_hide_the_good_ones(bot) -> None:
    bot.lists["openai"] = {"data": [None, {"id": 7}, {"id": "gpt-6.5-luna", "shutdown_date": "soon"}]}
    bot.answers = {"gpt-6.5-luna": OK}
    model_lookup.look("openai")
    assert Config.OPENAI_MODEL == "gpt-6.5-luna"


def test_a_model_about_to_be_turned_off_is_not_taken(bot) -> None:
    bot.lists["openai"] = {"data": [{"id": "gpt-6.5-luna", "shutdown_date": time.strftime("%Y-%m-%d")}]}
    model_lookup.look("openai")
    assert bot.asked == []


def test_a_model_the_user_picked_is_kept(bot) -> None:
    bot.lists["openai"] = _names("gpt-7-luna", "gpt-7-sol")
    bot.answers = {"gpt-7-luna": OK, "gpt-7-sol": OK}
    for picked in ("gpt-6-sol", "gpt-6-luna"):  # the second is also the bot's own default
        assert ai_providers.set_model("openai", picked) == picked
        Config.OPENAI_API_KEY = "sk-test"
        assert model_lookup.look("openai") is True
        assert Config.OPENAI_MODEL == picked and bot.asked == []
    ai_providers.set_model("openai", None)
    Config.OPENAI_API_KEY = "sk-test"
    model_lookup.look("openai")
    assert Config.OPENAI_MODEL == "gpt-7-luna"


def test_turning_it_off_brings_the_configured_model_back(bot) -> None:
    bot.lists["openai"] = _names("gpt-7-luna")
    bot.answers = {"gpt-7-luna": OK}
    model_lookup.look("openai")
    ai_providers.set_auto_models(False)
    assert Config.OPENAI_MODEL == "gpt-6-luna"
    ai_providers.set_auto_models(True)
    assert Config.OPENAI_MODEL == "gpt-7-luna"


def test_openrouter_does_not_jump_to_a_much_dearer_version(bot, monkeypatch) -> None:
    monkeypatch.setattr(Config, "OPENROUTER_API_KEY", "sk-or-test")

    def entry(name, prompt, completion, tools=True):
        return {
            "id": name, "pricing": {"prompt": prompt, "completion": completion},
            "supported_parameters": ["tools"] if tools else [], "architecture": {"input_modalities": ["text", "image"]},
        }

    bot.lists["openrouter"] = {"data": [
        entry("google/gemini-2.5-flash", "0.0000003", "0.0000025"),
        entry("google/gemini-3.8-flash", "0.0000015", "0.0000075"),
        entry("google/gemini-3.6-flash", "0.0000005", "0.000003"),
        entry("google/gemini-3.7-flash", "0.0000005", "0.000003", tools=False),
    ]}
    bot.answers = {"google/gemini-3.8-flash": OK, "google/gemini-3.6-flash": OK, "google/gemini-3.7-flash": OK}
    model_lookup.look("openrouter")
    assert Config.OPENROUTER_MODEL == "google/gemini-3.6-flash"


def test_claude_moves_within_sonnet_and_skips_models_on_their_way_out(bot, monkeypatch) -> None:
    monkeypatch.setattr(Config, "ANTHROPIC_API_KEY", "sk-ant-test")
    bot.lists["anthropic"] = {"data": [
        {"id": "claude-opus-7", "lifecycle": "active"},
        {"id": "claude-sonnet-7", "lifecycle": "deprecated"},
        {"id": "claude-sonnet-6-5", "capabilities": {"image_input": {"supported": False}}},
        {"id": "claude-sonnet-6", "lifecycle": "active", "capabilities": {"image_input": {"supported": True}}},
    ]}
    bot.answers = {"claude-sonnet-6": OK}
    model_lookup.look("anthropic")
    assert Config.ANTHROPIC_MODEL == "claude-sonnet-6" and bot.asked == ["claude-sonnet-6"]


def test_nvidia_moves_both_its_models_and_is_left_alone_at_its_limit(bot, monkeypatch) -> None:
    monkeypatch.setattr(Config, "NVIDIA_API_KEY", "nvapi-test")
    chat, vision = "nvidia/nemotron-4-super-120b-a12b", "nvidia/nemotron-4-super-vl-120b-a12b"
    bot.lists["nvidia"] = _names(chat, vision, "nvidia/nemotron-4-nano-9b", "meta/llama-9-70b")
    bot.answers = {chat: OK, vision: OK}
    client = ai_router.clients["nvidia"]
    client.limiter.note_limited(client._limit_key(), 60)
    assert model_lookup.look("nvidia") is False and bot.asked == []
    client.limiter.clear_pause(client._limit_key())
    assert model_lookup.look("nvidia") is True
    assert (Config.NVIDIA_MODEL, Config.NVIDIA_VISION_MODEL) == (chat, vision)


def test_an_update_with_a_newer_default_wins_over_an_older_find(bot, monkeypatch) -> None:
    model_state.change(lambda state: state["latest"].update({"OPENAI_MODEL": "gpt-6.1-luna"}))
    assert model_state.effective("OPENAI_MODEL", "gpt-6-luna") == "gpt-6.1-luna"
    monkeypatch.setitem(model_state.DEFAULTS, "OPENAI_MODEL", "gpt-6.4-luna")
    assert model_state.effective("OPENAI_MODEL", "gpt-6.4-luna") == "gpt-6.4-luna"


def test_each_provider_is_asked_once_a_day(bot, monkeypatch) -> None:
    looked = []
    monkeypatch.setattr(model_lookup, "is_set_up", lambda provider: provider in ("openai", "nvidia"))
    monkeypatch.setattr(model_lookup, "look", lambda provider: looked.append(provider) or provider == "openai")
    model_lookup.look_at_all()
    model_lookup.look_at_all()
    assert looked == ["nvidia", "openai"]
    due = model_state.read()["due"]
    assert due["openai"] - time.time() > 23 * 3600 and due["nvidia"] - time.time() < 7 * 3600
    model_lookup.look_at_all(force=True)
    assert looked == ["nvidia", "openai"] * 2


def test_a_broken_file_of_choices_is_set_aside(bot) -> None:
    app_path("models.json").parent.mkdir(parents=True, exist_ok=True)
    app_path("models.json").write_text("{broken", encoding="utf-8")
    Config.load()
    assert Config.OPENAI_MODEL == "gpt-6-luna"
    app_path("models.json").write_text('{"latest": [1], "picked": "x"}', encoding="utf-8")
    Config.load()
    assert Config.OPENAI_MODEL == "gpt-6-luna"


# ── In the middle of a chat ───────────────────────────────────────────────
def _say(client):
    return client._call_raw({"model": client._model(), "messages": []})


def test_a_retired_model_is_replaced_in_the_same_message(bot) -> None:
    bot.lists["openai"] = _names("gpt-7-luna", "gpt-6.5-luna")
    bot.answers = {"gpt-7-luna": OK, "gpt-6-luna": {"error": "HTTP 404: The model `gpt-6-luna` does not exist"}}
    client = ai_router.clients["openai"]
    assert _say(client) == OK
    assert Config.OPENAI_MODEL == "gpt-7-luna"
    news = model_lookup.take_notices()
    assert len(news) == 1 and "gpt-6-luna" in news[0] and "you picked" not in news[0]
    Config.load()
    assert Config.OPENAI_MODEL == "gpt-7-luna"


def test_a_picked_model_that_was_turned_off_is_replaced_by_its_own_kind(bot) -> None:
    ai_providers.set_model("openai", "gpt-6-sol")
    Config.OPENAI_API_KEY = "sk-test"
    bot.lists["openai"] = _names("gpt-7-luna", "gpt-6.2-sol", "gpt-6.1-sol")
    bot.answers = {"gpt-6.2-sol": OK, "gpt-7-luna": OK}
    assert _say(ai_router.clients["openai"]) == OK
    assert Config.OPENAI_MODEL == "gpt-6.2-sol" and "the model you picked" in model_lookup.take_notices()[0]


def test_a_retired_model_with_no_list_falls_back_to_the_default(bot) -> None:
    ai_providers.set_model("openai", "gpt-4o")
    Config.OPENAI_API_KEY = "sk-test"
    bot.answers = {"gpt-6-luna": OK}
    assert _say(ai_router.clients["openai"]) == OK
    assert Config.OPENAI_MODEL == "gpt-6-luna"


def test_nothing_changes_when_no_replacement_answers(bot) -> None:
    client = ai_router.clients["openai"]
    assert _say(client) == GONE and Config.OPENAI_MODEL == "gpt-6-luna"
    before = len(bot.asked)
    assert _say(client) == GONE
    assert len(bot.asked) == before + 1  # no new search with every message


def test_a_newer_model_that_refuses_a_real_message_is_dropped(bot) -> None:
    bot.lists["openai"] = _names("gpt-7-luna")
    bot.answers = {"gpt-7-luna": OK}
    model_lookup.look("openai")
    model_lookup.take_notices()
    bot.answers = {"gpt-7-luna": {"error": "HTTP 400: this tool shape isn't supported"}, "gpt-6-luna": OK}
    assert _say(ai_router.clients["openai"]) == OK
    assert Config.OPENAI_MODEL == "gpt-6-luna" and "went back to gpt-6-luna" in model_lookup.take_notices()[0]
    bot.answers["gpt-7-luna"] = OK
    model_lookup.look("openai")
    assert Config.OPENAI_MODEL == "gpt-6-luna"  # not tried again straight away


def test_a_bad_message_does_not_blame_the_newer_model(bot) -> None:
    bot.lists["openai"] = _names("gpt-7-luna")
    bot.answers = {"gpt-7-luna": OK}
    model_lookup.look("openai")
    model_lookup.take_notices()
    bad = {"error": "HTTP 400: the conversation is too long"}
    bot.answers = {"gpt-7-luna": bad, "gpt-6-luna": bad}
    assert _say(ai_router.clients["openai"]) == bad
    assert Config.OPENAI_MODEL == "gpt-7-luna" and model_lookup.take_notices() == []


@pytest.mark.parametrize("error, gone", [
    ("HTTP 410: Gone", True), ("HTTP 404: model not found", True),
    ("HTTP 400: google/x is not a valid model ID", True), ("HTTP 403: You do not have access to this model", True),
    ("HTTP 404: No endpoints found that support image input", False), ("HTTP 401: bad key", False),
    ("HTTP 400: max_tokens is too large", False), ("HTTP 500: model not found", False), ("timed out", False),
])
def test_when_a_model_counts_as_gone(error, gone) -> None:
    assert model_lookup.is_gone(error) is gone


# ── Gemini ────────────────────────────────────────────────────────────────
@pytest.fixture
def gemini(bot, monkeypatch):
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "apikey")
    monkeypatch.setattr(Config, "GOOGLE_API_KEY", "key")
    monkeypatch.setattr(gemini_client, "_fixed_model", None, raising=False)
    monkeypatch.setattr(gemini_client, "_auth_mode", "apikey")
    monkeypatch.setattr(gemini_client, "_working_model_cache", {})
    good = {"candidates": [{"content": {"parts": [{"text": "ready"}]}}]}
    replies = {"good": good}

    def call(mode, token, project, wrapped, resolved):
        bot.asked.append(resolved.actual_model)
        return replies.get(resolved.actual_model, GONE)

    monkeypatch.setattr(gemini_client, "_call_api_raw", call)
    return SimpleNamespace(bot=bot, replies=replies, good=good)


def _gemini_list(*names):
    return {"models": [{"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]} for n in names]}


class Files:
    def get_current_dir(self, user_id):
        return "C:/"


def _chat():
    return asyncio.run(ai_router.ask(1, "hi", Files()))


def test_gemini_moves_to_the_newest_flash(gemini, monkeypatch) -> None:
    gemini.bot.lists["googleapis"] = _gemini_list(
        "gemini-3.8-flash", "gemini-4-argon", "gemini-3.9-flash-preview", "gemini-3.5-flash-lite", "gemini-3.6-flash")
    gemini.replies["gemini-3.8-flash"] = gemini.good
    model_lookup.look("gemini")
    assert Config.GEMINI_MODEL == gemini_client.model == "gemini-3.8-flash"
    monkeypatch.setattr(Config, "AI_PROVIDER_ORDER", ["gemini"])
    note, result = _chat()
    assert result.text == "ready" and "gemini-3.8-flash" in note  # told with the next answer
    assert _chat()[0] == ""


def test_gemini_closed_to_this_account_is_replaced_and_told(gemini, monkeypatch) -> None:
    monkeypatch.setattr(Config, "AI_PROVIDER_ORDER", ["gemini"])
    gemini.replies["gemini-3.8-flash"] = gemini.good
    note, result = _chat()
    assert result.text == "ready" and "no longer offers gemini-2.5-flash" in note
    assert Config.GEMINI_MODEL == "gemini-3.8-flash"
    gemini.bot.asked.clear()
    assert _chat()[0] == "" and gemini.bot.asked == ["gemini-3.8-flash"]


def test_gemini_goes_back_when_the_newer_model_refuses(gemini, monkeypatch) -> None:
    monkeypatch.setattr(Config, "AI_PROVIDER_ORDER", ["gemini"])
    model_lookup._change(lambda state: state["latest"].update({"GEMINI_MODEL": "gemini-3.8-flash"}))
    gemini.replies.update({"gemini-3.8-flash": {"error": "HTTP 400: bad schema"}, "gemini-2.5-flash": gemini.good})
    note, result = _chat()
    assert result.text == "ready" and "went back to gemini-2.5-flash" in note and Config.GEMINI_MODEL == "gemini-2.5-flash"


def test_an_antigravity_sign_in_is_asked_for_its_models(gemini, monkeypatch) -> None:
    login = SimpleNamespace(ensure_valid_token=lambda: True, access_token="t", project_id="p")
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "antigravity")
    monkeypatch.setattr(model_lookup, "_google_sign_in", lambda: ("antigravity", login))
    gemini.replies["gemini-3.8-flash"] = gemini.good
    sent = []

    def post(url, **kwargs):
        sent.append((url, kwargs["json"]))
        return SimpleNamespace(status_code=200, json=lambda: {"models": {"gemini-3.8-flash": {}, "claude-sonnet-5": {}}})

    monkeypatch.setattr(model_lookup.requests, "post", post)
    assert model_lookup.look("gemini") is True
    assert Config.GEMINI_MODEL == "gemini-3.8-flash" and sent[0][1] == {"project": "p"}
    monkeypatch.setattr(model_lookup, "_google_sign_in", lambda: ("gemini-cli", login))
    assert model_lookup.list_offers("gemini")[0] == []


# ── From Telegram ─────────────────────────────────────────────────────────
class Chat:
    def __init__(self):
        self.said, self.message_id, self.chat_id = [], 1, 1

    async def reply_text(self, text, **kwargs):
        self.said.append(text)
        return self


def _aimodel(*args):
    from pocket_desk_agent.handlers import ai_models

    async def go():
        chat = Chat()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1), message=chat)
        await ai_models.aimodel_command(update, SimpleNamespace(args=list(args), bot=None))
        for _ in range(200):
            if len(asyncio.all_tasks()) == 1:
                break
            await asyncio.sleep(0.01)
        return chat.said

    return asyncio.run(go())


def test_everything_works_from_telegram(bot, monkeypatch) -> None:
    monkeypatch.setattr(model_lookup, "is_set_up", lambda provider: provider == "openai")
    said = _aimodel("auto", "off")
    assert "off" in said[0] and Config.AI_AUTO_MODELS is False
    monkeypatch.setenv("PDAGENT_OPENAI_API_KEY", "sk-test")
    bot.lists["openai"] = _names("gpt-7-luna")
    bot.answers = {"gpt-7-luna": OK}
    said = _aimodel("auto", "on")
    assert Config.AI_AUTO_MODELS is True and "gpt-7-luna" in said[-1]
    assert "Nothing newer" in _aimodel("auto", "now")[-1]
    _aimodel("openai", "model", "gpt-6-sol")
    assert Config.OPENAI_MODEL == "gpt-6-sol"
    assert "gpt-7-luna" in _aimodel("openai", "model", "auto")[-1]
    _aimodel("gemini", "model", "gemini-3.6-flash")
    assert Config.GEMINI_MODEL == gemini_client.model == "gemini-3.6-flash"
    assert "kept newest" in _aimodel()[0]
