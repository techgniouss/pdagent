"""Chat, buttons and files: what the December audit found."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from pocket_desk_agent.handlers import _shared, core, filesystem


class Message:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.message_id = 1
        self.replies: list[str] = []

    async def reply_text(self, text: str, **_kwargs):
        self.replies.append(text)


class Bot:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id=None, text="", **_kwargs):
        self.sent.append(text)

    async def send_chat_action(self, **_kwargs):
        pass


def make_update(message: Message, user_id: int = 7):
    return SimpleNamespace(
        message=message, effective_message=message,
        effective_user=SimpleNamespace(id=user_id), effective_chat=SimpleNamespace(id=user_id),
    )


def test_a_list_button_keeps_its_meaning_and_its_owner() -> None:
    lists = _shared.RememberedLists(ttl_secs=100, keep=2)
    first = lists.add(1, ["a", "b"])
    second = lists.add(1, ["c"])
    assert lists.item(1, first, "1") == "b"
    assert lists.item(1, second, "0") == "c"
    assert lists.item(2, first, "0") is None
    for wrong in ("9", "-1", "x", None):
        assert lists.item(1, first, wrong) is None
    lists.add(1, ["d"])
    assert lists.item(1, first, "0") is None  # only the newest are kept


def test_an_ai_answer_does_not_hold_up_the_bot(monkeypatch) -> None:
    order: list[str] = []

    async def scenario() -> None:
        release = asyncio.Event()

        async def slow(*_args, **_kwargs):
            order.append("asked")
            await release.wait()
            return "answer"

        monkeypatch.setattr(core.ai_router, "send_message", slow)
        monkeypatch.setattr(core.ai_router, "configured_providers", lambda _uid: ["x"])
        monkeypatch.setattr(core, "_get_gemini_auth_context", lambda _uid: (None, None))
        message, second = Message("hello"), Message("again")
        context = SimpleNamespace(bot=Bot(), args=[], user_data={})
        task = await asyncio.wait_for(core.handle_message(make_update(message), context), 2)
        later = await core.handle_message(make_update(second), context)
        await asyncio.sleep(0.05)
        assert order == ["asked"]  # the second question waits its turn
        assert message.replies == []
        release.set()
        await asyncio.gather(task, later)
        assert message.replies == ["answer"] and second.replies == ["answer"]

    asyncio.run(scenario())


def test_a_failed_background_answer_is_reported() -> None:
    bot = Bot()

    async def fails() -> None:
        raise ValueError("no luck")

    async def scenario() -> None:
        await _shared.run_beside(make_update(Message()), SimpleNamespace(bot=bot), "AI chat", "ai", fails)

    asyncio.run(scenario())
    assert "no luck" in bot.sent[0]


def test_a_cleared_chat_stays_cleared_while_an_answer_arrives() -> None:
    from pocket_desk_agent.ai_router import AIRouter
    from pocket_desk_agent.nvidia_client import ProviderResult

    class Gemini:
        history: list[str] = []

        def clear_session(self, _uid):
            self.history = []

    gemini = Gemini()
    router = AIRouter(gemini, SimpleNamespace(clear_session=lambda _uid: None), None)

    async def answers(user_id, *_args, **_kwargs):
        router.clear_session(user_id)
        gemini.history = ["old question", "late answer"]
        return "", ProviderResult(text="late answer")

    router._ask = answers
    asyncio.run(router.ask(7, "hi", None))
    assert gemini.history == []


def test_enhance_never_copies_an_error(monkeypatch) -> None:
    from pocket_desk_agent.nvidia_client import ProviderResult

    async def fails(*_args, **_kwargs):
        return "", ProviderResult(text="Every AI failed", is_retryable_error=True)

    monkeypatch.setattr(core.ai_router, "configured_providers", lambda _uid: ["x"])
    monkeypatch.setattr(core.ai_router, "ask", fails)
    monkeypatch.setattr(core, "_get_gemini_auth_context", lambda _uid: (None, None))
    message = Message()

    async def scenario() -> None:
        context = SimpleNamespace(bot=Bot(), args=["make", "it", "better"], user_data={})
        await (await core.enhance_command(make_update(message), context))

    asyncio.run(scenario())
    assert message.replies == ["Every AI failed"]


def test_an_expired_tap_still_does_its_job(monkeypatch) -> None:
    from pocket_desk_agent.handlers import callbacks

    seen: list[str] = []

    async def handled(_update, _context):
        seen.append("yes")
        return True

    async def too_old(*_args, **_kwargs):
        raise BadRequest("Query is too old and response timeout expired or query id is invalid")

    monkeypatch.setattr(callbacks, "handle_gemini_callback", handled, raising=False)
    first = next(name for name in callbacks.button_callback.__code__.co_names if name.startswith("handle_gemini"))
    monkeypatch.setattr(callbacks, first, handled)
    query = SimpleNamespace(data="x", answer=too_old, from_user=SimpleNamespace(id=7), message=SimpleNamespace(chat_id=7))
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7))
    asyncio.run(callbacks.button_callback(update, SimpleNamespace(bot=Bot(), user_data={})))
    assert seen == ["yes"]


def test_getfile_number_means_the_item_that_was_shown(monkeypatch, tmp_path: Path) -> None:
    from pocket_desk_agent.file_manager import FileManager

    (tmp_path / "b.txt").write_text("b")
    manager = FileManager()
    manager.approved_dirs = [tmp_path]
    monkeypatch.setattr(filesystem, "file_manager", manager)
    sent: list[str] = []

    async def send(_update, _context, path: Path) -> None:
        sent.append(path.name)

    monkeypatch.setattr(filesystem, "_send_requested_file", send)

    async def scenario() -> None:
        await filesystem._show_getfile_folder(make_update(Message()), 7, tmp_path)
        (tmp_path / "a.txt").write_text("a")  # arrives after the list was shown
        assert await filesystem.check_getfile_selection(make_update(Message("1")), SimpleNamespace(args=[]))

    asyncio.run(scenario())
    assert sent == ["b.txt"]


def test_long_file_names_still_fit_one_message(tmp_path: Path) -> None:
    for index in range(60):
        (tmp_path / f"{index:02d}{'x' * 150}.txt").write_text("")
    text, shown = filesystem._render_getfile_browser(tmp_path)
    assert len(text) < 4096
    assert f"{60 - len(shown)} more item(s) not shown" in text


def test_find_takes_wildcards_and_plain_words(tmp_path: Path) -> None:
    from pocket_desk_agent.file_manager import FileManager

    for name in ("one.py", "two.txt", "pyramid.txt"):
        (tmp_path / name).write_text("")
    manager = FileManager()
    manager.approved_dirs = [tmp_path]
    manager.get_current_dir = lambda _uid: tmp_path
    found = manager.search_files(7, "*.py")[1]
    assert "one.py" in found and "pyramid" not in found
    assert "pyramid.txt" in manager.search_files(7, "py")[1]


def test_sign_in_files_of_other_tools_are_out_of_reach(monkeypatch, tmp_path: Path) -> None:
    from pocket_desk_agent.file_manager import FileManager

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in (".claude/.credentials.json", ".codex/auth.json", ".cloudflared/cert.pem", ".config/gh/hosts.yml"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret")
    settings = tmp_path / ".claude" / "settings.json"
    settings.write_text("{}")
    manager = FileManager()
    manager.approved_dirs = [tmp_path]
    for name in (".claude/.credentials.json", ".codex/auth.json", ".cloudflared/cert.pem", ".config/gh/hosts.yml"):
        assert not manager._is_safe_path(tmp_path / name), name
    assert manager._is_safe_path(settings)


def test_bot_token_in_an_api_address_is_masked() -> None:
    from pocket_desk_agent.log_redaction import redact_secrets

    token = "1234567890:" + "A" * 35
    assert token not in redact_secrets(f"https://api.telegram.org/bot{token}/getUpdates")


def test_editing_to_the_same_text_is_no_error() -> None:
    from pocket_desk_agent.telegram_safe import is_not_modified_error

    assert is_not_modified_error(BadRequest("Message is not modified: specified new message content is the same"))
    assert not is_not_modified_error(BadRequest("Chat not found"))


def test_force_close_button_fits_for_any_app() -> None:
    from pocket_desk_agent.handlers.system import offer_force_close

    data = offer_force_close(7, "start_menu:" + "x" * 90).inline_keyboard[0][0].callback_data
    assert len(data.encode()) <= 64
    assert _shared.app_forceclose_options[7]["token"] == data.partition(":")[2]


@pytest.mark.parametrize(("typed", "expected"), [("build", 1), ("android", 0), ("rel", 2), ("b", None), ("", None)])
def test_build_names_match_exactly_before_partly(typed: str, expected) -> None:
    from pocket_desk_agent.handlers.build import _match_name

    assert _match_name(typed, ["android:build", "build", "release"]) == expected


def test_videos_and_voice_notes_are_saved(monkeypatch, tmp_path: Path) -> None:
    from pocket_desk_agent.file_manager import FileManager
    from pocket_desk_agent.handlers import pc_tools

    manager = FileManager()
    manager.approved_dirs = [tmp_path]
    manager.get_current_dir = lambda _uid: tmp_path
    monkeypatch.setattr(_shared, "file_manager", manager)

    class Voice:
        file_size = 10
        mime_type = "audio/ogg"

        async def get_file(self):
            async def download(custom_path):
                Path(custom_path).write_bytes(b"x")

            return SimpleNamespace(download_to_drive=download)

    message = Message()
    message.document = None
    message.voice = Voice()

    async def scenario() -> None:
        update = make_update(message)
        await (await pc_tools.handle_document_upload(update, SimpleNamespace(bot=Bot())))

    asyncio.run(scenario())
    saved = list(tmp_path.iterdir())
    assert len(saved) == 1 and saved[0].suffix == ".ogg"
    assert "Saved" in message.replies[0]


def test_a_saved_command_cannot_hide_behind_a_built_in_one() -> None:
    from pocket_desk_agent.handlers import custom_commands

    message = Message()
    asyncio.run(custom_commands.savecommand_command(make_update(message), SimpleNamespace(args=["Screenshot"])))
    assert "own commands" in message.replies[0]
    assert 7 not in _shared.recording_sessions


def test_starting_a_second_recording_keeps_the_first() -> None:
    from pocket_desk_agent.handlers import custom_commands

    _shared.recording_sessions[7] = {"command_name": "first", "actions": ["x"]}
    try:
        message = Message()
        asyncio.run(custom_commands.savecommand_command(make_update(message), SimpleNamespace(args=["second_one"])))
        assert "first" in message.replies[0]
        assert _shared.recording_sessions[7]["command_name"] == "first"
    finally:
        _shared.recording_sessions.pop(7, None)


def test_a_recording_ends_after_ten_quiet_minutes(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(_shared.time, "time", lambda: now[0])
    _shared.recording_sessions[7] = {"command_name": "mine", "actions": [], "started_at": now[0]}
    now[0] += 500
    assert _shared.record_action_if_active(7, "hotkey", ["a"])
    now[0] += 500  # over ten minutes since the start, not since the last step
    assert _shared.end_expired_recordings() == []
    now[0] += 200
    assert _shared.end_expired_recordings() == [(7, "mine")]
    assert 7 not in _shared.recording_sessions
