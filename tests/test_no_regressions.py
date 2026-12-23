"""Things that worked in 3.10.1 and have to go on working."""

import os

import pytest

from pocket_desk_agent import app_catalog, app_control, bot_launch, configure, window_utils
from pocket_desk_agent.app_catalog import DesktopAppEntry
from pocket_desk_agent.config import _env_bool
from pocket_desk_agent.window_utils import WindowInfo


# ── Keys ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("key", ["multiply", "add", "decimal", "optionleft", "print", "launchmail", "browserhome"])
def test_every_key_pyautogui_knows_can_be_pressed(key):
    from pocket_desk_agent.automation_utils import map_keys_to_pyautogui

    assert map_keys_to_pyautogui(f"ctrl+{key}") == ["ctrl", key]


# ── On/off settings ─────────────────────────────────────────────────────
@pytest.mark.parametrize("word", ["disabled", "Disable", "none", "never", "off", "FALSE"])
def test_a_word_that_means_off_turns_a_setting_off(monkeypatch, word):
    monkeypatch.setenv("REMOTE_ENABLED", word)
    assert _env_bool("REMOTE_ENABLED", True) is False


# ── Keys the user set in Windows for their own projects ─────────────────
def test_a_coding_agent_keeps_the_users_own_keys_but_not_the_bots(monkeypatch):
    from pocket_desk_agent.integrations import tools

    monkeypatch.setattr(configure, "_env_from_files", {"NVIDIA_API_KEY"})
    monkeypatch.setenv("GOOGLE_API_KEY", "set-in-windows")
    monkeypatch.setenv("NVIDIA_API_KEY", "from-the-bots-file")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("PDAGENT_OPENAI_API_KEY", "sk-x")

    env = tools.child_env(coding_agent=True)

    assert env["GOOGLE_API_KEY"] == "set-in-windows"
    assert not {"NVIDIA_API_KEY", "TELEGRAM_BOT_TOKEN", "PDAGENT_OPENAI_API_KEY"} & set(env)
    assert "GOOGLE_API_KEY" not in tools.child_env()  # the screen agents get none, as before


def test_a_setting_saved_from_telegram_does_not_win_over_the_file_after_a_restart(monkeypatch):
    monkeypatch.setattr(configure, "_env_from_files", set())
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    configure.set_saved_env(NVIDIA_API_KEY="nvapi-saved-from-telegram")

    assert os.environ["NVIDIA_API_KEY"] == "nvapi-saved-from-telegram"
    assert "NVIDIA_API_KEY" not in bot_launch.child_env()


# ── Bringing a window to the front ──────────────────────────────────────
class _User32:
    """Windows that switches only a moment after it was asked."""

    def __init__(self, looks_until_it_switched):
        self.looks = looks_until_it_switched
        self.nudged = False

    def GetForegroundWindow(self):
        self.looks -= 1
        return 7 if self.looks < 0 else 1

    def keybd_event(self, *_args):
        self.nudged = True

    def __getattr__(self, _name):
        return lambda *args: name_ok(args)


def name_ok(_args):
    return 1


def test_a_window_that_comes_forward_a_moment_later_counts(monkeypatch):
    user32 = _User32(looks_until_it_switched=4)
    monkeypatch.setattr(window_utils.platform, "system", lambda: "Windows")
    monkeypatch.setattr(window_utils.ctypes, "windll", type("W", (), {"user32": user32}), raising=False)

    assert window_utils.activate_window(7) is True
    assert not user32.nudged


def test_a_window_that_stays_behind_is_still_reported(monkeypatch):
    monkeypatch.setattr(window_utils, "_FRONT_WAIT_SECS", 0.05)
    monkeypatch.setattr(window_utils.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        window_utils.ctypes, "windll", type("W", (), {"user32": _User32(looks_until_it_switched=10**6)}), raising=False)
    monkeypatch.setattr(window_utils, "_activate_window_with_pygetwindow", lambda handle: True)

    assert window_utils.activate_window(7) is False


# ── Claude as an app made from the website ──────────────────────────────
class _Window:
    isMinimized, isActive, visible = False, True, True

    def __init__(self, title, handle):
        self.title, self._hWnd = title, handle


@pytest.mark.parametrize("title, program, found", [
    ("Claude", "claude", True),
    ("Claude - a chat", "chrome", True),  # the website, installed as an app
    ("Claude", "msedge", True),
    ("Claude - Google Chrome", "chrome", False),
    ("Claude - Personal - Microsoft\u200b Edge", "msedge", False),
    ("Claude notes", "notepad", False),
])
def test_the_claude_window_is_found_whatever_it_was_installed_with(monkeypatch, title, program, found):
    import sys
    import types

    from pocket_desk_agent.handlers import claude

    window = _Window(title, 5)
    fake = types.SimpleNamespace(
        getAllTitles=lambda: [title], getAllWindows=lambda: [window], getWindowsWithTitle=lambda _title: [window])
    monkeypatch.setitem(sys.modules, "pygetwindow", fake)
    monkeypatch.setattr(claude, "gw", fake)
    monkeypatch.setattr(claude, "PYWINAUTO_AVAILABLE", True)
    monkeypatch.setattr(window_utils, "window_process_name", lambda handle: program)

    assert (claude.find_claude_window() is window) is found


# ── /closeapp ───────────────────────────────────────────────────────────
def _entry(name, target):
    return DesktopAppEntry(
        app_id="x", display_name=name, aliases=[name], launch_target=target, launch_type="lnk",
        process_hints=app_catalog._derive_process_hints(name, target), source="start_menu",
    )


def _windows(monkeypatch, windows):
    """``windows``: (title, program) pairs."""
    listed = [WindowInfo(number, title, False, False) for number, (title, _program) in enumerate(windows)]
    monkeypatch.setattr(window_utils, "list_open_windows", lambda: listed)
    monkeypatch.setattr(window_utils, "window_process_name", lambda handle: windows[handle][1])


def test_a_website_installed_as_an_app_can_be_closed(monkeypatch):
    entry = _entry("YouTube", r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe")
    _windows(monkeypatch, [
        ("YouTube - Subscriptions", "chrome"),
        ("YouTube - Google Chrome", "chrome"),
        ("YouTube - my notes", "notepad"),
    ])
    assert app_control._find_matching_window_handles(entry, []) == [0]


def test_a_program_behind_a_starter_is_found_by_its_name():
    entry = _entry("Opera Browser", r"C:\Users\s\AppData\Local\Programs\Opera\launcher.exe")
    names = app_control._candidate_names(entry)
    assert "opera" in names and "launcher" not in names


def test_an_app_made_from_a_website_never_closes_the_browser():
    entry = _entry("Chrome Remote Desktop", r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe")
    assert not {"chrome", "chrome_proxy"} & app_control._candidate_names(entry)


# ── A newer model says that it can cost more ────────────────────────────
@pytest.mark.parametrize("provider, mode, paid", [
    ("gemini", "apikey", True), ("gemini", "antigravity", False), ("anthropic", "apikey", True), ("nvidia", "apikey", False),
])
def test_a_move_to_a_newer_model_mentions_the_cost_where_there_is_one(monkeypatch, provider, mode, paid):
    from pocket_desk_agent import model_lookup
    from pocket_desk_agent.config import Config

    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", mode)
    assert model_lookup._may_cost_more(provider) is paid
