"""agent-desktop wrapper and the merged commands."""
import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from pocket_desk_agent import agent_desktop
from pocket_desk_agent.handlers import desktop_apps, shortcuts


@pytest.fixture(autouse=True)
def _reset():
    agent_desktop.reset_cache()
    yield
    agent_desktop.reset_cache()


def test_disabled_setting_turns_it_off(monkeypatch, tmp_path) -> None:
    exe = tmp_path / "agent-desktop.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("AGENT_DESKTOP_PATH", str(exe))
    monkeypatch.setenv("AGENT_DESKTOP_ENABLED", "false")
    assert agent_desktop.find_executable() is None


def test_npm_cmd_shim_is_resolved_to_the_native_exe(tmp_path) -> None:
    native = tmp_path / "node_modules" / "agent-desktop" / "bin" / "agent-desktop.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    shim = tmp_path / "agent-desktop.cmd"
    shim.write_text('@echo off\r\n"%~dp0\\node_modules\\agent-desktop\\bin\\agent-desktop.exe" %*\r\n', encoding="utf-8")
    assert agent_desktop._exe_from_cmd_shim(shim) == native.resolve()


def test_shim_pointing_outside_its_folder_is_ignored(tmp_path) -> None:
    shim = tmp_path / "sub" / "agent-desktop.cmd"
    shim.parent.mkdir()
    (tmp_path / "evil.exe").write_bytes(b"MZ")
    shim.write_text('"%~dp0\\..\\evil.exe" %*', encoding="utf-8")
    assert agent_desktop._exe_from_cmd_shim(shim) is None


def _fake_exe(monkeypatch, tmp_path, envelope):
    exe = tmp_path / "agent-desktop.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("AGENT_DESKTOP_PATH", str(exe))
    monkeypatch.delenv("AGENT_DESKTOP_ENABLED", raising=False)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        assert "shell" not in kwargs
        return subprocess.CompletedProcess(argv, 0, json.dumps(envelope), "")

    monkeypatch.setattr(agent_desktop.subprocess, "run", fake_run)
    return calls


def test_find_parses_matches_and_passes_args_as_a_list(monkeypatch, tmp_path) -> None:
    calls = _fake_exe(monkeypatch, tmp_path, {
        "ok": True,
        "data": {"matches": [
            {"ref_id": "@s1:e3", "role": "button", "name": "Allow"},
            {"ref_id": None, "role": "button", "name": "No ref"},
        ]},
    })
    found = agent_desktop.find_elements("Claude", role="button", name="Allow & run")
    assert [(e.ref, e.name) for e in found] == [("@s1:e3", "Allow")]
    argv = calls[0]
    assert argv[1:3] == ["find", "--app"] and "Allow & run" in argv


def test_permission_watcher_clicks_one_exact_button(monkeypatch) -> None:
    from pocket_desk_agent.handlers import scheduling

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(
        agent_desktop, "find_elements",
        lambda app, role=None, name=None, limit=5, strict=False: [agent_desktop.DesktopElement("@s:e1", "Allow", "button")]
        if role == "button" else [],
    )
    clicked = []
    monkeypatch.setattr(agent_desktop, "click", lambda ref, headed=False: (clicked.append((ref, headed)) or (True, "")))
    assert scheduling._permission_click_via_agent_desktop("claude", ["Allow", "Run"]) == "Allow"
    assert clicked == [("@s:e1", False)]  # headless: no focus stealing


def test_permission_watcher_skips_when_several_buttons_match(monkeypatch) -> None:
    from pocket_desk_agent.handlers import scheduling

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(
        agent_desktop, "find_elements",
        lambda app, role=None, name=None, limit=5, strict=False: [
            agent_desktop.DesktopElement(f"@s:{label}", label, "button") for label in ("Allow", "Run")],
    )
    monkeypatch.setattr(agent_desktop, "click", lambda *a, **k: pytest.fail("must not click"))
    assert scheduling._permission_click_via_agent_desktop("claude", ["Allow", "Run"]) == ""


