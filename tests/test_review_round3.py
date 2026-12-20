"""Fixes from the full review of PR 27 and the existing sign-ins."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from pocket_desk_agent import nvidia_client
from pocket_desk_agent.handlers import ai_models, pc_tools
from pocket_desk_agent.integrations import cli_login
from pocket_desk_agent.log_redaction import redact_secrets


@pytest.mark.parametrize("text", [
    "sk-proj-abcdefghijklmnopqrstuvwx",
    "sk-ant-api03-abcdefghijklmnopqrstuv",
    "sk-or-v1-abcdefghijklmnopqrstuvwxyz",
    "nvapi-abcdefghijklmnopqrstu",
    "4/0AanRRrtTabcdefghijklmnopqrstu",
    "http://localhost:1455/auth/callback?code=abc&state=x",
])
def test_keys_and_sign_in_codes_never_reach_the_ai_chat(text) -> None:
    assert ai_models.looks_like_secret(text)


def test_ordinary_messages_still_reach_the_ai_chat() -> None:
    for text in ("what's on my screen?", "sk-8 skateboard sizes", "open http://localhost:3000 in chrome"):
        assert not ai_models.looks_like_secret(text)


def test_a_pasted_key_is_deleted_instead_of_sent_to_the_ai(monkeypatch) -> None:
    from pocket_desk_agent.handlers import core

    deleted, replies = [], []

    async def delete_message(chat_id, message_id):
        deleted.append(message_id)

    async def reply_text(text, **kw):
        replies.append(text)

    async def no(update, context):
        return False

    monkeypatch.setattr("pocket_desk_agent.handlers.menu.consume_menu_input", no)
    monkeypatch.setattr("pocket_desk_agent.handlers.build.check_build_selection", no)
    monkeypatch.setattr("pocket_desk_agent.handlers.build.check_apk_retrieval_selection", no)
    monkeypatch.setattr("pocket_desk_agent.handlers.filesystem.check_getfile_selection", no)
    update = SimpleNamespace(
        message=SimpleNamespace(text="sk-proj-abcdefghijklmnopqrstuvwx", message_id=5, reply_text=reply_text),
        effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=9),
    )
    context = SimpleNamespace(bot=SimpleNamespace(delete_message=delete_message))
    asyncio.run(core.handle_message(update, context))
    assert deleted == [5] and "didn't send it to the AI" in replies[0]


def test_a_badly_formed_key_is_still_deleted() -> None:
    deleted, replies = [], []

    async def delete_message(chat_id, message_id):
        deleted.append(message_id)

    async def reply_text(text, **kw):
        replies.append(text)

    update = SimpleNamespace(
        message=SimpleNamespace(text="/aimodel openai short", message_id=8, reply_text=reply_text),
        effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=9),
    )
    context = SimpleNamespace(args=["openai", "short"], bot=SimpleNamespace(delete_message=delete_message))
    asyncio.run(ai_models.aimodel_command(update, context))
    assert deleted == [8] and "saved nothing" in replies[0]


def test_log_redaction_covers_the_new_providers_and_sign_in_codes() -> None:
    line = ("key sk-ant-api03-abcdefghijklmnopqrstuv header x-api-key: secretvalue123 "
            "GET /cb?code=4/0AanRRrt&state=1 token ya29.abcdefghijklmnopqrstuvwxyz")
    out = redact_secrets(line)
    for secret in ("sk-ant-api03", "secretvalue123", "4/0AanRRrt", "ya29.abc"):
        assert secret not in out


def test_claude_requests_are_always_valid_for_claude() -> None:
    body = nvidia_client.openai_to_anthropic({
        "model": "m",
        "messages": [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_0", "content": ""},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpg;base64,QQ=="}}]},
        ],
    })
    assert body["messages"][0]["role"] == "user"  # a trimmed history never opens with an answer
    results = [b for m in body["messages"] for b in m["content"] if b.get("type") == "tool_result"]
    assert results[0]["content"] == "(no output)"
    images = [b for m in body["messages"] for b in m["content"] if b.get("type") == "image"]
    assert images[0]["source"]["media_type"] == "image/jpeg"


def test_a_stopped_server_fails_fast_so_the_next_provider_answers(monkeypatch) -> None:
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen["timeout"] = timeout
        raise nvidia_client.requests.ConnectionError("refused")

    monkeypatch.setattr(nvidia_client.requests, "post", fake_post)
    monkeypatch.setattr(nvidia_client.Config, "LOCAL_AI_MODEL", "m")
    data = nvidia_client.LocalModelClient()._call_raw({"model": "m", "messages": []})
    assert "error" in data and seen["timeout"][0] <= 10


def test_codex_sign_in_wants_the_whole_address() -> None:
    run = cli_login.LoginRun(tool="codex", process=SimpleNamespace(returncode=None, stdin=None),
                             redirect="http://localhost:1455/auth/callback")
    cli_login._runs[3] = run
    try:
        ok, text = asyncio.run(cli_login.finish(3, "justacode123"))
        assert not ok and "localhost:1455" in text
    finally:
        cli_login._runs.pop(3, None)


def test_the_callback_is_replayed_without_any_proxy(monkeypatch) -> None:
    seen = {}

    class _Session:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, allow_redirects=None):
            seen.update(url=url, trust_env=self.trust_env, redirects=allow_redirects)
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(cli_login.requests, "Session", _Session)
    cli_login._replay("http://localhost:1455/auth/callback?code=a&state=b")
    assert seen == {"url": "http://localhost:1455/auth/callback?code=a&state=b", "trust_env": False, "redirects": False}


@pytest.fixture
def approved(tmp_path, monkeypatch):
    from pocket_desk_agent.handlers import _shared

    root = tmp_path / "work"
    (root / "sub").mkdir(parents=True)
    monkeypatch.setattr(_shared.file_manager, "approved_dirs", [root])
    monkeypatch.setattr(_shared.file_manager, "current_dirs", {1: root})
    return root


def test_approved_and_current_folders_are_never_renamed_moved_or_deleted(approved) -> None:
    assert "can't be renamed" in pc_tools.rename_or_move(1, ".", "x", move=False)
    assert "can't be deleted" in pc_tools.delete_path(approved)
    assert "into itself" in pc_tools.rename_or_move(1, "sub", "sub", move=True)
    assert approved.exists() and (approved / "sub").exists()


def test_upload_names_keep_dot_files_and_avoid_reserved_names() -> None:
    assert pc_tools.safe_upload_name(".gitignore") == ".gitignore"
    assert pc_tools.safe_upload_name("CON.txt") == "_CON.txt"
    assert pc_tools.safe_upload_name("..").startswith("upload-")
    assert pc_tools.safe_upload_name("report. ") == "report"


def test_old_ai_coding_links_open_the_merged_agents_menu() -> None:
    from pocket_desk_agent.handlers import menu

    assert menu.area_for_payload("menu_coding").key == "agents"


def test_aiprovider_takes_friendly_names() -> None:
    from pocket_desk_agent.ai_providers import resolve

    assert [resolve(n) for n in ("Claude", "ollama", "lmstudio", "ChatGPT")] == ["anthropic", "local", "local", "openai"]
