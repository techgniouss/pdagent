"""Provider limits, retired models and errors a user can act on."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from pocket_desk_agent import gemini_client as gc
from pocket_desk_agent import nvidia_client as nc
from pocket_desk_agent.ai_errors import explain
from pocket_desk_agent.ai_providers import adapt_after_refusal, chat_params
from pocket_desk_agent.ai_router import AIRouter
from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.config import Config


class _Api(BaseHTTPRequestHandler):
    script: list = []  # (status, body) or a function of (path, request body)
    seen: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, body))
        step = self.script[0](self.path, body) if callable(self.script[0]) else self.script.pop(0)
        data = json.dumps(step[1]).encode()
        self.send_response(step[0])
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def api(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Api.script, _Api.seen = [], []
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(gc, "GEMINI_API_BASE_URL", url)
    monkeypatch.setattr(Config, "GOOGLE_API_KEY", "test-key")
    monkeypatch.setattr(Config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(Config, "OPENAI_BASE_URL", url)
    monkeypatch.setattr(Config, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(Config, "ANTHROPIC_BASE_URL", url)
    waits = []
    monkeypatch.setattr(gc.time, "sleep", waits.append)
    _Api.waits, _Api.url = waits, url
    yield _Api
    server.shutdown()


class _Files:
    def get_current_dir(self, user_id):
        return "C:/"

    def list_directory(self, user_id, path):
        return True, "a.txt"

    def write_file(self, *args):
        return True, "ok"


def _gemini(monkeypatch, model="gemini-2.5-flash"):
    client = gc.GeminiClient.__new__(gc.GeminiClient)
    client.model, client.sessions, client._working_model_cache = model, {}, {}
    client._auth_mode, client._oauth = "apikey", None
    return client


def _say(text, **part):
    return 200, {"candidates": [{"content": {"parts": [{"text": text, **part}]}, "finishReason": "STOP"}]}


def _call(name, args=None, **part):
    return 200, {"candidates": [{"content": {"parts": [{"functionCall": {"name": name, "args": args or {}}, **part}]}}]}


def _limit(delay=None):
    details = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}] if delay else []
    return 429, {"error": {"code": 429, "message": "Quota exceeded", "details": details}}


def _ask(client, text="hi"):
    return asyncio.run(client.send_message(1, text, _Files()))


# ── Gemini's limit ──────────────────────────────────────────────────────
def test_gemini_retries_once_then_pauses_without_asking_again(api, monkeypatch) -> None:
    client = _gemini(monkeypatch)
    api.script = [_limit(), _limit(), _say("never asked")]
    first = _ask(client)
    assert first.is_retryable_error and "429" in first.text and "/aimodel" in first.text
    assert len(api.seen) == 2 and api.waits == [5.0]
    second = _ask(client)
    assert "429" in second.text and len(api.seen) == 2  # nothing sent during the pause
    assert client.sessions[1] == []


def test_gemini_follows_the_wait_google_asks_for_but_never_freezes_the_bot(api, monkeypatch) -> None:
    api.script = [_limit("7.5s"), _say("hello")]
    assert _ask(_gemini(monkeypatch)).text == "hello" and api.waits == [7.5]
    api.script, api.waits[:] = [_limit("3600s")], []
    result = _ask(_gemini(monkeypatch))
    assert api.waits == [] and "15 minutes" in result.text


def test_after_a_pause_one_request_finds_out_and_no_retry_follows(api, monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr(gc._gemini_limiter, "_clock", lambda: now[0])
    client = _gemini(monkeypatch)
    api.script = [_limit(), _limit(), _limit(), _say("back")]
    _ask(client)
    now[0] += 61
    _ask(client)
    assert len(api.seen) == 3
    now[0] += 121
    assert _ask(client).text == "back"


@pytest.mark.parametrize("answers, expected", [
    # Daily doesn't know the model, prod answers 429 to every such sign-in.
    ([(404, "no model"), (404, "no model"), _limit()], "HTTP 404"),
    ([(500, "boom"), (503, "busy"), _limit()], "HTTP 500"),
])
def test_antigravity_reports_the_error_that_matters(api, monkeypatch, answers, expected) -> None:
    monkeypatch.setattr(gc, "_get_code_assist_endpoints", lambda mode: [f"{api.url}/{n}" for n in "abc"])
    api.script = list(answers)
    data = _gemini(monkeypatch)._call_code_assist_raw("antigravity", "tok", {"model": "m"})
    assert data["error"].startswith(expected) and not data.get("rate_limited") and api.waits == []


def test_an_unknown_model_moves_on_in_the_signed_in_modes_too(api, monkeypatch) -> None:
    monkeypatch.setattr(gc, "_get_code_assist_endpoints", lambda mode: [api.url])
    api.script = [lambda path, body: (404, "gone") if body["model"] == "gemini-2.5-flash" else (200, {"response": _say("hi")[1]})]
    client = _gemini(monkeypatch)
    data = asyncio.run(_fallbacks(client))
    assert data["candidates"] and client._working_model_cache["gemini-2.5-flash"] == "gemini-3.8-flash"


async def _fallbacks(client):
    return await client._request_with_model_fallbacks(
        asyncio.get_running_loop(), "gemini-cli", "tok", "", lambda m: gc._build_wrapped_body("", m, [], "hi"),
    )


# ── Gemini 3 and later ──────────────────────────────────────────────────
def test_a_new_account_gets_a_newer_gemini_and_can_use_tools(api, monkeypatch) -> None:
    """Google answers 404 for gemini-2.5-flash to accounts that never used it."""
    turns = [_call("list_directory", {"path": "."}, thoughtSignature="sig-1"), _say("done")]

    def answer(path, body):
        if "gemini-2.5-flash" in path:
            return 404, {"error": {"message": "This model is no longer available to new users."}}
        for entry in body["contents"]:
            for part in entry["parts"]:
                if "functionCall" in part and part.get("thoughtSignature") != "sig-1":
                    return 400, {"error": {"message": "Function call is missing a thought_signature"}}
        assert "temperature" not in body["generationConfig"]
        return turns.pop(0)

    api.script = [answer]
    client = _gemini(monkeypatch)
    assert _ask(client).text == "done"
    assert [p.split("models/")[1].split(":")[0] for p, _ in api.seen] == [
        "gemini-2.5-flash", "gemini-3.8-flash", "gemini-3.8-flash",
    ]


def test_calls_made_by_another_ai_get_googles_placeholder_only_where_needed() -> None:
    history = [
        {"role": "user", "parts": [{"text": "hi"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "a", "args": {}}}, {"functionCall": {"name": "b", "args": {}}}]},
        {"role": "model", "parts": [{"functionCall": {"name": "c", "args": {}}, "thoughtSignature": "own"}]},
    ]
    new = gc._contents_for("gemini-3.8-flash", history)
    assert new[1]["parts"][0]["thoughtSignature"] == "skip_thought_signature_validator"
    assert "thoughtSignature" not in new[1]["parts"][1]
    assert new[2]["parts"][0]["thoughtSignature"] == "own"
    old = gc._contents_for("gemini-2.5-flash", history)
    assert not any("thoughtSignature" in part for entry in old for part in entry["parts"])
    assert "thoughtSignature" not in history[1]["parts"][0]  # the stored conversation isn't touched


@pytest.mark.parametrize("model, new", [
    ("gemini-2.5-flash", False), ("gemini-2.0-flash", False), ("gemini-3-pro-low", True), ("gemini-3.8-flash", True),
    ("gemini-4-argon", True), ("gemini-flash-latest", True), ("claude-sonnet", False), ("antigravity-gemini-3-pro", True),
])
def test_which_models_follow_the_newer_rules(model, new) -> None:
    assert gc._is_gemini3_or_later(model) is new


# ── Steps are never done twice ──────────────────────────────────────────
@pytest.mark.parametrize("failure", [(500, "boom"), (200, {"candidates": []})])
def test_a_failure_after_a_step_that_changed_something_is_not_handed_on(api, monkeypatch, failure) -> None:
    api.script = [_call("press_hotkey", {"keys": "ctrl+s"}), failure]

    async def fake_dispatch(**kwargs):
        class Done:
            result, image_bytes = "pressed", None

            def to_response(self):
                return {"result": "pressed", "success": True}
        return Done()

    from pocket_desk_agent import ai_tool_loop

    monkeypatch.setattr(ai_tool_loop, "dispatch_gemini_tool", fake_dispatch)
    client = _gemini(monkeypatch)
    result = _ask(client, "save it")
    assert not result.is_retryable_error and "did part of this" in result.text
    assert client.sessions[1][-1]["role"] == "model" and len(client.sessions[1]) == 4


def test_a_failure_after_only_looking_still_goes_to_the_next_ai(api, monkeypatch) -> None:
    api.script = [_call("list_directory", {"path": "."}), (500, "boom")]
    client = _gemini(monkeypatch)
    assert _ask(client).is_retryable_error and client.sessions[1] == []


# ── OpenAI's newer models ───────────────────────────────────────────────
def _openai_rules(path, body):
    """The refusals OpenAI documents for its reasoning models."""
    def refuse(message, param):
        return 400, {"error": {"message": message, "param": param, "code": "unsupported_parameter"}}

    if "max_tokens" in body:
        return refuse("Unsupported parameter: 'max_tokens' is not supported with this model. "
                      "Use 'max_completion_tokens' instead.", "max_tokens")
    if "temperature" in body or "top_p" in body:
        return refuse("Unsupported value: 'temperature' does not support 0.7 with this model.", "temperature")
    if body.get("tools") and body.get("reasoning_effort") != "none":
        return refuse("Function tools with reasoning_effort are not supported for this model in "
                      "/v1/chat/completions. Please use /v1/responses instead.", "reasoning_effort")
    return 200, {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("model", ["gpt-6-luna", "some-new-name"])
def test_new_openai_models_answer_and_the_settings_are_learned_once(api, monkeypatch, model) -> None:
    monkeypatch.setattr(Config, "OPENAI_MODEL", model)
    client = nc.OpenAICompatibleClient("openai")
    api.script = [_openai_rules]
    assert asyncio.run(client.send_message(1, "hi", _Files(), history=[])).text == "hello"
    first = len(api.seen)
    assert asyncio.run(client.send_message(1, "hi", _Files(), history=[])).text == "hello"
    assert len(api.seen) == first + 1


def test_older_openai_models_and_other_servers_keep_their_settings() -> None:
    payload = {"model": "gpt-4.1", "max_tokens": 5, "temperature": 0.7}
    assert chat_params("openai", payload) == payload
    assert chat_params("local", {**payload, "model": "gpt-6-luna"})["max_tokens"] == 5
    assert adapt_after_refusal(payload, "HTTP 500: temperature") is None
    assert adapt_after_refusal(payload, "HTTP 400: image input not supported") is None


def test_a_model_that_can_never_use_tools_is_explained(api, monkeypatch) -> None:
    monkeypatch.setattr(Config, "OPENAI_MODEL", "gpt-6.1-sol")
    api.script = [lambda path, body: (400, {"error": {"message": (
        "Function tools with reasoning_effort are not supported for this model in /v1/chat/completions. "
        "Please use /v1/responses instead.")}})]
    result = asyncio.run(nc.OpenAICompatibleClient("openai").send_message(1, "hi", _Files(), history=[]))
    assert "/aimodel openai" in result.text and "tools" in result.text and len(api.seen) <= 4


def test_claude_gets_room_to_think_before_it_answers(api) -> None:
    api.script = [(200, {"content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "hi"}],
                         "stop_reason": "end_turn"})]
    assert asyncio.run(nc.AnthropicClient().send_message(1, "hi", _Files(), history=[])).text == "hi"
    body = api.seen[0][1]
    assert body["max_tokens"] >= 16000 and "temperature" not in body


# ── Words for errors ────────────────────────────────────────────────────
@pytest.mark.parametrize("error, words", [
    ('HTTP 401: {"error": {"message": "Incorrect API key"}}', ["didn't accept the key", "401", "Incorrect API key"]),
    ('HTTP 400: {"error": {"message": "API key not valid. Please pass a valid API key."}}', ["didn't accept the key"]),
    ("HTTP 402: {}", ["no credit"]),
    ('HTTP 429: {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}', ["no credit"]),
    ('HTTP 404: {"error": {"message": "model: x"}}', ["doesn't have this model", "/aimodel openai"]),
    ("HTTP 410: gone", ["doesn't have this model", "410"]),
    ("HTTP 503: <html>busy</html>", ["on its side", "503"]),
    ("HTTPSConnectionPool(host='x', port=443): Read timed out. (read timeout=60)", ["took too long"]),
    ("HTTPSConnectionPool(host='x'): Max retries exceeded (Caused by NameResolutionError)", ["internet connection"]),
    ("something odd", ["Error contacting OpenAI: something odd"]),
    ('HTTP 418: {"error": {"message": "cut off mid', ["HTTP 418", "cut off mid"]),
])
def test_errors_say_what_happened_and_what_to_do(error, words) -> None:
    text = explain("OpenAI", error, command="/aimodel openai")
    assert all(word in text for word in words), text
    assert "{" not in text and "<html>" not in text and "HTTPSConnectionPool" not in text


def test_a_local_server_that_is_off_is_named_as_such() -> None:
    assert "Ollama" in explain("your local model", "Connection refused", local=True)


def test_when_every_ai_fails_each_reason_is_shown(monkeypatch) -> None:
    monkeypatch.setattr(Config, "AI_PROVIDER_ORDER", ["gemini", "nvidia"])

    class Fake:
        def __init__(self, text):
            self.text = text

        def is_configured(self):
            return True

        async def send_message(self, *args, **kwargs):
            return ProviderResult(text=self.text, is_retryable_error=True)

        def get_or_create_session(self, user_id):
            return []

        def commit_session(self, user_id, history):
            pass

    class Auth:
        def has_credentials(self, user_id):
            return True

    router = AIRouter(Fake("⚠️ Gemini's limit is used up.\n\nTips"), Fake("⚠️ NVIDIA has no such model."), Auth())
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "antigravity")
    text = asyncio.run(router.send_message(1, "hi", None))
    assert "Gemini: Gemini's limit is used up." in text and "NVIDIA: NVIDIA has no such model." in text and "Tips" not in text
