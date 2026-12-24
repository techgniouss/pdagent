"""Coding agents: replies that must arrive, stops that must stop, and what agents may see."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.error import RetryAfter

from pocket_desk_agent.handlers import agents, screen_agents
from pocket_desk_agent.integrations import app_chat, approvals, claude_code, claude_remote, screen_agents as sa, tools
from pocket_desk_agent.integrations.base import SessionInfo, TurnResult

FAKES = Path(__file__).parent / "fakes"


class _Bot:
    def __init__(self, edit_errors=()):
        self.sent, self.edits, self.edit_errors, self._next = [], [], list(edit_errors), 100

    async def send_message(self, chat_id, text, **kwargs):
        self._next += 1
        self.sent.append({"text": text, **kwargs})
        return SimpleNamespace(message_id=self._next)

    async def edit_message_text(self, chat_id=None, message_id=None, text="", **kwargs):
        if self.edit_errors:
            raise self.edit_errors.pop(0)
        self.edits.append(text)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    from pocket_desk_agent import app_paths

    monkeypatch.setattr(app_paths, "app_path", lambda *parts, **kw: tmp_path.joinpath(*parts))
    monkeypatch.setattr(agents, "_saved_sessions", None)
    monkeypatch.setattr(agents, "_RETRY_SECS", 0)
    monkeypatch.setattr(agents, "_cwd", lambda _user: str(tmp_path))
    agents._state.clear()
    yield
    agents._state.clear()
    approvals._pending.clear()


def _fake(monkeypatch, script):
    monkeypatch.setattr(tools, "which", lambda name: sys.executable)
    monkeypatch.setattr(tools, "checked_argv", lambda exe, args: [sys.executable, str(FAKES / script), *args])


async def _quiet(*_a):
    return None


def _update(text):
    return SimpleNamespace(message=SimpleNamespace(text=text))


# ── text and replies ───────────────────────────────────────────────────
def test_a_prompt_on_the_next_line_is_passed_once() -> None:
    assert agents._raw_args(_update("/codex\nfix the bug"), "codex") == "fix the bug"
    assert agents._raw_args(_update("/codex\nfix the bug\nin app.py please"), "codex") == "fix the bug\nin app.py please"
    assert agents._raw_args(_update("/codex"), "codex") == ""
    assert screen_agents._raw_task(_update("/freefall\nopen notepad"), "freefall", 0) == "open notepad"
    assert screen_agents._raw_task(_update("/freefall preview\nopen  notepad"), "freefall", 1) == "open  notepad"


@pytest.mark.parametrize("errors, opened, where", [
    ([RetryAfter(0)], True, "edits"),  # flood control: wait, then edit
    ([RuntimeError("message to edit not found")], True, "sent"),  # the user deleted it
    ([], False, "sent"),  # it was never shown
])
def test_the_final_reply_always_arrives(monkeypatch, errors, opened, where) -> None:
    sleep = asyncio.sleep
    monkeypatch.setattr(agents.asyncio, "sleep", lambda _secs: sleep(0))
    bot = _Bot(errors)

    async def scenario():
        live = agents.LiveMessage(bot, 1, "Codex")
        if opened:
            await live.open()
        await live.finish(TurnResult(session_id="s", text="All tests pass."))

    asyncio.run(scenario())
    texts = bot.edits if where == "edits" else [m["text"] for m in bot.sent]
    assert "All tests pass." in texts[-1]


def test_a_fixed_footer_is_not_taken_for_the_reply() -> None:
    before = "Hi\nClaude can make mistakes."
    after = "Hi\nfix it\nDone.\nClaude can make mistakes."
    assert app_chat.new_text(before, after) == "fix it\nDone."
    assert app_chat.new_text(before, before) == ""


# ── stopping ───────────────────────────────────────────────────────────
def test_stop_while_codex_is_still_starting_is_kept(monkeypatch) -> None:
    from pocket_desk_agent.integrations.codex import CodexBackend

    _fake(monkeypatch, "fake_codex_app_server.py")
    monkeypatch.setenv("FAKE_SLOW_START", "0.5")

    async def scenario():
        backend = CodexBackend()
        try:
            running = asyncio.create_task(
                backend.run("run the tests", cwd=".", session_id=None, on_text=_quiet, approve=_quiet, user_id=1))
            await asyncio.sleep(0.1)
            other = await backend.stop_running(2)
            mine = await backend.stop_running(1)
            return other, mine, await asyncio.wait_for(running, 10)
        finally:
            await backend.close()

    other, mine, result = asyncio.run(scenario())
    assert other is False, "someone else's stop leaves this turn alone"
    assert mine is True and result.status == "interrupted" and result.text == ""


def test_stopping_antigravity_ends_a_turn_that_waits_for_an_answer(monkeypatch) -> None:
    from pocket_desk_agent.integrations.antigravity_acp import AntigravityBackend

    _fake(monkeypatch, "fake_agy_acp.py")
    bot = _Bot()

    async def scenario():
        backend = AntigravityBackend()
        monkeypatch.setattr(agents, "_backend", lambda _key: backend)
        try:
            turn = asyncio.create_task(agents._run_turn(bot, agents.AGY, 1, 1, "clean the build"))
            agents._get(1, agents.AGY).task = turn
            while not approvals.pending_count():
                await asyncio.sleep(0.02)
            replies = []

            async def reply(text):
                replies.append(text)

            update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=SimpleNamespace(reply_text=reply))
            await agents._stop(update, SimpleNamespace(bot=bot), agents.AGY)
            await asyncio.wait_for(turn, 5)
            return replies
        finally:
            await backend.close()

    assert asyncio.run(scenario()) == ["Asked it to stop."]
    assert any("was stopped" in text for text in bot.edits)


def test_new_during_a_turn_stays_new(monkeypatch) -> None:
    async def run(prompt, **kwargs):
        agents._set_session(1, agents.CODEX, None)  # the user taps New meanwhile
        return TurnResult(session_id="old", text="ok")

    monkeypatch.setattr(agents, "_backend", lambda _key: SimpleNamespace(run=run))
    agents._set_session(1, agents.CODEX, "old")
    asyncio.run(agents._run_turn(_Bot(), agents.CODEX, 1, 1, "hi"))
    assert agents._get(1, agents.CODEX).session_id is None


def test_a_conversation_keeps_its_folder_after_a_restart(monkeypatch, tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    used = []

    async def run(prompt, cwd, session_id, **kwargs):
        used.append((cwd, session_id))
        return TurnResult(session_id="s1", text="ok")

    monkeypatch.setattr(agents, "_backend", lambda _key: SimpleNamespace(run=run))
    monkeypatch.setattr(agents, "_cwd", lambda _user: str(project))
    asyncio.run(agents._run_turn(_Bot(), agents.CLAUDE, 1, 1, "hi"))
    agents._state.clear()
    monkeypatch.setattr(agents, "_saved_sessions", None)
    monkeypatch.setattr(agents, "_cwd", lambda _user: str(tmp_path))
    bot = _Bot()
    asyncio.run(agents._run_turn(bot, agents.CLAUDE, 1, 1, "go on"))
    assert used == [(str(project), None), (str(project), "s1")]
    assert "This conversation works in" in bot.edits[-1]


def test_an_older_thread_list_is_refused() -> None:
    state = agents._get(1, agents.CODEX)
    state.listed, state.list_id = [SessionInfo("a", "A")], "new"
    shown = []

    async def edit(text, **_k):
        shown.append(text)

    def tap(data):
        return SimpleNamespace(callback_query=SimpleNamespace(data=data, edit_message_text=edit), effective_user=SimpleNamespace(id=1))

    asyncio.run(agents.handle_agent_callback(tap("agt:cdx:t:0:old"), None))
    assert "out of date" in shown[-1] and state.session_id is None
    asyncio.run(agents.handle_agent_callback(tap("agt:cdx:t:0:new"), None))
    assert state.session_id == "a"


# ── Codex ──────────────────────────────────────────────────────────────
def _codex_turn(prompt, session_id=None):
    from pocket_desk_agent.integrations.codex import CodexBackend

    async def scenario():
        backend = CodexBackend()
        try:
            return await backend.run(prompt, cwd=".", session_id=session_id, on_text=_quiet, approve=_quiet)
        finally:
            await backend.close()

    return asyncio.run(scenario())


def test_codex_says_why_a_turn_failed(monkeypatch) -> None:
    _fake(monkeypatch, "fake_codex_app_server.py")
    result = _codex_turn("fail", session_id="thr_a")
    assert result.status == "failed" and result.notes == ["You've hit your usage limit."]


def test_agents_do_not_get_the_bots_keys(monkeypatch) -> None:
    _fake(monkeypatch, "fake_codex_app_server.py")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-token")
    assert _codex_turn("show the token").text == "token=none"


def test_codex_works_again_after_a_failed_start(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent.integrations.codex import CodexBackend
    from pocket_desk_agent.integrations.rpc import RpcError

    _fake(monkeypatch, "fake_codex_app_server.py")
    monkeypatch.setenv("FAKE_FAIL_ONCE", str(tmp_path / "failed"))

    async def scenario():
        backend = CodexBackend()
        try:
            with pytest.raises(RpcError, match="still updating"):
                await backend.list_sessions()
            return await backend.list_sessions()
        finally:
            await backend.close()

    assert len(asyncio.run(scenario())) == 2


def test_an_app_copy_that_moved_is_looked_up_again(monkeypatch, tmp_path) -> None:
    old, new = tmp_path / "old.exe", tmp_path / "new.exe"
    old.touch()
    copies = [str(old)]
    monkeypatch.setattr(tools, "which", lambda name: None)
    monkeypatch.setattr(tools, "_app_copies", lambda patterns: list(copies))
    monkeypatch.setattr(tools, "newest_working", lambda paths: paths[0] if paths else None)
    tools.reset_cache()
    assert tools.find_codex() == str(old)
    old.unlink()
    new.touch()
    copies[:] = [str(new)]
    assert tools.find_codex() == str(new)
    tools.reset_cache()


# ── approvals ──────────────────────────────────────────────────────────
def test_a_long_request_is_shown_whole_before_its_buttons() -> None:
    command = "echo " + "x" * 5000 + "; Remove-Item C:\\ -Recurse"
    bot = _Bot()
    asyncio.run(approvals.ask(bot, user_id=1, chat_id=1, app="Claude Code",
                              summary=claude_code.describe_tool("PowerShell", {"command": command}), timeout=0.01))
    *before, buttons = bot.sent
    assert "Remove-Item" in before[-1]["text"] and "reply_markup" not in before[-1]
    assert "This is only the start" in buttons["text"] and len(buttons["text"]) < 4096


def test_the_approval_wait_follows_the_setting_at_once(monkeypatch) -> None:
    async def scenario():
        waiting = asyncio.create_task(approvals.ask(_Bot(), user_id=1, chat_id=1, app="X", summary="y"))
        await asyncio.sleep(0.01)
        left = next(iter(approvals._pending.values())).expires_at - approvals.time.time()
        waiting.cancel()
        return left

    monkeypatch.setenv("APPROVAL_TIMEOUT_MINUTES", "60")
    assert asyncio.run(scenario()) > 3000


def test_a_cancelled_request_and_a_double_tap_leave_a_true_record() -> None:
    bot = _Bot()

    async def scenario():
        waiting = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="X", summary="y"))
        await asyncio.sleep(0.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await asyncio.sleep(0.01)
        stopped = bot.edits[-1]
        waiting = asyncio.create_task(approvals.ask(bot, user_id=1, chat_id=1, app="X", summary="y"))
        await asyncio.sleep(0.01)
        data = bot.sent[-1]["reply_markup"].inline_keyboard[0][0].callback_data
        late = []

        async def edit(text, **_k):
            late.append(text)

        tap = SimpleNamespace(
            callback_query=SimpleNamespace(data=data, message=SimpleNamespace(text="x"), edit_message_text=edit),
            effective_user=SimpleNamespace(id=1),
        )
        for _ in range(2):
            await approvals.handle_approval_callback(tap, SimpleNamespace(bot=bot))
        await waiting
        return stopped, late

    stopped, late = asyncio.run(scenario())
    assert "Stopped before an answer" in stopped and late == []


# ── Remote Control and screen agents ───────────────────────────────────
def test_remote_control_moves_to_the_folder_you_are_in(monkeypatch, tmp_path) -> None:
    _fake(monkeypatch, "fake_claude_remote.py")
    monkeypatch.setattr(tools, "find_claude_cli", lambda: sys.executable)
    other = tmp_path / "other"
    other.mkdir()

    async def scenario():
        await claude_remote.start(5, str(tmp_path), "a")
        first = claude_remote.current(5).process
        await claude_remote.start(5, str(other), "b")
        now = claude_remote.current(5)
        try:
            return first.returncode is not None, now.folder, now.url
        finally:
            await claude_remote.stop_all()

    ended, folder, url = asyncio.run(scenario())
    assert ended and folder == str(other) and url == "https://claude.ai/code/session_abc123"


def test_remote_link_is_read_without_colors() -> None:
    assert claude_remote.find_url("\x1b[36mhttps://claude.ai/code/session_1\x1b[39m") == "https://claude.ai/code/session_1"


def test_a_question_after_a_lot_of_output_still_comes(monkeypatch) -> None:
    code = (
        "import sys\n"
        "for n in (1, 2):\n"
        "    print('é' * 15000); sys.stdout.write(f'Go on {n}? [y/N] '); sys.stdout.flush()\n"
        "    sys.stdin.readline()\n"
        "print('done')\n"
    )
    monkeypatch.setattr(sa, "build_argv", lambda *a: ([sys.executable, "-X", "utf8", "-c", code], {}, ""))
    asked = []

    async def ask(question):
        asked.append(question)
        return True

    text = asyncio.run(asyncio.wait_for(sa.run(sa.FREEFALL, "x", False, ask), 30))
    assert len(asked) == 2 and "done" in text and "\ufffd" not in text


def test_a_restart_stops_the_agents_first(monkeypatch) -> None:
    from pocket_desk_agent import update_install, updater
    from pocket_desk_agent.handlers import remote

    order = []

    async def shutdown(bot):
        order.append(("agents", bot))

    async def teardown(bot=None):
        order.append(("remote", bot))

    def leave(code):
        raise SystemExit(code)

    monkeypatch.setattr(agents, "shutdown", shutdown)
    monkeypatch.setattr(remote, "teardown_all_sessions", teardown)
    monkeypatch.setattr(update_install, "spawn_bot_process", lambda: True)
    monkeypatch.setattr(updater, "_pending_handoff_version", None)
    monkeypatch.setattr(updater.os, "_exit", leave)
    with pytest.raises(SystemExit):
        asyncio.run(updater.restart_bot_after_delay(0, bot="bot"))
    assert order == [("remote", "bot"), ("agents", "bot")]


def test_a_failed_restart_is_reported(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent import update_install, updater
    from pocket_desk_agent.handlers import remote

    monkeypatch.setattr(agents, "shutdown", _quiet)
    monkeypatch.setattr(remote, "teardown_all_sessions", _quiet)
    monkeypatch.setattr(update_install, "spawn_bot_process", lambda: False)
    monkeypatch.setattr(updater, "_pending_handoff_version", None)
    bot = _Bot()
    asyncio.run(updater.restart_bot_after_delay(0, bot=bot, chat_id=1))
    assert "didn't work" in bot.sent[-1]["text"] and (tmp_path / "bot.pid").exists()
