"""Coding agents from Telegram: approvals as buttons, Codex, Claude Code, Antigravity."""
import asyncio
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from pocket_desk_agent.integrations import approvals, tools

FAKES = Path(__file__).parent / "fakes"


class _Bot:
    def __init__(self):
        self.sent = []
        self.edits = []
        self._next = 100

    async def send_message(self, chat_id, text, **kwargs):
        self._next += 1
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=self._next)

    async def edit_message_text(self, chat_id=None, message_id=None, text="", **kwargs):
        self.edits.append({"message_id": message_id, "text": text})


def _tap(bot, data, user_id=1):
    query = SimpleNamespace(data=data, message=SimpleNamespace(text="x"))

    async def edit(text, **kwargs):
        bot.edits.append({"text": text})

    query.edit_message_text = edit
    return SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=user_id))


def _buttons(message):
    return [b.callback_data for row in message["reply_markup"].inline_keyboard for b in row]


# ── approvals ──────────────────────────────────────────────────────────
def test_approval_waits_for_the_tap_and_records_it() -> None:
    bot = _Bot()

    async def scenario():
        waiting = asyncio.create_task(
            approvals.ask(bot, user_id=1, chat_id=1, app="Codex", summary="Run this command?\n\nnpm test")
        )
        await asyncio.sleep(0.01)
        message = bot.sent[-1]
        assert message["text"].startswith("🔐 Codex is asking for approval")
        approve, decline = _buttons(message)
        # Someone else's tap is ignored.
        await approvals.handle_approval_callback(_tap(bot, approve, user_id=2), SimpleNamespace(bot=bot))
        assert not waiting.done()
        await approvals.handle_approval_callback(_tap(bot, approve), SimpleNamespace(bot=bot))
        result = await waiting
        # A second tap does nothing more.
        await approvals.handle_approval_callback(_tap(bot, decline), SimpleNamespace(bot=bot))
        return result

    assert asyncio.run(scenario()) == approvals.APPROVE
    assert any("You chose: ✅ Approve" in e["text"] for e in bot.edits)


def test_unanswered_approval_counts_as_decline() -> None:
    bot = _Bot()
    result = asyncio.run(approvals.ask(bot, user_id=1, chat_id=1, app="X", summary="y", timeout=0.05))
    assert result is None
    assert "declined" in bot.edits[-1]["text"]


def test_offer_runs_its_action_once() -> None:
    bot = _Bot()
    calls = []

    async def on_choice(choice):
        calls.append(choice)
        return "Clicked."

    async def scenario():
        await approvals.offer(bot, user_id=1, chat_id=1, app="Claude", summary="Allow?", on_choice=on_choice)
        data = _buttons(bot.sent[-1])[0]
        await approvals.handle_approval_callback(_tap(bot, data), SimpleNamespace(bot=bot))
        await approvals.handle_approval_callback(_tap(bot, data), SimpleNamespace(bot=bot))

    asyncio.run(scenario())
    assert calls == [approvals.APPROVE]


# ── safe arguments ─────────────────────────────────────────────────────
def test_text_for_a_cmd_launcher_must_not_carry_cmd_characters(monkeypatch) -> None:
    monkeypatch.setattr(tools.platform, "system", lambda: "Windows")
    assert tools.checked_argv("C:/npm/agy.cmd", ["-p", "fix the tests"])[-1] == "fix the tests"
    with pytest.raises(tools.UnsafeArgument):
        tools.checked_argv("C:/npm/agy.cmd", ["-p", "do it & del *"])
    # A real .exe gets the text as is.
    assert tools.checked_argv("C:/bin/agy.exe", ["-p", "a & b"])[-1] == "a & b"


# ── Codex app-server ───────────────────────────────────────────────────
def _fake_launcher(monkeypatch, script):
    monkeypatch.setattr(tools, "which", lambda name: sys.executable)
    monkeypatch.setattr(tools, "checked_argv", lambda exe, args: [sys.executable, str(FAKES / script), *args])


@pytest.mark.parametrize("approved", [True, False])
def test_codex_turn_streams_and_asks_before_running_a_command(monkeypatch, approved) -> None:
    from pocket_desk_agent.integrations.codex import CodexBackend

    _fake_launcher(monkeypatch, "fake_codex_app_server.py")
    asked, seen = [], []

    async def approve(summary):
        asked.append(summary)
        return approved

    async def on_text(text):
        seen.append(text)

    async def scenario():
        backend = CodexBackend()
        try:
            threads = await backend.list_sessions()
            result = await backend.run("run the tests", cwd=".", session_id=None, on_text=on_text, approve=approve)
        finally:
            await backend.close()
        return threads, result

    threads, result = asyncio.run(scenario())
    assert [t.id for t in threads] == ["thr_a", "thr_b"]
    assert "Fix the login bug" in threads[0].title and threads[1].title == "Release notes"
    assert asked and "npm test" in asked[0]
    assert result.session_id == "thr_new" and result.status == "completed"
    assert "Hello" in result.text
    assert ("Command accept." if approved else "Command decline.") in result.text


