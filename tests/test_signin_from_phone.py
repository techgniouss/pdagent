"""Sign-ins from the phone: OpenRouter's own flow, and Claude Code / Codex's own logins."""
import asyncio
import sys
from types import SimpleNamespace

import pytest

from pocket_desk_agent import ai_providers
from pocket_desk_agent.integrations import cli_login


def test_codex_output_gives_link_and_its_local_callback() -> None:
    out = ("Starting local login server on http://localhost:1455.\n"
           "If your browser did not open, navigate to this URL to authenticate:\n\n"
           "\x1b[1mhttps://auth.openai.com/oauth/authorize?response_type=code&client_id=x"
           "&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback&state=s\x1b[0m\n")
    url, code, redirect = cli_login.parse_output("codex", out, device=False)
    assert url.startswith("https://auth.openai.com/oauth/authorize")
    assert redirect == "http://localhost:1455/auth/callback" and code == ""


def test_device_code_is_read_after_the_link() -> None:
    out = ("Follow these steps to sign in with ChatGPT using device code authorization:\n"
           "1. Open this link in your browser and sign in to your account\n   https://auth.openai.com/codex/device\n"
           "2. Enter this one-time code (expires in 15 minutes)\n   ABCD-12345\n")
    url, code, _ = cli_login.parse_output("codex", out, device=True)
    assert url == "https://auth.openai.com/codex/device" and code == "ABCD-12345"


def test_claude_output_gives_its_link() -> None:
    out = "Opening browser to sign in…\nIf the browser didn't open, visit:\nhttps://claude.ai/oauth/authorize?z-abc\nPaste code here if prompted > "
    assert cli_login.parse_output("claude", out, device=False)[0] == "https://claude.ai/oauth/authorize?z-abc"


def _run(redirect: str = "") -> cli_login.LoginRun:
    return cli_login.LoginRun(tool="codex", process=SimpleNamespace(returncode=None), redirect=redirect)


def test_only_the_tools_own_callback_is_replayed() -> None:
    run = _run("http://localhost:1455/auth/callback")
    assert cli_login.check_callback(run, "http://localhost:1455/auth/callback?code=abc&state=s") is None
    assert cli_login.check_callback(run, "http://localhost:1455/auth/callback?state=s") is not None
    assert cli_login.check_callback(run, "http://localhost:8080/auth/callback?code=abc") is not None
    assert cli_login.check_callback(run, "http://evil.example/auth/callback?code=abc") is not None
    assert cli_login.check_callback(run, "https://localhost:1455/auth/callback?code=abc") is not None
    no_redirect = _run()
    assert cli_login.check_callback(no_redirect, "http://127.0.0.1:54545/callback?code=abc") is None
    assert cli_login.check_callback(no_redirect, "http://127.0.0.1:54545/admin?code=abc") is not None


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the stand-in tool")
def test_a_pasted_code_reaches_the_tools_prompt(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\necho "If the browser didn\'t open, visit:"\necho "https://claude.ai/oauth/authorize?z-1"\n'
                    'printf "Paste code here if prompted > "\nread code\n[ "$code" = "good-code#state" ] && exit 0 || exit 1\n')
    fake.chmod(0o755)
    monkeypatch.setattr(cli_login.tools, "find_claude_cli", lambda: str(fake))
    monkeypatch.setattr(cli_login, "is_signed_in", lambda tool: False)

    async def flow():
        run = await cli_login.start(7, "claude")
        assert run.url == "https://claude.ai/oauth/authorize?z-1"
        return await cli_login.finish(7, "good-code#state")

    ok, text = asyncio.run(flow())
    assert ok and "Signed in" in text


def test_openrouter_signin_uses_pkce_and_exchanges_the_code(monkeypatch) -> None:
    url, verifier = ai_providers.openrouter_signin()
    assert url.startswith("https://openrouter.ai/auth?") and "code_challenge_method=S256" in url
    assert "callback_url" not in url  # the page shows a code to paste back
    seen = {}

    class _R:
        status_code = 200

        def json(self):
            return {"key": "sk-or-v1-made-for-you"}

    def fake_post(u, json=None, timeout=None):
        seen.update(url=u, body=json)
        return _R()

    monkeypatch.setattr(ai_providers.requests, "post", fake_post)
    key, error = ai_providers.openrouter_exchange("thecode", verifier)
    assert key == "sk-or-v1-made-for-you" and not error
    assert seen["url"] == "https://openrouter.ai/api/v1/auth/keys"
    assert seen["body"] == {"code": "thecode", "code_verifier": verifier, "code_challenge_method": "S256"}


def test_every_provider_has_a_button_to_set_it_up() -> None:
    from pocket_desk_agent.handlers import ai_models

    for provider in ai_providers.PROVIDERS:
        labels = [b.text for row in ai_models.provider_markup(provider).inline_keyboard for b in row]
        assert ("🖥 Set server" if provider == "local" else "🔑 Paste API key") in labels
    overview = [b.callback_data for row in ai_models.overview_markup().inline_keyboard for b in row]
    assert "aim:sub:claude" in overview and "aim:sub:codex" in overview
