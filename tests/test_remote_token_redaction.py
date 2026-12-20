"""The viewer token is the session secret: it must never reach the AI provider."""
import asyncio

from pocket_desk_agent import gemini_actions as ga
from pocket_desk_agent.handlers import remote
from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession

TOKEN = "S3CR3T-viewer-token-abcdefghijklmnopqrstuvwxyz123456"


def _session(user_id: int = 77) -> RemoteSession:
    session = RemoteSession.create(user_id=user_id, chat_id=1, port=1234, fps=10, quality=60, max_width=1280)
    session.token = TOKEN
    session.tunnel_url = remote._build_viewer_url("https://abc-def.trycloudflare.com", TOKEN)
    return session


def test_redact_viewer_url_strips_only_the_token() -> None:
    url = f"https://abc.trycloudflare.com/path?t={TOKEN}&x=1"
    redacted = remote.redact_viewer_url(url)
    assert TOKEN not in redacted and "x=1" in redacted
    assert remote.redact_viewer_url("https://abc.trycloudflare.com") == "https://abc.trycloudflare.com"


def test_sanitized_status_never_contains_the_token() -> None:
    session = _session()
    try:
        status = remote.sanitized_status(77)
        assert status["active"] is True
        assert TOKEN not in str(status)
    finally:
        ACTIVE_SESSIONS.pop(77, None)


def test_ai_tool_results_never_contain_the_token(monkeypatch) -> None:
    session = _session()
    monkeypatch.setattr(remote.Config, "REMOTE_ENABLED", True)
    monkeypatch.setattr(remote.Config, "REMOTE_AI_TOOLS_ENABLED", True)
    try:
        for tool in ("get_remote_session_status", "request_remote_session"):
            result = asyncio.run(ga.dispatch_gemini_tool(77, tool, {}, file_manager=None, tool_runtime={}))
            assert TOKEN not in result.result and TOKEN not in str(result.to_response())
    finally:
        ACTIVE_SESSIONS.pop(77, None)


def test_remote_status_offers_a_fresh_link_instead_of_an_old_one(monkeypatch) -> None:
    """Links work once, so status hands out a new one (a button) and never
    repeats one that may already be used up."""
    session = _session()
    old_link = session.tunnel_url
    sent: list[tuple[str, object]] = []

    class Msg:
        async def reply_text(self, text, **kwargs):
            sent.append((text, kwargs.get("reply_markup")))

    from types import SimpleNamespace

    update = SimpleNamespace(message=Msg(), effective_user=SimpleNamespace(id=77))
    try:
        asyncio.run(remote.remoteinfo_command(update, SimpleNamespace()))
        text, markup = sent[0]
        assert old_link not in text and TOKEN not in text
        assert "/remote stop" in text and "/stopremote" not in text
        buttons = [b for row in markup.inline_keyboard for b in row]
        opener = [b for b in buttons if b.web_app is not None]
        assert opener and session.is_unused_link_token(remote._extract_link_token(opener[0].web_app.url))
        assert {b.callback_data for b in buttons if b.callback_data} == {"rmt:new", "rmt:status", "rmt:stop"}
    finally:
        ACTIVE_SESSIONS.pop(77, None)
