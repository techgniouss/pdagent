"""NVIDIA's request limit: spacing, pausing, and what the user is told."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from pocket_desk_agent import nvidia_client
from pocket_desk_agent.ai_rate_limit import ProviderLimiter, retry_after_seconds, wait_text
from pocket_desk_agent.ai_router import AIRouter
from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import ai_models
from pocket_desk_agent.nvidia_client import NvidiaClient, OpenAICompatibleClient


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Nim(BaseHTTPRequestHandler):
    """Answers with ``script`` in order; the last entry repeats."""

    script: list = []
    seen = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        cls = type(self)
        status, headers, payload = cls.script[min(cls.seen, len(cls.script) - 1)]
        cls.seen += 1
        data = json.dumps(payload).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Files:
    def get_current_dir(self, user_id):
        return Path("/work")


LIMITED = (429, {}, {"status": 429, "title": "Too Many Requests"})
ANSWER = (200, {}, {"choices": [{"message": {"role": "assistant", "content": "Hello!"}}]})


def _tool(name, arguments="{}"):
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": arguments}}
    return (200, {}, {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]}}]})


@pytest.fixture()
def nim(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), _Nim)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(Config, "NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setattr(Config, "NVIDIA_MODEL", "nvidia/test-model")
    monkeypatch.setattr(Config, "NVIDIA_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    _Nim.seen = 0
    clock = _Clock()
    clock.waits = []

    def sleep(seconds):
        clock.waits.append(seconds)
        clock.sleep(seconds)

    monkeypatch.setattr(nvidia_client.time, "sleep", sleep)
    monkeypatch.setattr(NvidiaClient, "limiter", ProviderLimiter(20, clock=clock))
    yield clock
    server.shutdown()


def _ask(history=None, client=None):
    history = [] if history is None else history
    return asyncio.run((client or NvidiaClient()).send_message(1, "hi", _Files(), history=history))


def test_window_makes_the_extra_request_wait_its_turn() -> None:
    clock = _Clock()
    limiter = ProviderLimiter(2, clock=clock)
    assert limiter.reserve("k") == 0
    clock.sleep(10)
    assert limiter.reserve("k") == 0
    assert limiter.reserve("k") == pytest.approx(50)  # when the first one leaves the window
    assert limiter.reserve("k") == pytest.approx(60)  # when the second one does
    assert limiter.reserve("another key or model") == 0


def test_pause_doubles_while_it_goes_on_and_ends_with_an_answer() -> None:
    clock = _Clock()
    limiter = ProviderLimiter(20, clock=clock)
    assert [limiter.note_limited("k", None) for _ in range(6)] == [60, 120, 240, 480, 900, 900]
    assert limiter.paused_for("k") == pytest.approx(900)
    limiter.note_ok("k")
    assert limiter.paused_for("k") == 0
    assert limiter.note_limited("k", None) == 60
    assert limiter.note_limited("k", 7) == 7
    assert limiter.note_limited("k", 86400) == 900  # a huge value can't switch it off for the day


def test_retry_after_takes_seconds_dates_and_nonsense() -> None:
    assert retry_after_seconds({"Retry-After": "12"}) == 12
    assert retry_after_seconds({}) is None
    assert retry_after_seconds({"Retry-After": "soon"}) is None
    assert retry_after_seconds({"Retry-After": "inf"}) is None
    assert retry_after_seconds({"Retry-After": "nan"}) is None
    assert retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0
    assert (wait_text(40), wait_text(60), wait_text(61), wait_text(120), wait_text(900)) == (
        "40 seconds", "1 minute", "1 minute", "2 minutes", "15 minutes")


def test_a_short_limit_is_ridden_out_with_one_retry(nim) -> None:
    _Nim.script = [LIMITED, ANSWER]
    result = _ask()
    assert result.text == "Hello!" and not result.is_retryable_error
    assert _Nim.seen == 2 and nim.waits == [5]


def test_the_wait_nvidia_asks_for_is_used(nim) -> None:
    _Nim.script = [(429, {"Retry-After": "9"}, {}), ANSWER]
    assert _ask().text == "Hello!"
    assert nim.waits == [9]


def test_a_long_wait_never_freezes_the_bot(nim) -> None:
    _Nim.script = [(429, {"Retry-After": "600"}, {})]
    result = _ask()
    assert result.is_retryable_error and nim.waits == [] and _Nim.seen == 1
    assert "10 minutes" in result.text


def test_a_lasting_limit_costs_two_requests_then_none_until_the_pause_ends(nim) -> None:
    _Nim.script = [LIMITED, LIMITED, ANSWER]
    first = _ask()
    assert first.is_retryable_error and _Nim.seen == 2
    # Plain words, not the server's JSON.
    assert "too many requests" in first.text and "/aimodel" in first.text and "1 minute" in first.text
    assert "{" not in first.text and "Error contacting" not in first.text

    assert _ask().is_retryable_error
    assert _Nim.seen == 2, "nothing may be sent during the pause"
    nim.sleep(61)
    assert _ask().text == "Hello!"
    assert _Nim.seen == 3


def test_another_model_or_key_is_not_held_back(nim, monkeypatch) -> None:
    _Nim.script = [LIMITED, LIMITED, ANSWER]
    _ask()
    monkeypatch.setattr(Config, "NVIDIA_MODEL", "nvidia/other-model")
    assert _ask().text == "Hello!"


def test_busy_messages_stay_under_the_limit(nim) -> None:
    _Nim.script = [ANSWER]
    start = nim.now
    for _ in range(41):
        assert _ask().text == "Hello!"
    assert nim.now - start >= 120, "41 requests at 20 a minute need two full minutes"


def test_limit_after_an_action_stops_there_instead_of_repeating_it(nim, monkeypatch) -> None:
    ran = []

    async def run_tool(**kwargs):
        from pocket_desk_agent.ai_tool_loop import ToolTurnResult

        ran.append(kwargs["raw_func_name"])
        return ToolTurnResult({"result": "ok", "success": True}, "ok", None, {"name": kwargs["raw_func_name"], "args": {}})

    monkeypatch.setattr(nvidia_client, "run_tool_turn", run_tool)
    _Nim.script = [_tool("set_clipboard"), LIMITED, LIMITED]
    history: list = []
    result = _ask(history)
    # Not retryable: the router must not hand it to a provider that would do it again.
    assert not result.is_retryable_error and "continue" in result.text
    assert ran == ["set_clipboard"]
    assert [turn["role"] for turn in history] == ["user", "model", "user", "model"]


def test_limit_after_only_looking_lets_another_provider_answer(nim) -> None:
    class Gemini:
        sessions: dict = {}

        def get_or_create_session(self, user_id):
            return self.sessions.setdefault(user_id, [])

        def commit_session(self, user_id, history):
            pass

        async def send_message(self, *args, **kwargs):
            return ProviderResult(text="From Gemini")

    _Nim.script = [_tool("get_current_directory"), LIMITED, LIMITED]
    router = AIRouter(gemini=Gemini(), nvidia=NvidiaClient(), auth_client=None)
    router.configured_providers = lambda user_id: ["nvidia", "gemini"]
    text = asyncio.run(router.send_message(1, "where am I?", _Files()))
    assert text.endswith("From Gemini") and "NVIDIA unavailable" in text
    assert Gemini.sessions[1] == []


def test_the_test_button_asks_even_during_a_pause(nim, monkeypatch) -> None:
    client = NvidiaClient()
    monkeypatch.setattr(ai_models, "_client", lambda provider: client)
    _Nim.script = [LIMITED, LIMITED, ANSWER]
    _ask(client=client)
    assert "✅" in asyncio.run(ai_models.test_provider("nvidia"))
    assert _Nim.seen == 3


def test_other_providers_have_no_pause_and_retry_once_so_the_bot_never_hangs() -> None:
    client = OpenAICompatibleClient("openai")
    assert client.limiter is None and client.max_retries == 1
