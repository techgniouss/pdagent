"""Bugs found when the AI chat, its tools and the sign-ins were audited."""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

from pocket_desk_agent import ai_history, ai_tool_loop, antigravity_auth, gemini_actions, gemini_cli_auth
from pocket_desk_agent import gemini_client as gc
from pocket_desk_agent import nvidia_client as nc
from pocket_desk_agent.auth import AntigravityAuth
from pocket_desk_agent.config import Config


class Files:
    def get_current_dir(self, user_id):
        return "C:/work"


# ── Sign-ins ──────────────────────────────────────────────────────────────
def test_api_key_mode_wins_over_an_old_sign_in(monkeypatch) -> None:
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "apikey")
    auth = AntigravityAuth()
    auth.user_oauth_instances[1] = gemini_cli_auth.GeminiCLIOAuth(user_id=1)
    assert auth.get_auth_mode(1) == "apikey"


class FakeOAuth:
    def __init__(self, works: bool = True) -> None:
        self.access_token, self.refresh_token, self.project_id = "old", "refresh", "p"
        self.works, self.refreshes = works, 0

    def refresh_access_token(self) -> bool:
        self.refreshes += 1
        if self.works:
            self.access_token = "new"
        return self.works

    def ensure_valid_token(self) -> bool:
        return True

    def is_authenticated(self) -> bool:
        return True

    def load_saved_tokens(self) -> bool:
        return True


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "apikey")
    made = gc.GeminiClient()
    made.logged_out = []
    monkeypatch.setattr(made, "_auto_logout_oauth", lambda uid, oauth, reason="": made.logged_out.append(uid))
    return made


def _answers(client, monkeypatch, by_token):
    seen = []

    def call(auth_mode, token, project, wrapped, resolved):
        seen.append(token)
        return by_token[token]

    monkeypatch.setattr(client, "_call_api_raw", call)
    return seen


OK = {"candidates": [{"content": {"parts": [{"text": "hello"}]}}]}
EXPIRED = {"error": "HTTP 401: UNAUTHENTICATED"}


@pytest.mark.parametrize("photo", [False, True])
def test_a_401_renews_the_sign_in_and_tries_again(client, monkeypatch, photo) -> None:
    oauth = FakeOAuth()
    seen = _answers(client, monkeypatch, {"old": EXPIRED, "new": OK})
    if photo:
        result = asyncio.run(client.send_message_with_image(1, "what?", b"\xff\xd8", auth_mode="antigravity", oauth=oauth))
    else:
        result = asyncio.run(client.send_message(1, "hi", Files(), auth_mode="antigravity", oauth=oauth))
    assert result.text == "hello"
    assert seen == ["old", "new"] and oauth.refreshes == 1 and client.logged_out == []


def test_a_failed_renewal_keeps_the_sign_in(client, monkeypatch) -> None:
    _answers(client, monkeypatch, {"old": EXPIRED})
    result = asyncio.run(client.send_message(1, "hi", Files(), auth_mode="antigravity", oauth=FakeOAuth(works=False)))
    assert result.is_retryable_error and "try again" in result.text and client.logged_out == []


def test_a_refused_new_token_signs_out(client, monkeypatch) -> None:
    _answers(client, monkeypatch, {"old": EXPIRED, "new": EXPIRED})
    result = asyncio.run(client.send_message(1, "hi", Files(), auth_mode="antigravity", oauth=FakeOAuth()))
    assert "/login" in result.text and client.logged_out == [1]