# ── Antigravity over ACP ───────────────────────────────────────────────
@pytest.mark.parametrize("approved,picked", [(True, "once"), (False, "no")])
def test_antigravity_permission_goes_to_telegram_and_never_picks_always(monkeypatch, approved, picked) -> None:
    from pocket_desk_agent.integrations.antigravity_acp import AntigravityBackend

    _fake_launcher(monkeypatch, "fake_agy_acp.py")
    asked = []

    async def approve(summary):
        asked.append(summary)
        return approved

    async def on_text(text):
        return None

    async def scenario():
        backend = AntigravityBackend()
        try:
            return await backend.run("clean the build", cwd=".", session_id=None, on_text=on_text, approve=approve)
        finally:
            await backend.close()

    result = asyncio.run(scenario())
    assert asked and "Run shell command" in asked[0] and "rm -rf build" in asked[0]
    assert result.session_id == "ses_1"
    assert f"Picked {picked}." in result.text


def test_antigravity_option_choice() -> None:
    from pocket_desk_agent.integrations.antigravity_acp import pick_option

    options = [{"optionId": "a", "kind": "allow_always"}, {"optionId": "r", "kind": "reject_always"}]
    assert pick_option(options, True) is None  # only "always" offered: cancel instead
    assert pick_option(options, False) == "r"


# ── Claude Code via the Agent SDK ──────────────────────────────────────
def _fake_claude_sdk(monkeypatch, tool_name, tool_input):
    sdk = types.ModuleType("claude_agent_sdk")
    sdk_types = types.ModuleType("claude_agent_sdk.types")

    class TextBlock:
        def __init__(self, text):
            self.text = text

    class AssistantMessage:
        def __init__(self, content):
            self.content = content

    class ResultMessage:
        def __init__(self, session_id, result):
            self.session_id, self.result, self.is_error = session_id, result, False

    class PermissionResultAllow:
        def __init__(self, updated_input=None):
            self.updated_input = updated_input

    class PermissionResultDeny:
        def __init__(self, message=""):
            self.message = message

    class ClaudeAgentOptions:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class HookMatcher:
        def __init__(self, matcher=None, hooks=None):
            self.hooks = hooks

    class ClaudeSDKClient:
        last_options = None

        def __init__(self, options):
            self.options = options
            ClaudeSDKClient.last_options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            self.decision = await self.options.can_use_tool(tool_name, tool_input, None)

        async def receive_response(self):
            if isinstance(self.decision, PermissionResultAllow):
                text = f"allowed {self.decision.updated_input}"
            else:
                text = f"denied: {self.decision.message}"
            yield AssistantMessage([TextBlock(text)])
            yield ResultMessage("sess_9", text)

        async def interrupt(self):
            return None

    for name, value in dict(
        TextBlock=TextBlock, AssistantMessage=AssistantMessage, ResultMessage=ResultMessage,
        ClaudeAgentOptions=ClaudeAgentOptions, ClaudeSDKClient=ClaudeSDKClient,
    ).items():
        setattr(sdk, name, value)
    for name, value in dict(
        PermissionResultAllow=PermissionResultAllow, PermissionResultDeny=PermissionResultDeny, HookMatcher=HookMatcher,
    ).items():
        setattr(sdk_types, name, value)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk.types", sdk_types)
    return ClaudeSDKClient


@pytest.mark.parametrize("approved", [True, False])
def test_claude_code_tool_use_waits_for_approval(monkeypatch, approved) -> None:
    from pocket_desk_agent.integrations.claude_code import ClaudeCodeBackend

    client = _fake_claude_sdk(monkeypatch, "Bash", {"command": "git push"})
    asked = []

    async def approve(summary):
        asked.append(summary)
        return approved

    async def noop(*_a):
        return None

    result = asyncio.run(ClaudeCodeBackend().run(
        "push it", cwd=".", session_id="sess_1", on_text=noop, approve=approve, choose=noop, user_id=1,
    ))
    assert asked == ["Run this command?\n\ngit push"]
    assert client.last_options.resume == "sess_1" and client.last_options.permission_mode == "default"
    assert result.session_id == "sess_9"
    assert ("allowed" if approved else "denied") in result.text


