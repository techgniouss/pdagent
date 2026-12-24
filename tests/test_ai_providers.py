"""Your own model (Ollama, LM Studio…), OpenRouter, OpenAI and Claude as AI providers."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from pocket_desk_agent import ai_providers, configure
from pocket_desk_agent import nvidia_client as client_module
from pocket_desk_agent.ai_router import AIRouter
from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.config import Config


class _Resp:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data
        self.text = json.dumps(data)
        self.headers = {}

    def json(self):
        return self._data


class _FM:
    def get_current_dir(self, user_id):
        return "/home/user"


@pytest.fixture
def pdagent_dir(tmp_path, monkeypatch):
    cfg_dir = tmp_path / ".pdagent"
    cfg_dir.mkdir()
    monkeypatch.setattr(configure, "existing_app_path", lambda name: cfg_dir / name)
    monkeypatch.setattr(configure, "credentials_path", lambda: cfg_dir / "credentials")
    monkeypatch.setattr(configure, "config_path", lambda: cfg_dir / "config")
    monkeypatch.setattr(configure, "ensure_app_dir", lambda: cfg_dir)
    for var in ("LOCAL_AI_MODEL", "LOCAL_AI_BASE_URL", "LOCAL_AI_API_KEY", "AI_PROVIDER_ORDER",
                "PDAGENT_OPENAI_API_KEY", "PDAGENT_OPENAI_MODEL", "PDAGENT_ANTHROPIC_API_KEY",
                "PDAGENT_OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    Config.load()
    yield cfg_dir
    for var in ("LOCAL_AI_MODEL", "LOCAL_AI_BASE_URL", "LOCAL_AI_API_KEY", "AI_PROVIDER_ORDER",
                "PDAGENT_OPENAI_API_KEY", "PDAGENT_OPENAI_MODEL", "PDAGENT_ANTHROPIC_API_KEY",
                "PDAGENT_OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    Config.load()


def test_addresses_are_checked_and_shortcuts_expand() -> None:
    assert ai_providers.normalize_base_url("ollama") == "http://localhost:11434/v1"
    assert ai_providers.normalize_base_url("LM Studio") == "http://localhost:1234/v1"
    assert ai_providers.validate_base_url("http://192.168.1.20:11434/v1/") is None
    assert ai_providers.validate_base_url("ftp://x") is not None
    assert ai_providers.validate_base_url("http://user:pass@host/v1") is not None
    assert ai_providers.resolve("Claude") == "anthropic" and ai_providers.resolve("ChatGPT") == "openai"


def test_a_generic_openai_key_in_the_environment_is_never_picked_up(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-another-tool")
    monkeypatch.delenv("PDAGENT_OPENAI_API_KEY", raising=False)
    Config.load()
    assert Config.OPENAI_API_KEY == ""
    assert not ai_providers.provider_configured("openai")
    assert "openai" not in Config.AI_PROVIDER_ORDER


def test_local_model_saves_joins_the_order_and_needs_no_key(pdagent_dir) -> None:
    order = ai_providers.save_settings("ollama", "qwen3.8:27b")
    assert order[-1] == "local"
    assert Config.LOCAL_AI_BASE_URL == "http://localhost:11434/v1" and Config.LOCAL_AI_MODEL == "qwen3.8:27b"
    assert ai_providers.provider_configured("local")
    text = (pdagent_dir / "config").read_text()
    assert "local_ai_model = qwen3.8:27b" in text


def test_cloud_key_goes_to_the_private_credentials_file(pdagent_dir) -> None:
    ai_providers.save_provider("anthropic", api_key="sk-ant-test-1234567890", model="claude-sonnet-4-5")
    assert "anthropic_api_key = sk-ant-test-1234567890" in (pdagent_dir / "credentials").read_text()
    assert "sk-ant" not in (pdagent_dir / "config").read_text()
    assert Config.AI_PROVIDER_ORDER[-1] == "anthropic"
    order = ai_providers.remove_provider("anthropic")
    assert "anthropic" not in order and not ai_providers.provider_configured("anthropic")


def test_local_client_runs_tools_without_an_api_key(monkeypatch) -> None:
    monkeypatch.setattr(Config, "LOCAL_AI_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setattr(Config, "LOCAL_AI_MODEL", "qwen3.8:27b")
    monkeypatch.setattr(Config, "LOCAL_AI_API_KEY", "")
    monkeypatch.setattr(Config, "SYSTEM_PROMPT", "")
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append((url, headers, json, timeout))
        return _Resp(200, {"choices": [{"message": {"role": "assistant", "content": "Hi from Qwen"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(client_module.requests, "post", fake_post)
    result = asyncio.run(client_module.LocalModelClient().send_message(1, "hello", _FM(), history=[]))
    assert result.text == "Hi from Qwen" and not result.is_retryable_error
    url, headers, payload, timeout = seen[0]
    assert url == "http://localhost:11434/v1/chat/completions"
    assert "Authorization" not in headers
    assert payload["model"] == "qwen3.8:27b" and payload["tools"]
    assert timeout[0] <= 10 and timeout[1] >= 300  # a stopped server fails fast; a big model may answer slowly


def test_openrouter_sends_its_key_and_app_headers(monkeypatch) -> None:
    monkeypatch.setattr(Config, "OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(Config, "OPENROUTER_MODEL", "google/gemini-2.5-flash")
    monkeypatch.setattr(Config, "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append((url, headers))
        return _Resp(200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(client_module.requests, "post", fake_post)
    client = client_module.OpenAICompatibleClient("openrouter")
    assert asyncio.run(client.send_message(1, "hi", _FM(), history=[])).text == "ok"
    url, headers = seen[0]
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-or-test" and headers["X-Title"] == "Pocket Desk Agent"


def test_openai_requests_become_claude_messages_and_back() -> None:
    payload = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 500,
        "temperature": 0.7,
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": [
                {"type": "text", "text": "What's on screen?"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "list_directory", "arguments": "{\"path\": \".\"}"}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
        ],
        "tools": [{"type": "function", "function": {"name": "list_directory", "description": "List", "parameters": {"type": "object"}}}],
    }
    body = client_module.openai_to_anthropic(payload)
    assert body["system"] == "Be brief." and "temperature" not in body
    assert body["messages"][0]["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}
    assert body["messages"][1]["content"][0]["type"] == "tool_use" and body["messages"][1]["content"][0]["input"] == {"path": "."}
    assert body["messages"][2] == {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "a.txt"}]}
    assert body["tools"][0]["input_schema"] == {"type": "object"}

    answer = client_module.anthropic_to_openai({
        "content": [{"type": "text", "text": "Let me look."}, {"type": "tool_use", "id": "tu_1", "name": "capture_screenshot", "input": {}}],
        "stop_reason": "tool_use",
    })
    message = answer["choices"][0]["message"]
    assert message["content"] == "Let me look."
    assert message["tool_calls"][0]["function"]["name"] == "capture_screenshot"
    assert answer["choices"][0]["finish_reason"] == "tool_calls"


def test_claude_client_uses_the_messages_api(monkeypatch) -> None:
    monkeypatch.setattr(Config, "ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(Config, "ANTHROPIC_MODEL", "claude-sonnet-4-5")
    monkeypatch.setattr(Config, "ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1")
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append((url, headers, json))
        return _Resp(200, {"content": [{"type": "text", "text": "Hello from Claude"}], "stop_reason": "end_turn"})

    monkeypatch.setattr(client_module.requests, "post", fake_post)
    result = asyncio.run(client_module.AnthropicClient().send_message(1, "hi", _FM(), history=[]))
    assert result.text == "Hello from Claude"
    url, headers, body = seen[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "sk-ant-test" and headers["anthropic-version"]
    assert body["model"] == "claude-sonnet-4-5" and body["tools"]


def test_router_falls_back_to_your_own_model(monkeypatch) -> None:
    class _Gemini:
        sessions = {}

        def get_or_create_session(self, user_id):
            return []

        def commit_session(self, user_id, history):
            pass

        async def send_message(self, *a, **k):
            return ProviderResult(text="quota", is_retryable_error=True)

    class _Local:
        def is_configured(self):
            return True

        async def send_message(self, *a, **k):
            return ProviderResult(text="local answer")

    class _Auth:
        def is_authenticated(self, user_id):
            return True

    monkeypatch.setattr(Config, "AI_PROVIDER_ORDER", ["gemini", "local"])
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "oauth")
    router = AIRouter(_Gemini(), SimpleNamespace(is_configured=lambda: False), _Auth(), others={"local": _Local()})
    reply = asyncio.run(router.send_message(1, "hi", _FM()))
    assert reply.endswith("local answer") and "your local model" in reply


# ── /aimodel ───────────────────────────────────────────────────────────
class _Msg:
    def __init__(self):
        self.message_id = 42
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))


class _Bot:
    def __init__(self):
        self.deleted = []

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


def _run(args):
    from pocket_desk_agent.handlers import ai_models

    msg = _Msg()
    update = SimpleNamespace(message=msg, effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=9))
    context = SimpleNamespace(args=args, bot=_Bot())
    asyncio.run(ai_models.aimodel_command(update, context))
    return msg, context.bot


def test_aimodel_overview_has_a_button_per_provider(pdagent_dir) -> None:
    msg, _ = _run([])
    text, kwargs = msg.replies[0]
    assert "Gemini: works best with an API key" in text
    labels = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert labels[:len(ai_providers.PROVIDERS) + 1] == ["Gemini", *(spec.label for spec in ai_providers.PROVIDERS.values())]


def test_aimodel_saves_a_key_and_deletes_the_message(pdagent_dir) -> None:
    msg, bot = _run(["openai", "sk-proj-abcdefghijklmnop", "gpt-4.1"])
    assert Config.OPENAI_API_KEY == "sk-proj-abcdefghijklmnop" and Config.OPENAI_MODEL == "gpt-4.1"
    assert "openai" in Config.AI_PROVIDER_ORDER
    assert bot.deleted == [42]
    assert "sk-proj" not in msg.replies[0][0]


def test_aimodel_local_picks_the_first_model_the_server_has(pdagent_dir, monkeypatch) -> None:
    monkeypatch.setattr(ai_providers, "list_models", lambda url, key="", timeout=8: (["gemma4:31b", "qwen3.8:27b"], ""))
    msg, bot = _run(["local", "ollama"])
    assert Config.LOCAL_AI_MODEL == "gemma4:31b" and Config.LOCAL_AI_BASE_URL == "http://localhost:11434/v1"
    assert bot.deleted == []  # no key was sent
    assert "gemma4:31b" in msg.replies[0][0]


def test_aimodel_first_moves_a_provider_to_the_front(pdagent_dir) -> None:
    ai_providers.save_settings("ollama", "qwen3.8:27b")
    _run(["local", "first"])
    assert Config.AI_PROVIDER_ORDER[0] == "local"


def test_aiprovider_accepts_the_new_names() -> None:
    from pocket_desk_agent.handlers import core

    for name in ("local", "openrouter", "openai", "anthropic"):
        assert name in core._VALID_AI_PROVIDER_TOKENS