def test_the_pc_gemini_login_is_only_the_owners_and_can_be_left(monkeypatch, tmp_path) -> None:
    creds = tmp_path / "oauth_creds.json"
    creds.write_text(json.dumps({"access_token": "cli", "refresh_token": "r", "expiry_date": (time.time() + 3600) * 1000}))
    monkeypatch.setattr(gemini_cli_auth, "_GEMINI_CLI_CREDS_PATH", creds)
    monkeypatch.setattr(antigravity_auth, "app_path", lambda *parts: tmp_path.joinpath("home", *parts))
    monkeypatch.setattr(antigravity_auth.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(Config, "AUTHORIZED_USER_IDS", [1, 2])
    assert gemini_cli_auth.GeminiCLIOAuth(user_id=1).load_saved_tokens() is True
    assert gemini_cli_auth.GeminiCLIOAuth(user_id=2).load_saved_tokens() is False
    gemini_cli_auth.GeminiCLIOAuth(user_id=1).logout()
    assert gemini_cli_auth.GeminiCLIOAuth(user_id=1).load_saved_tokens() is False
    later = time.time() + 60
    os.utime(creds, (later, later))  # they signed in to Gemini CLI again
    assert gemini_cli_auth.GeminiCLIOAuth(user_id=1).load_saved_tokens() is True


class Chat:
    def __init__(self) -> None:
        self.said: list[str] = []
        self.message_id, self.chat_id = 5, 1

    async def reply_text(self, text, **kwargs):
        self.said.append(text)
        return self


def _update(chat):
    return SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1), message=chat)


def _authcode(monkeypatch, pasted, first, second):
    """Paste ``pasted`` after opening two sign-in links; what was exchanged."""
    from pocket_desk_agent.handlers import auth as handler

    used = []

    class OAuth(FakeOAuth):
        email, last_error = "me@example.com", ""

        def __init__(self, mode):
            super().__init__()
            self.mode = mode

        def exchange_code(self, code, verifier):
            used.append((self.mode, code, verifier))
            return True

    fake = AntigravityAuth()
    monkeypatch.setattr(fake, "is_authenticated", lambda user_id: False)
    monkeypatch.setattr(fake, "new_sign_in", lambda user_id, mode: OAuth(mode))
    monkeypatch.setattr(fake, "get_user_info", lambda user_id, auth_mode=None: {"email": "me@example.com"})
    for sign_in in filter(None, (first, second)):
        fake.remember_sign_in(1, *sign_in)
    monkeypatch.setattr(handler, "auth_client", fake)
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "antigravity")

    async def deleted(**kwargs):
        return True

    chat = Chat()
    context = SimpleNamespace(args=[pasted], bot=SimpleNamespace(delete_message=deleted))
    asyncio.run(handler.authcode_command(_update(chat), context))
    return used, chat.said


def _state(verifier, mode):
    import base64

    return base64.urlsafe_b64encode(json.dumps({"verifier": verifier, "authMode": mode}).encode()).decode().rstrip("=")


def test_a_pasted_address_is_matched_to_its_own_sign_in(monkeypatch) -> None:
    first, second = ("one", "antigravity"), ("two", "gemini-cli")
    address = f"http://localhost:51121/oauth-callback?code=4%2F0abc&state={_state(*first)}"
    used, _ = _authcode(monkeypatch, address, first, second)
    assert used == [("antigravity", "4/0abc", "one")]


def test_an_address_from_a_sign_in_the_bot_did_not_start_is_refused(monkeypatch) -> None:
    # Someone else's link carries their own verifier, so it would sign the bot in to their account.
    address = f"http://localhost:51121/oauth-callback?code=theirs&state={_state('theirs', 'antigravity')}"
    for opened in (None, ("mine", "antigravity")):
        used, said = _authcode(monkeypatch, address, None, opened)
        assert used == []
        assert "/login" in said[-1]


def test_the_sign_in_kind_comes_from_the_bot_not_the_address(monkeypatch) -> None:
    address = f"http://localhost:51121/oauth-callback?code=c&state={_state('mine', 'gemini-cli')}"
    used, _ = _authcode(monkeypatch, address, None, ("mine", "antigravity"))
    assert used == [("antigravity", "c", "mine")]