def test_claude_code_questions_become_button_choices(monkeypatch) -> None:
    from pocket_desk_agent.integrations.claude_code import ClaudeCodeBackend

    question = {"questions": [{"question": "Which database?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}]}
    _fake_claude_sdk(monkeypatch, "AskUserQuestion", question)

    async def choose(text, options):
        assert text == "Which database?" and options == ["Postgres", "SQLite"]
        return "SQLite"

    async def noop(*_a):
        return None

    result = asyncio.run(ClaudeCodeBackend().run(
        "set up", cwd=".", session_id=None, on_text=noop, approve=noop, choose=choose, user_id=1,
    ))
    assert "'Which database?': 'SQLite'" in result.text


# ── Claude Code Remote Control ─────────────────────────────────────────
def test_remote_control_link_is_returned(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent.integrations import claude_remote

    _fake_launcher(monkeypatch, "fake_claude_remote.py")

    async def scenario():
        ok, url = await claude_remote.start(5, str(tmp_path), "pdagent-test")
        stopped = await claude_remote.stop(5)
        return ok, url, stopped

    ok, url, stopped = asyncio.run(scenario())
    assert ok and url == "https://claude.ai/code/session_abc123" and stopped


def test_remote_control_needing_a_yes_on_the_pc_says_so(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent.integrations import claude_remote

    monkeypatch.setattr(tools, "which", lambda name: sys.executable)
    monkeypatch.setattr(
        tools, "checked_argv",
        lambda exe, args: [sys.executable, str(FAKES / "fake_claude_remote.py"), "--trust-fail"],
    )
    ok, message = asyncio.run(claude_remote.start(6, str(tmp_path), "x"))
    assert not ok and "one-time yes on the PC" in message


# ── small parsers ──────────────────────────────────────────────────────
def test_deskdive_doctor_summary() -> None:
    from pocket_desk_agent.integrations.deskdive import summarize_doctor

    text = summarize_doctor('{"checks": [{"name": "capture", "ok": true}, {"name": "input", "ok": false, "fix": "grant access"}]}')
    assert text == "✅ capture\n⚠️ input: grant access"


def test_t3_output_parsing() -> None:
    from pocket_desk_agent.integrations import t3code

    assert t3code.thread_id('{"threadId": "t-1"}') == "t-1"
    assert t3code.thread_id("t-2\nstarted") == "t-2"
    assert t3code.reply_text('{"reply": "done"}') == "done"


def test_raw_args_keep_line_breaks() -> None:
    from pocket_desk_agent.handlers.agents import _raw_args

    update = SimpleNamespace(message=SimpleNamespace(text="/codex fix this\nand that"))
    assert _raw_args(update, "codex") == "fix this\nand that"


def test_read_app_text(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop

    elements = [agent_desktop.DesktopElement(ref=f"@s:e{i}", name=n, role="text")
                for i, n in enumerate(["Hi", "Hi", "", "Here is the fix", "Done"])]
    monkeypatch.setattr(agent_desktop, "find_elements", lambda app, **kw: elements)
    assert agent_desktop.read_texts("Claude") == ["Hi", "Here is the fix", "Done"]
    assert agent_desktop.last_text("Claude", max_chars=12) == "Here is the fix\nDone"[-12:]


# ── on-screen approvals from the Claude / Antigravity windows ──────────
def test_window_prompt_comes_to_telegram_and_is_clicked_only_after_a_tap(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.handlers import scheduling

    screen = [
        agent_desktop.DesktopElement("@s:e1", "Allow once", "button"),
        agent_desktop.DesktopElement("@s:e2", "Always allow", "button"),
        agent_desktop.DesktopElement("@s:e3", "Deny", "button"),
        agent_desktop.DesktopElement("@s:e4", "Claude wants to run: npm install", "text"),
    ]
    clicked = []

    def find(app, role=None, name=None, limit=20):
        return [e for e in screen if (role is None or e.role == role) and (name is None or name.lower() in e.name.lower())]

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(agent_desktop, "find_elements", find)
    monkeypatch.setattr(agent_desktop, "click", lambda ref, headed=False: (clicked.append(ref) or True, ""))
    scheduling._asked_permission_prompts.clear()
    bot = _Bot()
    task = SimpleNamespace(id="watch_claude_1", user_id=1)

    async def scenario():
        await scheduling._permission_ask_via_telegram(task, bot, "claude", ["Allow", "Run", "Approve"])
        await scheduling._permission_ask_via_telegram(task, bot, "claude", ["Allow", "Run", "Approve"])
        assert len(bot.sent) == 1, "the same prompt is only sent once"
        message = bot.sent[0]
        labels = [b.text for row in message["reply_markup"].inline_keyboard for b in row]
        assert labels == ["✅ Allow once", "❌ Deny"]
        assert "npm install" in message["text"]
        assert clicked == []
        await approvals.handle_approval_callback(_tap(bot, _buttons(message)[0]), SimpleNamespace(bot=bot))

    asyncio.run(scenario())
    assert clicked == ["@s:e1"]  # "Allow once", never "Always allow"
    assert "Clicked 'Allow once'" in bot.edits[-1]["text"]


def test_watcher_ask_mode_without_agent_desktop_clicks_nothing(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.handlers import scheduling

    monkeypatch.setattr(agent_desktop, "is_available", lambda: False)
    scheduling._ask_mode_warned.clear()
    bot = _Bot()
    task = SimpleNamespace(id="watch_x", user_id=1)
    for _ in range(2):
        asyncio.run(scheduling._permission_ask_via_telegram(task, bot, "claude", ["Allow"]))
    assert len(bot.sent) == 1 and "Nothing will be clicked" in bot.sent[0]["text"]
