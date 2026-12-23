"""Fixes from the final review of PR 25."""
import asyncio
import time
import types
from types import SimpleNamespace

import pytest

from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import _shared, menu
from pocket_desk_agent.rate_limiter import rate_limiter


class _Msg:
    def __init__(self, text=""):
        self.text = text
        self.chat = SimpleNamespace(id=5)
        self.chat_id = 5

    async def reply_text(self, text, **kwargs):
        return None


def test_a_button_tap_abandons_a_waiting_menu_prompt(monkeypatch) -> None:
    monkeypatch.setattr(Config, "AUTHORIZED_USER_IDS", [1])
    monkeypatch.setattr(Config, "ALLOW_GROUP_CHATS", False)
    rate_limiter._hits.clear()

    async def button_callback(update, context):
        return None

    menu.pending_menu_input[1] = ("typeenter", time.time())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=500, type="private"),
        effective_message=None,
        message=None,
        callback_query=SimpleNamespace(data="menu:r:screen:0"),
    )
    asyncio.run(_shared.safe_command(button_callback)(update, SimpleNamespace(bot=None)))
    # Otherwise the next chat message would be typed into the PC.
    assert 1 not in menu.pending_menu_input


def test_menu_input_keeps_newlines_and_spacing(monkeypatch) -> None:
    seen = {}

    async def fake_handler(update, context):
        seen["text"] = update.message.text
        seen["args"] = list(context.args)

    monkeypatch.setattr(menu, "_handler_for", lambda command: fake_handler)
    monkeypatch.setattr("pocket_desk_agent.rate_limiter.rate_limiter.check", lambda *a: True)

    async def chat_action(**kwargs):
        return None

    context = SimpleNamespace(args=None, bot=SimpleNamespace(send_chat_action=chat_action))
    menu.pending_menu_input[3] = ("recipeaddwaittext", time.time(), ("myrecipe",))
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=3),
        effective_chat=SimpleNamespace(id=5),
        message=_Msg("Line one\nLine  two"),
    )
    assert asyncio.run(menu.consume_menu_input(update, context)) is True
    assert seen["text"] == "/recipeaddwaittext myrecipe Line one\nLine  two"
    assert seen["args"] == ["myrecipe", "Line", "one", "Line", "two"]


def test_openclaude_restores_and_activates_the_window(monkeypatch) -> None:
    from pocket_desk_agent.handlers import claude

    calls = []
    window = SimpleNamespace(
        isMinimized=True,
        restore=lambda: calls.append("restore"),
        activate=lambda: calls.append("activate"),
    )
    monkeypatch.setattr(claude, "launch_claude_desktop", lambda: (window, "Claude desktop app is now in front."))
    monkeypatch.setattr(claude.time, "sleep", lambda _s: None)
    found, message = claude.open_claude_in_front()
    assert found is window and calls == ["restore", "activate"]
    assert "in front" in message


def test_openclaude_says_so_when_windows_refuses_focus(monkeypatch) -> None:
    from pocket_desk_agent.handlers import claude

    def refuse():
        raise RuntimeError("SetForegroundWindow failed")

    window = SimpleNamespace(isMinimized=False, restore=lambda: None, activate=refuse)
    monkeypatch.setattr(claude, "launch_claude_desktop", lambda: (window, "Claude desktop app is now in front."))
    monkeypatch.setattr(claude.time, "sleep", lambda _s: None)
    _, message = claude.open_claude_in_front()
    assert "didn't let me" in message


def test_bad_config_values_do_not_end_the_input_loop(monkeypatch) -> None:
    from pocket_desk_agent.remote import input_bridge
    from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession

    monkeypatch.setitem(__import__("sys").modules, "pyautogui", types.SimpleNamespace(FailSafeException=RuntimeError))
    session = RemoteSession.create(user_id=81, chat_id=1, port=0, fps=10, quality=60, max_width=1280)
    try:
        dispatch = input_bridge.InputDispatcher(session)
        assert dispatch.apply({"type": "config", "fps": "abc"}) is None
        assert dispatch.apply({"type": "config", "monitor": "x"}) is None
        assert dispatch.apply({"type": "ping", "t": 1})["type"] == "pong"
    finally:
        ACTIVE_SESSIONS.pop(81, None)


def test_auto_quality_changes_do_not_force_a_full_frame() -> None:
    pytest.importorskip("PIL")
    pytest.importorskip("xxhash")
    from pocket_desk_agent.remote import capture
    from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession

    session = RemoteSession.create(user_id=82, chat_id=1, port=0, fps=30, quality=60, max_width=1280)
    pixels = bytes(32 * 18 * 4)
    monitor = {"left": 0, "top": 0, "width": 32, "height": 18}

    class _Ctx:
        monitors = [monitor, monitor]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def grab(self, _m):
            return types.SimpleNamespace(bgra=pixels, size=(32, 18))

    screen = types.SimpleNamespace(mss=lambda: _Ctx())

    async def scenario():
        frames = []
        async for jpeg in capture.frame_iter(session):
            frames.append(jpeg)
            session.adapt_quality(congested=True)  # link backs up after every frame
            if len(frames) == 4:
                session.torn_down = True
        return frames

    original = capture._try_import_mss
    capture._try_import_mss = lambda: screen
    try:
        frames = asyncio.run(scenario())
    finally:
        capture._try_import_mss = original
        ACTIVE_SESSIONS.pop(82, None)
    assert [bool(f) for f in frames] == [True, False, False, False]


def test_delete_from_the_list_asks_only_once(monkeypatch) -> None:
    from pocket_desk_agent.handlers import list_buttons

    ran = []

    async def fake_run(command, args, **kwargs):
        ran.append((command, args))

    monkeypatch.setattr(menu, "_run_command", fake_run)
    monkeypatch.setattr(list_buttons._lists, "item", lambda user_id, list_id, raw: "quick_reply")
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=4),
        callback_query=SimpleNamespace(data=f"{list_buttons.LIST_PREFIX}:cd:0", message=_Msg()),
    )
    assert asyncio.run(list_buttons.handle_list_callback(update, SimpleNamespace(bot=None))) is True
    # /deletecommand shows its own Delete / Cancel buttons.
    assert ran == [("deletecommand", ["quick_reply"])]
