"""Controlling the PC: what the December audit found."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from PIL import Image

from pocket_desk_agent import app_control, automation_utils, desktop_adapters
from pocket_desk_agent.app_catalog import DesktopAppEntry
from pocket_desk_agent.handlers import _shared, smart_plug


def entry(name: str, hints: list[str], aliases: list[str] | None = None) -> DesktopAppEntry:
    return DesktopAppEntry(app_id="t", display_name=name, aliases=aliases or [name],
                           launch_target="", launch_type="exe", process_hints=hints)


def processes(monkeypatch, *names: str) -> None:
    procs = [SimpleNamespace(info={"pid": index, "name": name, "exe": rf"C:\x\{name}"}) for index, name in enumerate(names, 1)]
    monkeypatch.setattr(app_control.psutil, "process_iter", lambda _attrs: iter(procs))
    monkeypatch.setattr(app_control, "_protected_process_ids", set)


@pytest.mark.parametrize(("app", "expected"), [
    (entry("Microsoft Edge", ["msedge"], ["edge"]), [1]),
    (entry("Notepad", ["notepad"]), [3]),
    (entry("Notepad++", ["notepad++"]), [4]),
    (entry("File Explorer", ["explorer"], ["explorer"]), []),
    (entry("Word", ["WINWORD", "word"]), [6]),
])
def test_closing_an_app_never_reaches_a_similar_one(monkeypatch, app, expected) -> None:
    processes(monkeypatch, "msedge.exe", "msedgewebview2.exe", "notepad.exe", "notepad++.exe", "explorer.exe", "WINWORD.EXE")
    assert app_control._find_matching_process_ids(app) == expected


def test_only_the_apps_own_windows_are_closed(monkeypatch) -> None:
    from pocket_desk_agent import window_utils

    titles = {1: "notes.txt - Notepad", 2: "Notepad tips - Google Chrome", 3: "Budget", 4: "Notepad"}
    monkeypatch.setattr(window_utils, "list_open_windows", lambda: [
        SimpleNamespace(handle=handle, title=title) for handle, title in titles.items()])
    monkeypatch.setattr(app_control, "_window_process_id", lambda handle: 50 if handle == 3 else 0)
    assert app_control._find_matching_window_handles(entry("Notepad", ["notepad"]), [50]) == [1, 3, 4]


def test_the_notes_file_is_not_the_claude_app() -> None:
    from pocket_desk_agent.handlers.claude import pick_claude_window_title

    assert pick_claude_window_title(["CLAUDE.md - Notepad"]) is None
    assert pick_claude_window_title(["claude_notes.txt - Notepad", "Claude"]) == "Claude"


@pytest.mark.parametrize(("typed", "keys"), [
    ("ctrl+c", ["ctrl", "c"]), ("ctrl++", ["ctrl", "+"]), ("ctrl+plus", ["ctrl", "+"]), ("+", ["+"]),
    ("win+d", ["win", "d"]), ("Shift+PrtSc", ["shift", "printscreen"])])
def test_hotkeys_are_read(typed, keys) -> None:
    assert automation_utils.map_keys_to_pyautogui(typed) == keys


def test_an_unknown_key_is_an_error_not_a_silent_nothing() -> None:
    with pytest.raises(ValueError, match="contrl"):
        automation_utils.map_keys_to_pyautogui("contrl+c")


def test_a_picture_too_big_for_telegram_becomes_a_jpeg(monkeypatch) -> None:
    image = Image.effect_noise((400, 400), 90)
    assert automation_utils.photo_bytes(image).read(4) == b"\x89PNG"
    monkeypatch.setattr(automation_utils, "_PHOTO_MAX_BYTES", 1000)
    assert automation_utils.photo_bytes(image).read(2) == b"\xff\xd8"


def test_one_scroll_step_is_one_step_of_the_wheel(monkeypatch) -> None:
    monkeypatch.setattr(automation_utils.platform, "system", lambda: "Windows")
    assert automation_utils.wheel_delta(5) == 600 and automation_utils.wheel_delta(-3) == -360
    assert automation_utils.wheel_delta(500) == 500  # saved recordings keep their meaning
    monkeypatch.setattr(automation_utils.platform, "system", lambda: "Linux")
    assert automation_utils.wheel_delta(5) == 5


def test_the_closest_text_is_clicked_first() -> None:
    def score(candidate: str) -> float:
        return automation_utils._score_ocr_candidate(candidate, "save", "save")

    assert score("Save") > score("Save as") > score("Save a copy of this file") > score("Unsaved")


def test_a_window_on_a_second_monitor_keeps_its_place() -> None:
    window = SimpleNamespace(left=-1920, top=-8, width=1000, height=800)
    assert desktop_adapters.window_region(window) == (-1920, -8, 1000, 800)
    window.left = window.top = -32000  # minimized
    assert desktop_adapters.window_region(window) is None


def test_the_clipboard_comes_back_even_when_pasting_fails(monkeypatch) -> None:
    clipboard = ["mine"]
    monkeypatch.setitem(__import__("sys").modules, "pyperclip", SimpleNamespace(
        paste=lambda: clipboard[0], copy=lambda text: clipboard.__setitem__(0, text)))
    monkeypatch.setattr(automation_utils.time, "sleep", lambda _s: None)

    def broken(*_keys):
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        automation_utils._paste_text_via_clipboard(SimpleNamespace(hotkey=broken), "é")
    assert clipboard == ["mine"]


def test_typed_text_keeps_its_line_breaks() -> None:
    message = SimpleNamespace(text="/clipboard one\n\ntwo  three")
    args = message.text.split()[1:]
    assert _shared.raw_argument_text(message, args) == "one\n\ntwo  three"
    message = SimpleNamespace(text="/hotkey ctrl+v a\nb")
    assert _shared.raw_argument_text(message, ["ctrl+v", "a", "b"], skip=1) == "a\nb"
    assert _shared.raw_argument_text(SimpleNamespace(text="a\nb"), ["a", "b"]) == "a\nb"  # typed after a menu button
    assert _shared.raw_argument_text(SimpleNamespace(text="other"), ["a", "b"]) == "a b"


def test_smartclick_is_recorded_without_looking_at_the_screen() -> None:
    from pocket_desk_agent.handlers import automation

    replies: list[str] = []

    async def reply(text, **_kwargs):
        replies.append(text)

    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=7))
    _shared.recording_sessions[7] = {"command_name": "c", "actions": []}
    try:
        asyncio.run(automation.smartclick_command(update, SimpleNamespace(args=["Save", "as"])))
        assert [(a.type, a.args) for a in _shared.recording_sessions[7]["actions"]] == [("smartclick", ["Save as"])]
    finally:
        _shared.recording_sessions.pop(7, None)
    assert len(replies) == 1


def test_a_watcher_sends_no_key_when_its_window_is_not_in_front(monkeypatch) -> None:
    from pocket_desk_agent.handlers import scheduling

    pressed = []
    fake = SimpleNamespace(screenshot=lambda **_kw: "img", press=lambda key: pressed.append(key), FailSafeException=OSError)
    monkeypatch.setitem(__import__("sys").modules, "pyautogui", fake)
    monkeypatch.setattr(scheduling.platform, "system", lambda: "Windows")
    monkeypatch.setattr(scheduling, "_find_permission_target_window", lambda _t: object())
    monkeypatch.setattr(scheduling, "_window_region", lambda _w: (0, 0, 9, 9))
    monkeypatch.setattr(automation_utils, "grab_region", lambda _r: "img")
    monkeypatch.setattr(automation_utils, "find_text_in_image", lambda *_a, **kwargs: [1])

    async def not_in_front(_window):
        return False

    monkeypatch.setattr(scheduling, "_activate_window", not_in_front)
    task = SimpleNamespace(id="t", user_id=7, metadata={"search_text": "x", "hotkey": "enter", "scope": "claude"})
    assert asyncio.run(scheduling._execute_screen_watch(task, None)) == (True, None)
    assert pressed == []


def test_the_plug_command_is_repeated_until_it_works_and_told_once(monkeypatch) -> None:
    sent, told = [], []

    class Plug:
        async def get_status(self):
            return {"state": "ON"}  # says on, though the laptop isn't charging

        async def set_power(self, on):
            sent.append(on)
            return {"confirmed": False, "state": None}

    class Bot:
        async def send_message(self, **kwargs):
            told.append(kwargs["text"])

    async def plug():
        return Plug()

    async def sleep(_secs):
        if len(sent) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(smart_plug, "_get_or_create_plug", plug)
    monkeypatch.setattr(smart_plug, "_bot", Bot())
    monkeypatch.setattr(smart_plug, "_user_id", 7)
    monkeypatch.setattr(smart_plug, "_last_plug_action", None)
    monkeypatch.setattr(smart_plug.psutil, "sensors_battery", lambda: SimpleNamespace(percent=5, power_plugged=False), raising=False)
    monkeypatch.setattr(smart_plug.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(smart_plug._battery_manager_loop())
    assert sent == [True, True, True]
    assert len(told) <= 1


def test_new_battery_limits_from_configure_win_over_old_ones(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(smart_plug, "_STATE_FILE", tmp_path / "autobattery.json")
    for name in ("_enabled", "_high_threshold", "_low_threshold", "_poll_interval", "_user_id"):
        monkeypatch.setattr(smart_plug, name, getattr(smart_plug, name))
    monkeypatch.setattr(smart_plug.Config, "BATTERY_HIGH_THRESHOLD", 85)
    monkeypatch.setattr(smart_plug, "_high_threshold", 90)  # /autobattery high 90
    smart_plug._save_state()
    smart_plug._load_state()
    assert smart_plug._high_threshold == 90
    monkeypatch.setattr(smart_plug.Config, "BATTERY_HIGH_THRESHOLD", 80)  # pdagent configure
    smart_plug._load_state()
    assert smart_plug._high_threshold == 80


def test_agent_desktop_installed_later_is_found_without_a_restart(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent import agent_desktop

    exe = tmp_path / "agent-desktop.exe"
    exe.write_text("")
    now, found = [100.0], [None]
    monkeypatch.setattr(agent_desktop, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(agent_desktop.shutil, "which", lambda _n: found[0])
    monkeypatch.setenv("AGENT_DESKTOP_ENABLED", "auto")
    monkeypatch.delenv("AGENT_DESKTOP_PATH", raising=False)
    agent_desktop.reset_cache()
    assert agent_desktop.find_executable() is None
    found[0] = str(exe)
    assert agent_desktop.find_executable() is None  # looked a moment ago
    now[0] += 61
    assert agent_desktop.find_executable() == exe
    agent_desktop.reset_cache()
