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

    asked = []

    def run(args, timeout=None, headed=False):  # as agent-desktop 1.4.1 answers: plain text has a role of its own and no ref
        asked.append(args)
        if "statictext" not in args:
            return {"ok": False, "error": {"code": "INVALID_ARGS", "message": "Unknown role query"}}
        matches = [{"role": "statictext", "name": name} for name in ("Hi", "Hi", "", "Here is the fix")]
        return {"ok": True, "data": {"matches": [*matches, {"role": "statictext", "value": "Done"}]}}

    monkeypatch.setattr(agent_desktop, "run", run)
    assert agent_desktop.read_texts("Claude") == ["Hi", "Here is the fix", "Done"]
    assert agent_desktop.last_text("Claude", max_chars=12) == "Here is the fix\nDone"[-12:]
    assert asked[0][-2:] == ["--timeout-ms", "15000"] and asked[0][asked[0].index("--limit") + 1] == "0"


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

    def find(app, role=None, name=None, limit=20, strict=False):
        return [e for e in screen if (role is None or e.role == role) and (name is None or name.lower() in e.name.lower())]

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(agent_desktop, "find_elements", find)
    monkeypatch.setattr(agent_desktop, "read_texts", lambda app, **kw: [e.name for e in screen if e.role == "text"])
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
        await _answer(_tap(bot, _buttons(message)[0]), SimpleNamespace(bot=bot))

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


# ── Review fixes: edge cases ───────────────────────────────────────────
def test_two_open_approvals_are_answered_separately() -> None:
    bot = _Bot()

    async def scenario():
        first = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="Codex", summary="one"))
        second = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="Codex", summary="two"))
        await asyncio.sleep(0.01)
        one_yes, _ = _buttons(bot.sent[0])
        _, two_no = _buttons(bot.sent[1])
        await approvals.handle_approval_callback(_tap(bot, two_no), SimpleNamespace(bot=bot))
        await approvals.handle_approval_callback(_tap(bot, one_yes), SimpleNamespace(bot=bot))
        return await first, await second

    assert asyncio.run(scenario()) == (approvals.APPROVE, approvals.DECLINE)


def test_another_users_tap_leaves_the_request_untouched() -> None:
    bot = _Bot()

    async def scenario():
        waiting = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="Codex", summary="x", timeout=0.2))
        await asyncio.sleep(0.01)
        approve, _ = _buttons(bot.sent[-1])
        await approvals.handle_approval_callback(_tap(bot, approve, user_id=99), SimpleNamespace(bot=bot))
        assert bot.edits == []  # no edit, no answer
        return await waiting

    assert asyncio.run(scenario()) is None


def test_failed_send_never_approves() -> None:
    class _Offline(_Bot):
        async def send_message(self, chat_id, text, **kwargs):
            raise OSError("network down")

    assert asyncio.run(approvals.ask(_Offline(), user_id=1, chat_id=1, app="X", summary="y")) is None
    assert approvals.pending_count() == 0


def test_turn_end_withdraws_its_open_approvals_and_shutdown_closes_the_rest() -> None:
    bot = _Bot()

    async def scenario():
        mine = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="Codex", summary="a", group="g1"))
        other = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="Codex", summary="b", group="g2"))
        await asyncio.sleep(0.01)
        assert approvals.withdraw_group("g1", bot, "The turn ended.") == 1
        assert await mine is None and not other.done()
        await approvals.close_all(bot)
        assert await other is None
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    texts = [e["text"] for e in bot.edits]
    assert any(t.endswith("The turn ended.") for t in texts)
    assert any("bot stopped" in t for t in texts)
    assert approvals.pending_count() == 0


def test_expired_offer_is_marked_when_the_next_one_is_sent() -> None:
    bot = _Bot()

    async def noop(_choice):
        return ""

    async def scenario():
        await approvals.offer(bot, user_id=1, chat_id=1, app="Claude", summary="old", on_choice=noop, ttl=0.01)
        await asyncio.sleep(0.05)
        await approvals.offer(bot, user_id=1, chat_id=1, app="Claude", summary="new", on_choice=noop)
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert any("No answer in time" in e["text"] for e in bot.edits)
    assert approvals.pending_count() == 1
    approvals._pending.clear()