class _Msg:
    def __init__(self):
        self.replies = []
        self.chat = SimpleNamespace(id=5)
        self.chat_id = 5

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))


def test_appbuttons_without_agent_desktop_offers_to_install_it(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop_install

    monkeypatch.setattr(agent_desktop, "is_available", lambda: False)
    monkeypatch.setattr(agent_desktop_install, "is_offered", lambda: True)
    msg = _Msg()
    update = SimpleNamespace(message=msg, effective_user=SimpleNamespace(id=1))
    asyncio.run(desktop_apps.appbuttons_command(update, SimpleNamespace(args=["Claude"])))
    text, kwargs = msg.replies[0]
    assert "isn't on this PC yet" in text
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "su:ad"


def test_claude_composer_is_found_by_its_name_among_other_text_fields(monkeypatch) -> None:
    from pocket_desk_agent.handlers import claude

    def fake_find(app, role=None, name=None, limit=5, strict=False):
        fields = [
            agent_desktop.DesktopElement("@s:e1", "Search chats", "textfield"),
            agent_desktop.DesktopElement("@s:e2", "Prompt", "textfield"),
        ]
        return [f for f in fields if name is None or name.lower() in f.name.lower()]

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(agent_desktop, "find_elements", fake_find)
    monkeypatch.setattr(claude.time, "sleep", lambda _s: None)
    clicked = []
    monkeypatch.setattr(agent_desktop, "click", lambda ref, headed=False: (clicked.append((ref, headed)) or (True, "")))
    assert claude._focus_claude_input_via_agent_desktop() is True
    assert clicked == [("@s:e2", True)]


def test_permission_watcher_looks_past_substring_matches(monkeypatch) -> None:
    from pocket_desk_agent.handlers import scheduling

    noise = [agent_desktop.DesktopElement(f"@s:n{i}", f"Rerun step {i}", "button") for i in range(10)]
    real = agent_desktop.DesktopElement("@s:real", "Run", "button")
    seen_limits = []

    def fake_find(app, role=None, name=None, limit=5, strict=False):
        seen_limits.append(limit)
        return (noise + [real])[:limit or None]

    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(agent_desktop, "find_elements", fake_find)
    monkeypatch.setattr(agent_desktop, "click", lambda ref, headed=False: (True, ""))
    assert scheduling._permission_click_via_agent_desktop("antigravity", ["Run"]) == "Run"
    assert seen_limits == [0]  # all buttons, in one look


def test_permission_watcher_defaults_leave_out_continue() -> None:
    from pocket_desk_agent.handlers import scheduling

    # Antigravity's first-run "Continue" accepts its Terms of Service.
    assert "Continue" not in scheduling.DEFAULT_PERMISSION_LABELS


def test_permission_watcher_never_clicks_always_allow(monkeypatch) -> None:
    from pocket_desk_agent.handlers import scheduling

    # Names as Claude Desktop's permission prompt exposes them (agent-desktop 1.4.1).
    prompt = [
        agent_desktop.DesktopElement("@s:e1", "Deny", "button"),
        agent_desktop.DesktopElement("@s:e2", "Always allow , Switches this session to Accept edits", "button"),
        agent_desktop.DesktopElement("@s:e3", "Add note", "button"),
    ]
    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(
        agent_desktop, "find_elements",
        lambda app, role=None, name=None, limit=5, strict=False: prompt,
    )
    monkeypatch.setattr(agent_desktop, "click", lambda *a, **k: pytest.fail("must not click"))
    assert scheduling._permission_click_via_agent_desktop("claude", ["Allow", "Always allow"]) is None


def test_ocr_watcher_ignores_the_allow_inside_always_allow(monkeypatch) -> None:
    import sys

    from pocket_desk_agent import automation_utils
    from pocket_desk_agent.automation_utils import OCRMatch
    from pocket_desk_agent.handlers import scheduling
    from pocket_desk_agent.scheduler_registry import ScheduledTask

    def match(text, x, y, width):
        return OCRMatch(text=text, x=x, y=y, left=x - width // 2, top=y - 10, width=width, height=20, confidence=99.0)

    def fake_ocr(_image, phrase):
        if phrase.lower() == "always allow":
            return [match("Always allow", 300, 400, 120)]
        if phrase.lower() == "allow":
            return [match("allow", 330, 400, 40)]  # the word inside "Always allow"
        return []

    clicked = []
    monkeypatch.setattr(scheduling.platform, "system", lambda: "Windows")
    monkeypatch.setattr(scheduling, "_find_permission_target_window", lambda target: object())
    monkeypatch.setattr(scheduling, "_permission_click_via_agent_desktop", lambda target, labels: None)
    monkeypatch.setattr(scheduling, "_foreground_handle", lambda: None)
    monkeypatch.setattr(scheduling, "_window_region", lambda window: (0, 0, 800, 600))

    async def no_activate(window):
        return None

    monkeypatch.setattr(scheduling, "_activate_window", no_activate)
    monkeypatch.setattr(automation_utils, "find_text_in_image", fake_ocr)
    monkeypatch.setitem(
        sys.modules, "pyautogui",
        SimpleNamespace(screenshot=lambda region=None: object(), click=lambda x, y: clicked.append((x, y))),
    )

    class _Bot:
        async def send_message(self, **kwargs):
            pytest.fail("must not report a click")

    task = ScheduledTask(
        id="t1", user_id=1, command="watchperm", execute_at="2026-01-01T00:00:00",
        metadata={"target": "claude", "labels": ["Allow"]},
    )
    assert asyncio.run(scheduling._execute_permission_watch(task, _Bot())) == (True, None)
    assert clicked == []


def test_antigravity_starts_with_renderer_accessibility_when_agent_desktop_is_there(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent import ide_launcher

    exe = tmp_path / "Antigravity.exe"
    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    assert ide_launcher.ide_launch_args("antigravity", exe) == [str(exe), "--force-renderer-accessibility"]
    assert ide_launcher.ide_launch_args("vscode", exe) == [str(exe)]
    monkeypatch.setattr(agent_desktop, "is_available", lambda: False)
    assert ide_launcher.ide_launch_args("antigravity", exe) == [str(exe)]


def test_appbuttons_leaves_out_the_window_title_bar_buttons(monkeypatch) -> None:
    names = ["Minimize", "Maximize", "Restore", "Close", "New", "Search"]
    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    monkeypatch.setattr(
        agent_desktop, "find_elements",
        lambda app, role=None, name=None, limit=5, strict=False: [
            agent_desktop.DesktopElement(f"@s:e{i}", n, "button") for i, n in enumerate(names)
        ],
    )
    msg = _Msg()
    update = SimpleNamespace(message=msg, effective_user=SimpleNamespace(id=1))
    asyncio.run(desktop_apps.appbuttons_command(update, SimpleNamespace(args=["Claude"])))
    keyboard = msg.replies[0][1]["reply_markup"].inline_keyboard
    assert [row[0].text for row in keyboard] == ["New", "Search"]


def test_scroll_routes_to_the_existing_commands(monkeypatch) -> None:
    routed = []

    async def fake_route(update, context, command, args):
        routed.append((command, args))

    monkeypatch.setattr(shortcuts, "_route", fake_route)
    msg = _Msg()
    update = SimpleNamespace(message=msg, effective_user=SimpleNamespace(id=1), effective_chat=msg.chat)
    asyncio.run(shortcuts.scroll_command(update, SimpleNamespace(args=["down", "5"])))
    asyncio.run(shortcuts.watch_command(update, SimpleNamespace(args=[])))
    asyncio.run(shortcuts.watch_command(update, SimpleNamespace(args=["perm", "claude", "every", "1m"])))
    assert routed == [("scrolldown", ["5"]), ("watchstatus", []), ("watchperm", ["claude", "every", "1m"])]