def test_started_sign_ins_belong_to_one_user_expire_and_are_used_once(monkeypatch) -> None:
    from pocket_desk_agent import auth as auth_module

    now = [1000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    auth = AntigravityAuth()
    auth.remember_sign_in(1, "a", "antigravity")
    assert auth.started_sign_in_mode(1, "a") == "antigravity"
    assert auth.started_sign_in_mode(2, "a") is None
    now[0] += auth_module.SIGN_IN_LIFETIME_SECS + 1
    assert auth.started_sign_in_mode(1, "a") is None
    auth.remember_sign_in(1, "b", "gemini-cli")
    auth.forget_sign_ins(1)
    assert auth.started_sign_in_mode(1, "b") is None
    assert 1 not in auth._pending_verifiers and 1 not in auth._pending_auth_modes


def test_a_code_copied_out_of_an_address_is_decoded(monkeypatch) -> None:
    used, _ = _authcode(monkeypatch, "4%2F0abc", None, ("two", "gemini-cli"))
    assert used == [("gemini-cli", "4/0abc", "two")]


def test_a_cancelled_google_sign_in_says_so(monkeypatch) -> None:
    used, said = _authcode(monkeypatch, "http://localhost:51121/oauth-callback?error=access_denied", None, ("t", "antigravity"))
    assert used == [] and "cancelled" in said[0]


def test_the_pc_sign_in_ignores_answers_to_another_attempt() -> None:
    from http.server import HTTPServer
    from threading import Thread
    from urllib.error import HTTPError

    handler = antigravity_auth.OAuthCallbackHandler
    handler.reset()
    handler.expected_verifier = "mine"
    server = HTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/oauth-callback?"
    try:
        with pytest.raises(HTTPError):
            urlopen(f"{base}code=bad&state={_state('other', 'antigravity')}")
        assert handler.auth_code is None and not handler.callback_received.is_set()
        urlopen(f"{base}error=access_denied&state={_state('mine', 'antigravity')}").read()
        assert handler.auth_error == "access_denied" and handler.callback_received.is_set()
    finally:
        server.shutdown()
        server.server_close()
        handler.reset()


# ── What goes into the conversation ───────────────────────────────────────
@pytest.mark.parametrize("sent", ["[1, 2]", '"word"', "{broken", None, {"path": "x"}])
def test_tool_arguments_are_always_an_object(sent) -> None:
    parts = ai_history.openai_message_to_gemini_parts(
        {"content": "\n\n", "tool_calls": [{"function": {"name": "read_file", "arguments": sent}}]})
    assert parts == [{"functionCall": {"name": "read_file", "args": sent if isinstance(sent, dict) else {}}}]


def test_an_answer_sent_as_parts_is_read() -> None:
    assert ai_history.message_text([{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}]) == "hello"


@pytest.mark.parametrize("data, mime", [
    (b"\x89PNG\r\n", "image/png"), (b"GIF89a", "image/gif"), (b"RIFF1234WEBPVP8", "image/webp"), (b"\xff\xd8\xff", "image/jpeg"),
])
def test_pictures_are_labelled_as_what_they_are(data, mime) -> None:
    assert ai_history.image_mime(data) == mime


def test_claude_gets_no_blank_text_and_keeps_tools_named_in_the_conversation() -> None:
    history = [
        {"role": "user", "parts": [{"text": "hi"}]},
        {"role": "model", "parts": [{"text": "  "}, {"functionCall": {"name": "read_file", "args": ["bad"]}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"result": "x"}}}]},
    ]
    body = nc.openai_to_anthropic({"model": "m", "messages": ai_history.gemini_history_to_openai(history, "s")})
    blocks = [block for message in body["messages"] for block in message["content"]]
    assert not [b for b in blocks if b["type"] == "text" and not b["text"].strip()]
    assert next(b for b in blocks if b["type"] == "tool_use")["input"] == {}
    assert [t["name"] for t in body["tools"]] == ["read_file"] and body["tool_choice"] == {"type": "none"}


def test_a_long_tool_result_is_cut(monkeypatch) -> None:
    class Big(Files):
        def read_file(self, user_id, path):
            return True, "x" * 900_000

    async def go():
        return await ai_tool_loop.run_tool_turn(
            user_id=1, raw_func_name="read_file", raw_args={"path": "a"}, file_manager=Big(),
            tool_runtime=None, loop=asyncio.get_running_loop())

    turn = asyncio.run(go())
    assert len(turn.tool_result["result"]) < 21_000 and "900,000" in turn.tool_result["result"]


@pytest.mark.parametrize("tool, reason, retry, words", [
    ("press_hotkey", "stop", False, "✅ Done."),
    ("press_hotkey", "length", False, "ended its answer early"),
    ("press_hotkey", "SAFETY", False, "ended its answer early"),
    ("read_file", "stop", True, "empty response"),
])
def test_an_empty_reply_is_done_only_when_something_was_done(tool, reason, retry, words) -> None:
    history = [
        {"role": "user", "parts": [{"text": "go"}]},
        {"role": "model", "parts": [{"functionCall": {"name": tool, "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": tool, "response": {}}}]},
    ]
    result = ai_tool_loop.finish_empty_reply(history, 0, "Gemini", reason)
    assert result.is_retryable_error is retry and words in result.text