def test_approval_taps_are_never_rate_limited(monkeypatch) -> None:
    from pocket_desk_agent.handlers import _shared
    from pocket_desk_agent.rate_limiter import rate_limiter

    monkeypatch.setattr(_shared, "is_user_allowed", lambda update: True)
    monkeypatch.setattr(rate_limiter, "check", lambda user_id, key: False)  # everything else is over the limit
    handled = []

    async def button_callback(update, context):
        handled.append(update.callback_query.data)

    wrapped = _shared.safe_command(button_callback)
    bot = _Bot()
    for data in ("apv:abc:accept", "menu:main"):
        update = SimpleNamespace(
            callback_query=SimpleNamespace(data=data), message=None,
            effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1, type="private"),
        )
        asyncio.run(wrapped(update, SimpleNamespace(bot=bot)))
    assert handled == ["apv:abc:accept"]


def test_codex_crash_mid_turn_ends_the_turn_at_once(monkeypatch) -> None:
    from pocket_desk_agent.integrations.codex import CodexBackend

    _fake_launcher(monkeypatch, "fake_codex_app_server.py")

    async def noop(*_a):
        return False

    async def scenario():
        backend = CodexBackend()
        try:
            return await asyncio.wait_for(
                backend.run("crash", cwd=".", session_id=None, on_text=noop, approve=noop), 10
            )
        finally:
            await backend.close()

    result = asyncio.run(scenario())
    assert result.status == "failed"
    assert any("stopped unexpectedly" in note for note in result.notes)


def test_codex_stop_with_two_approvals_open_ends_the_turn(monkeypatch) -> None:
    from pocket_desk_agent.handlers import agents
    from pocket_desk_agent.integrations.codex import CodexBackend

    _fake_launcher(monkeypatch, "fake_codex_app_server.py")
    bot = _Bot()

    async def on_text(_text):
        return None

    async def scenario():
        backend = CodexBackend()
        group = "cdx:1:test"
        approve = agents._make_approve(bot, 1, 1, "Codex", group)
        try:
            running = asyncio.create_task(
                backend.run("ask twice and wait", cwd=".", session_id=None, on_text=on_text, approve=approve)
            )
            for _ in range(200):
                if len(bot.sent) == 2:
                    break
                await asyncio.sleep(0.02)
            assert len(bot.sent) == 2, "both approvals arrive while the first is still open"
            assert await backend.stop_running()
            result = await asyncio.wait_for(running, 10)
            approvals.withdraw_group(group, bot, "The turn ended before an answer, so nothing was done.")
            await asyncio.sleep(0.01)
            return result
        finally:
            await backend.close()

    result = asyncio.run(scenario())
    assert result.status == "interrupted"
    assert approvals.pending_count() == 0
    assert sum("turn ended" in e["text"] for e in bot.edits) == 2


def test_codex_refuses_a_second_message_to_a_busy_thread() -> None:
    from pocket_desk_agent.integrations.codex import CodexBackend, _Turn
    from pocket_desk_agent.integrations.rpc import RpcError

    async def noop(*_a):
        return None

    async def scenario():
        backend = CodexBackend()

        async def ensure():
            return None

        backend._ensure = ensure
        backend._turns["thr_a"] = _Turn("thr_a", noop, noop)
        with pytest.raises(RpcError):
            await backend.run("hi", cwd=".", session_id="thr_a", on_text=noop, approve=noop)

    asyncio.run(scenario())


def test_antigravity_continues_without_restarting_for_another_folder(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent.integrations.antigravity_acp import AntigravityBackend

    _fake_launcher(monkeypatch, "fake_agy_acp.py")

    async def approve(_summary):
        return True

    async def on_text(_text):
        return None

    async def scenario():
        backend = AntigravityBackend()
        try:
            first = await backend.run("clean the build", cwd=".", session_id=None, on_text=on_text, approve=approve)
            rpc = backend.rpc
            await backend.run("clean the build", cwd=str(tmp_path), session_id=None, on_text=on_text, approve=approve)
            assert backend.rpc is rpc, "a second folder reuses the same agy process"
            # After agy restarts, an old conversation id can't be continued blindly.
            await backend.close()
            again = await backend.run("clean the build", cwd=".", session_id=first.session_id, on_text=on_text, approve=approve)
            return again
        finally:
            await backend.close()

    again = asyncio.run(scenario())
    assert again.status in {"completed", "interrupted", "failed"}
    assert again.notes, "the user is told when the earlier conversation couldn't be reopened"


def test_conversation_ids_survive_a_restart(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent import app_paths
    from pocket_desk_agent.handlers import agents

    monkeypatch.setattr(app_paths, "app_path", lambda *parts, **kw: tmp_path.joinpath(*parts))
    monkeypatch.setattr(agents, "_saved_sessions", None)
    agents._state.clear()
    agents._set_session(7, agents.CODEX, "thr_saved")
    # A restart forgets everything in memory…
    agents._state.clear()
    monkeypatch.setattr(agents, "_saved_sessions", None)
    # …but the next message continues the same thread.
    assert agents._get(7, agents.CODEX).session_id == "thr_saved"
    agents._set_session(7, agents.CODEX, None)
    agents._state.clear()
    monkeypatch.setattr(agents, "_saved_sessions", None)
    assert agents._get(7, agents.CODEX).session_id is None
    agents._state.clear()


def test_claude_code_runs_with_claude_codes_own_prompt_and_settings(monkeypatch) -> None:
    from pocket_desk_agent.integrations.claude_code import ClaudeCodeBackend

    client = _fake_claude_sdk(monkeypatch, "Bash", {"command": "ls"})

    async def yes(*_a):
        return True

    from pocket_desk_agent.integrations import claude_code

    monkeypatch.setattr(claude_code, "folder_trusted", lambda cwd: True)
    asyncio.run(ClaudeCodeBackend().run("hi", cwd=".", session_id=None, on_text=yes, approve=yes, choose=yes, user_id=1))
    assert client.last_options.system_prompt == {"type": "preset", "preset": "claude_code"}
    assert client.last_options.setting_sources == ["user", "project", "local"]
    # A folder never trusted in Claude Code doesn't get its project settings (they can run hooks).
    monkeypatch.setattr(claude_code, "folder_trusted", lambda cwd: False)
    result = asyncio.run(ClaudeCodeBackend().run("hi", cwd=".", session_id=None, on_text=yes, approve=yes, choose=yes, user_id=1))
    assert client.last_options.setting_sources == ["user"]
    assert result.notes == [claude_code.UNTRUSTED_NOTE]


def test_folder_trust_is_read_from_claude_codes_own_config(tmp_path) -> None:
    import json as _json

    from pocket_desk_agent.integrations.claude_code import folder_trusted

    project = tmp_path / "work" / "app"
    project.mkdir(parents=True)
    config = tmp_path / ".claude.json"
    config.write_text(_json.dumps({"projects": {str(tmp_path / "work"): {"hasTrustDialogAccepted": True}}}))
    assert folder_trusted(str(project), config)  # a trusted parent folder counts
    config.write_text(_json.dumps({"projects": {str(project): {"hasTrustDialogAccepted": False}}}))
    assert not folder_trusted(str(project), config)
    assert not folder_trusted(str(project), tmp_path / "missing.json")


def test_t3_never_takes_an_error_line_for_a_thread_id() -> None:
    from pocket_desk_agent.integrations import t3code

    assert t3code.thread_id("thr_123\n") == "thr_123"
    assert t3code.thread_id("Error: not signed in") is None
    assert t3code.thread_id('{"threadId": "abc"}') == "abc"


def test_remote_control_name_is_safe_for_a_cmd_launcher() -> None:
    from pocket_desk_agent.handlers import agents

    name = agents._remote_name("C:/Users/me/My App & Co!")
    assert name.startswith("pdagent-") and not set(name) & set('"%!^&|<> ')


async def _answer(update, context):
    """Tap a button and wait until the bot has done what it stands for."""
    from pocket_desk_agent import async_utils

    await approvals.handle_approval_callback(update, context)
    await asyncio.gather(*async_utils._background_tasks)


def _screen_watch(monkeypatch, screen, context):
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.handlers import scheduling

    clicked = []

    def find(app, role=None, name=None, limit=20, strict=False):
        return [e for e in screen if (role is None or e.role == role) and (name is None or name.lower() in e.name.lower())]

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(agent_desktop, "find_elements", find)
    monkeypatch.setattr(agent_desktop, "last_text", lambda app, max_chars=700, strict=False: context[0])
    monkeypatch.setattr(agent_desktop, "click", lambda ref, headed=False: (clicked.append(ref) or True, ""))
    scheduling._asked_permission_prompts.clear()
    return scheduling, clicked


def test_old_window_prompt_buttons_never_click_a_newer_prompt(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop

    screen = [agent_desktop.DesktopElement("@s:e1", "Allow once", "button"),
              agent_desktop.DesktopElement("@s:e3", "Deny", "button")]
    context = ["Claude wants to run: npm install"]
    scheduling, clicked = _screen_watch(monkeypatch, screen, context)
    bot = _Bot()
    task = SimpleNamespace(id="watch_claude_2", user_id=1)

    async def scenario():
        await scheduling._permission_ask_via_telegram(task, bot, "claude", ["Allow"])
        old_approve = _buttons(bot.sent[0])[0]
        context[0] = "Claude wants to run: rm -rf dist"  # a different prompt now
        await scheduling._permission_ask_via_telegram(task, bot, "claude", ["Allow"])
        assert len(bot.sent) == 2
        await asyncio.sleep(0.01)
        assert any("newer prompt replaced" in e["text"] for e in bot.edits)
        await _answer(_tap(bot, old_approve), SimpleNamespace(bot=bot))
        assert clicked == []
        # Even the current message checks the prompt again right before clicking.
        new_approve = _buttons(bot.sent[1])[0]
        context[0] = "Claude wants to run: something else"
        await _answer(_tap(bot, new_approve), SimpleNamespace(bot=bot))

    asyncio.run(scenario())
    assert clicked == []
    assert "has changed since this message" in bot.edits[-1]["text"]


def test_leave_it_is_not_asked_again_for_the_same_prompt(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop

    screen = [agent_desktop.DesktopElement("@s:e1", "Run", "button")]  # no Deny button
    context = ["Antigravity wants to run: make"]
    scheduling, clicked = _screen_watch(monkeypatch, screen, context)
    bot = _Bot()
    task = SimpleNamespace(id="watch_agy", user_id=1)

    async def scenario():
        await scheduling._permission_ask_via_telegram(task, bot, "antigravity", ["Run"])
        _, leave = _buttons(bot.sent[0])
        await _answer(_tap(bot, leave), SimpleNamespace(bot=bot))
        for _ in range(3):
            await scheduling._permission_ask_via_telegram(task, bot, "antigravity", ["Run"])

    asyncio.run(scenario())
    assert len(bot.sent) == 1 and clicked == []


def test_claude_prompt_with_only_more_allow_options_uses_allow_once(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop

    screen = [agent_desktop.DesktopElement("@s:e2", "Always allow", "button"),
              agent_desktop.DesktopElement("@s:e3", "Deny", "button"),
              agent_desktop.DesktopElement("@s:e5", "More allow options", "button")]
    context = ["Claude wants to edit app.py"]
    scheduling, clicked = _screen_watch(monkeypatch, screen, context)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    real_click = agent_desktop.click

    def click(ref, headed=False):
        result = real_click(ref)
        if ref == "@s:e5":  # the menu opens
            screen.append(agent_desktop.DesktopElement("@s:e6", "Allow once", "menuitem"))
            screen.append(agent_desktop.DesktopElement("@s:e7", "Always allow for this project", "menuitem"))
        return result

    monkeypatch.setattr(agent_desktop, "click", click)
    bot = _Bot()
    task = SimpleNamespace(id="watch_claude_3", user_id=1)

    async def scenario():
        await scheduling._permission_ask_via_telegram(task, bot, "claude", ["Allow"])
        message = bot.sent[0]
        labels = [b.text for row in message["reply_markup"].inline_keyboard for b in row]
        assert labels == ["✅ Allow once", "❌ Deny"]
        await _answer(_tap(bot, _buttons(message)[0]), SimpleNamespace(bot=bot))

    asyncio.run(scenario())
    assert clicked == ["@s:e5", "@s:e6"]
    assert "Clicked 'Allow once'" in bot.edits[-1]["text"]


def test_codex_window_can_only_be_watched_in_ask_mode() -> None:
    from pocket_desk_agent.handlers import scheduling

    assert "codex" in scheduling.ASK_ONLY_TARGETS
    assert scheduling._AGENT_DESKTOP_APP_NAMES["codex"] == "Codex"


# ── Desktop apps alone (no separate command line tool) ─────────────────
def test_newest_working_codex_copy_is_picked_and_windowsapps_is_skipped() -> None:
    versions = {
        r"C:\Users\me\AppData\Local\OpenAI\Codex\bin\codex.exe": "codex-cli 0.130.0",
        r"C:\Users\me\AppData\Local\OpenAI\Codex\bin\79f2a96ec42073e9\codex.exe": "codex-cli 0.174.0-alpha.17",
        r"C:\Users\me\AppData\Local\OpenAI\Codex\bin\deadbeef\codex.exe": None,  # doesn't run
        r"C:\Program Files\WindowsApps\OpenAI.Codex_1.0\app\codex.exe": "codex-cli 9.9.9",
    }
    probed = []

    def probe(path):
        probed.append(path)
        text = versions[path]
        return tools._version_key(text) if text else None

    best = tools.newest_working(list(versions), probe)
    assert best.endswith(r"79f2a96ec42073e9\codex.exe")
    assert not any("WindowsApps" in p for p in probed), "the app-package copy is never run"


def test_versions_sort_pre_releases_below_releases() -> None:
    assert tools._version_key("codex-cli 0.174.0") > tools._version_key("codex-cli 0.174.0-alpha.17")
    assert tools._version_key("0.174.0-alpha.17") > tools._version_key("0.174.0-alpha.9")
    assert tools._version_key("0.130.0") < tools._version_key("0.174.0-alpha.1")
    assert tools._version_key("no version here") is None


def test_codex_falls_back_to_the_copy_inside_the_codex_app(monkeypatch) -> None:
    monkeypatch.setattr(tools, "which", lambda name: None)
    monkeypatch.setattr(tools.platform, "system", lambda: "Windows")
    monkeypatch.setattr(tools.glob, "glob", lambda pattern: [pattern.replace("*", "abc123")])
    monkeypatch.setattr(tools.os.path, "isfile", lambda p: True)
    monkeypatch.setattr(tools, "_probe_version", lambda p: tools._version_key("0.174.0"))
    tools.reset_cache()
    try:
        found = tools.find_codex()
        assert found and found.endswith("codex.exe") and "OpenAI" in found and "Codex" in found
    finally:
        tools.reset_cache()


def _app_screen(monkeypatch, fields):
    from pocket_desk_agent import agent_desktop

    actions = []
    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(
        agent_desktop, "find_elements",
        lambda app, role=None, name=None, limit=20, strict=False: [f for f in fields if name is None or name.lower() in f.name.lower()],
    )
    monkeypatch.setattr(agent_desktop, "click", lambda ref, headed=False: (actions.append(("click", ref)) or True, ""))
    monkeypatch.setattr(agent_desktop, "type_text", lambda ref, text, headed=False: (actions.append(("type", text)) or True, ""))
    monkeypatch.setattr(agent_desktop, "press", lambda combo, app=None, headed=False: (actions.append(("press", combo, app)) or True, ""))
    return actions


def test_message_is_typed_into_the_app_and_sent(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.integrations import app_chat

    actions = _app_screen(monkeypatch, [agent_desktop.DesktopElement("@s:e9", "Ask Codex anything", "textfield")])
    ok, error = app_chat.send(app_chat.resolve("codex"), "fix the build\nthen run tests")
    assert ok, error
    assert actions == [
        ("click", "@s:e9"), ("type", "fix the build"), ("press", "shift+return", "Codex"),
        ("type", "then run tests"), ("press", "return", "Codex"),
    ]


def test_no_message_box_means_nothing_is_typed(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.integrations import app_chat

    two = [agent_desktop.DesktopElement("@s:e1", "Search", "textfield"), agent_desktop.DesktopElement("@s:e2", "Find", "textfield")]
    actions = _app_screen(monkeypatch, two)
    ok, error = app_chat.send(app_chat.resolve("agy"), "hello")
    assert not ok and "message box" in error and "/openantigravity" in error
    assert actions == []


def test_reply_is_the_text_that_appeared_after_sending() -> None:
    from pocket_desk_agent.integrations.app_chat import new_text

    assert new_text("Hi\nOld reply", "Hi\nOld reply\nfix the build\nDone, 3 files changed.") == "fix the build\nDone, 3 files changed."
    assert new_text("a\nb\nlast seen line", "b\nlast seen line\nNew answer") == "New answer"


def test_reply_waits_while_an_approval_prompt_is_showing(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.integrations import app_chat

    window = ["before"]
    clock = [0.0]
    prompt_showing = [True]
    updates = []
    script = iter(["before\nWorking…", "before\nWorking…", "before\nWorking…", "before\nWorking…\nDone."] + ["before\nWorking…\nDone."] * 20)

    monkeypatch.setattr(agent_desktop, "last_text", lambda app, max_chars=6000: window[0])

    async def fake_sleep(secs):
        clock[0] += secs
        window[0] = next(script)
        if clock[0] > 12:
            prompt_showing[0] = False  # the user answered the approval

    async def check_prompts():
        return prompt_showing[0]

    async def on_text(text):
        updates.append(text)

    reply, status = asyncio.run(app_chat.follow_reply(
        app_chat.resolve("claude"), "before", on_text=on_text, check_prompts=check_prompts,
        sleep=fake_sleep, clock=lambda: clock[0], quiet_secs=9,
    ))
    assert status == "completed" and reply == "Working…\nDone."
    assert updates == ["Working…", "Working…\nDone."]


def test_agents_report_counts_an_installed_app_as_available() -> None:
    from pocket_desk_agent.handlers import agents

    infos = [
        tools.ToolInfo("codex", "Codex command line", False, "", "Comes with the Codex app"),
        tools.ToolInfo("claudecode", "Claude Code (Agent SDK)", False, "", "pip install claude-agent-sdk"),
        tools.ToolInfo("claude", "Claude Code command line", False, "", "Install Claude Code"),
        tools.ToolInfo("agy", "Antigravity command line", False, "", "Install agy"),
        tools.ToolInfo("agentdesktop", "agent-desktop", True, "x", ""),
    ]
    text = agents.agents_report({"claude": True, "codex": True, "antigravity": False}, infos, True)
    assert "✅ Claude app: /appsend claude" in text
    assert "✅ Codex app: /appsend codex" in text
    assert "➖ Antigravity app not found" in text
    assert "missing" not in text.lower()
    # With the app but without agent-desktop, it says what to add.
    text = agents.agents_report({"claude": False, "codex": True, "antigravity": False}, infos, False)
    assert "🟡 Codex app is installed; install agent-desktop" in text


def test_codex_without_its_command_line_points_to_the_app(monkeypatch) -> None:
    from pocket_desk_agent.handlers import agents

    monkeypatch.setattr(tools, "desktop_apps", lambda: {"codex": True, "claude": False, "antigravity": False})
    message = agents._missing_message(agents.CODEX)
    assert "/appsend codex" in message and "isn't installed" not in message
    monkeypatch.setattr(tools, "desktop_apps", lambda: {"codex": False, "claude": False, "antigravity": False})
    assert agents._missing_message(agents.CODEX) == agents._INSTALL[agents.CODEX]


# ── Command audit ──────────────────────────────────────────────────────
def test_retired_commands_are_hidden_but_still_answer() -> None:
    from pocket_desk_agent.command_map import COMMAND_REGISTRY, RETIRED_COMMANDS, find_handler
    from pocket_desk_agent.handlers.core import get_bot_commands

    current = [name for name, _h, _d in COMMAND_REGISTRY]
    assert len(current) == len(set(current)) <= 100, "every command fits Telegram's list, once"
    shown = {c.command for c in get_bot_commands()}
    for name, handler, replacement in RETIRED_COMMANDS:
        assert name not in shown and name not in current
        assert find_handler(name) is handler
        assert replacement.startswith("/")
        assert find_handler(replacement.split()[0].lstrip("/")) is not None, f"{replacement} must exist"


def test_a_retired_name_says_what_replaced_it_then_runs() -> None:
    from pocket_desk_agent.handlers.shortcuts import retired

    ran, said = [], []

    async def old_handler(update, context):
        ran.append(True)

    async def reply_text(text, **kw):
        said.append(text)

    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply_text))
    asyncio.run(retired("listschedules", "/schedules", old_handler)(update, SimpleNamespace(args=[])))
    assert ran == [True] and "/listschedules is now /schedules" in said[0]


@pytest.mark.parametrize("args,expected", [
    ([], ("recipelist", [])),
    (["create", "morning"], ("recipecreate", ["morning"])),
    (["add", "wait", "morning", "15s"], ("recipeaddwait", ["morning", "15s"])),
    (["add", "waittext", "morning", "Done"], ("recipeaddwaittext", ["morning", "Done"])),
    (["run", "morning"], ("reciperun", ["morning"])),
    (["delete", "morning"], ("recipedelete", ["morning"])),
])
def test_recipe_command_routes_every_step(monkeypatch, args, expected) -> None:
    from pocket_desk_agent.handlers import shortcuts

    routed = []

    async def fake_route(update, context, command, rest):
        routed.append((command, rest))

    monkeypatch.setattr(shortcuts, "_route", fake_route)
    update = SimpleNamespace(message=SimpleNamespace())
    asyncio.run(shortcuts.recipe_command(update, SimpleNamespace(args=args)))
    assert routed == [expected]


def test_remote_stop_and_status_are_subcommands(monkeypatch) -> None:
    from pocket_desk_agent.handlers import remote

    called = []

    async def stop(update, context):
        called.append("stop")

    async def info(update, context):
        called.append("status")

    monkeypatch.setattr(remote, "stopremote_command", stop)
    monkeypatch.setattr(remote, "remoteinfo_command", info)
    update = SimpleNamespace(message=SimpleNamespace(), effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1))
    asyncio.run(remote.remote_command(update, SimpleNamespace(args=["stop"])))
    asyncio.run(remote.remote_command(update, SimpleNamespace(args=["status"])))
    assert called == ["stop", "status"]


def test_pasteimage_on_an_album_pastes_the_album(monkeypatch) -> None:
    from pocket_desk_agent.handlers import system

    monkeypatch.setattr(system.platform, "system", lambda: "Windows")
    called = []

    async def album(update, context):
        called.append("album")

    monkeypatch.setattr(system, "pasteimages_command", album)
    message = SimpleNamespace(reply_to_message=SimpleNamespace(media_group_id="g1"))
    asyncio.run(system.pasteimage_command(SimpleNamespace(message=message, effective_user=SimpleNamespace(id=1)), SimpleNamespace(args=[])))
    assert called == ["album"]


def test_menu_buttons_only_name_current_commands() -> None:
    from pocket_desk_agent.command_map import COMMAND_REGISTRY
    from pocket_desk_agent.handlers import menu

    current = {name for name, _h, _d in COMMAND_REGISTRY}
    stale = {item.command for area in menu.AREAS for item in area.items} - current
    assert not stale, stale


# ── DeskDive and setup ─────────────────────────────────────────────────
def test_deskdive_runs_with_documented_flags_and_stop_ends_our_run(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent.integrations import deskdive

    seen = tmp_path / "argv.txt"
    script = tmp_path / "fake_deskdive.py"
    script.write_text(
        "import sys, time\n"
        f"open({str(seen)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
        "time.sleep(30)\n"
    )
    monkeypatch.setattr(tools, "which", lambda name: sys.executable)
    monkeypatch.setattr(tools, "checked_argv", lambda exe, args: [sys.executable, str(script), *args])

    async def scenario():
        running = asyncio.create_task(deskdive.run_task("-rf everything"))
        for _ in range(250):
            if deskdive.running() and seen.exists() and seen.read_text():
                break
            await asyncio.sleep(0.02)
        assert deskdive.running()
        assert await deskdive.stop() == "DeskDive stopped."
        await asyncio.wait_for(running, 10)
        assert not deskdive.running()

    asyncio.run(scenario())
    argv = seen.read_text()
    assert argv == "run --text-only --prompt=-rf everything"  # the task can't become an option
    assert asyncio.run(deskdive.stop()) == "DeskDive isn't running a task from here."


def test_appsend_accepts_any_app_name() -> None:
    from pocket_desk_agent.integrations import app_chat

    spec = app_chat.any_app("Notepad")
    assert spec.app == "Notepad" and spec.box_names == ()
    assert app_chat.any_app("--help") is None and app_chat.any_app("") is None


def test_setup_reports_agents_and_installs_nothing_without_a_yes(monkeypatch, capsys) -> None:
    from pocket_desk_agent import cli

    monkeypatch.setattr(tools, "desktop_apps", lambda: {"claude": True, "codex": True, "antigravity": True})
    monkeypatch.setattr(tools, "find_codex", lambda: r"C:\Users\me\AppData\Local\OpenAI\Codex\bin\abc\codex.exe")
    monkeypatch.setattr(tools, "claude_sdk_available", lambda: False)
    monkeypatch.setattr(tools, "find_claude_cli", lambda: None)
    monkeypatch.setattr(tools, "find_agy", lambda: None)
    monkeypatch.setattr(tools, "which", lambda name: None)
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: ran.append(a))
    cli._ensure_coding_agents(interactive=False)
    out = capsys.readouterr().out
    assert "Codex desktop app: found" in out and r"bin\abc\codex.exe" in out
    assert "Claude Code (Agent SDK): not installed" in out
    assert "--force-renderer-accessibility" in out
    assert "DeskDive" in out and "doesn't install it" in out
    assert ran == []