# ── Pictures a model can't take ───────────────────────────────────────────
class Seeing(nc.NvidiaClient):
    limiter = None

    def __init__(self, with_picture, without) -> None:
        super().__init__()
        self.answers = {True: with_picture, False: without}

    def is_configured(self):
        return True

    def _call_raw(self, payload):
        return self.answers["image_url" in json.dumps(payload["messages"])]


def _picture_history():
    return [
        {"role": "user", "parts": [{"text": "look"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "capture_screenshot", "args": {}}}]},
        {"role": "user", "parts": [
            {"functionResponse": {"name": "capture_screenshot", "response": {}}},
            {"inlineData": {"mimeType": "image/jpeg", "data": "AAAA"}}]},
        {"role": "model", "parts": [{"text": "a desktop"}]},
    ]


ANSWER = {"choices": [{"message": {"content": "fine"}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("refusal, without, text_only", [
    ({"error": "HTTP 400: this model does not support images"}, ANSWER, True),
    ({"error": "HTTP 404: No endpoints found that support image input"}, ANSWER, True),
    ({"error": "HTTP 400: image too large"}, ANSWER, False),
    ({"error": "HTTP 400: tools are broken"}, {"error": "HTTP 400: tools are broken"}, False),
])
def test_a_model_is_text_only_after_pictures_were_the_problem(refusal, without, text_only) -> None:
    client = Seeing(refusal, without)
    asyncio.run(client.send_message(1, "and now?", Files(), _picture_history()))
    assert bool(client._text_only_models) is text_only


# ── Approvals ─────────────────────────────────────────────────────────────
def test_coordinates_are_never_made_up() -> None:
    assert ai_tool_loop.normalize_tool_call("click_coordinates", {"x": "12.7", "y": 3.2})[1] == {"x": 12, "y": 3}
    name, args = ai_tool_loop.normalize_tool_call("click_coordinates", {"x": 5})
    result = asyncio.run(gemini_actions.dispatch_gemini_tool(1, name, args, Files()))
    assert not result.success and "x and y" in result.result


def test_a_schedule_shows_every_step_and_refuses_a_bad_one() -> None:
    steps, problem = gemini_actions._check_scheduled_actions(
        [{"type": "Hotkey", "args": ["ctrl+s"]}, {"type": "typeenter", "args": "hello"}])
    assert problem == ""
    summary = gemini_actions._summarize_scheduled_sequence("18:00", "save", steps)
    assert "1. hotkey 'ctrl+s'" in summary and "2. typeenter 'hello'" in summary
    for bad in ([{"type": "shell", "args": ["rm"]}], [{"type": "hotkey", "args": []}], [], "x"):
        assert gemini_actions._check_scheduled_actions(bad)[1]


def test_a_new_server_never_gets_the_old_servers_key(monkeypatch) -> None:
    from pocket_desk_agent.handlers import ai_models

    given, saved = [], {}
    monkeypatch.setattr(Config, "LOCAL_AI_BASE_URL", "http://old:1/v1")
    monkeypatch.setattr(Config, "LOCAL_AI_API_KEY", "old-secret")
    monkeypatch.setattr(ai_models.providers, "list_models", lambda url, key="": (given.append(key) or (["m"], "")))
    monkeypatch.setattr(ai_models.providers, "save_provider", lambda provider, **kw: saved.update(kw) or ["local"])
    for address, key in (("http://new:2/v1", ""), ("http://old:1/v1", None)):
        asyncio.run(ai_models.aimodel_command(_update(Chat()), SimpleNamespace(args=["local", address], bot=None)))
        assert saved["api_key"] == key
    assert given == ["", "old-secret"]


def test_secrets_in_tool_results_stay_out_of_the_log() -> None:
    for tool in ("capture_labeled_screenshot", "list_custom_commands", "read_file"):
        assert ai_tool_loop._loggable_result(tool, "password hunter2") == "<16 chars>"
