"""Regression tests for the review fixes (updates, confirmations, sandbox, AI approvals)."""
import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from pocket_desk_agent import confirmations, update_install, updater
from pocket_desk_agent import gemini_actions as ga
from pocket_desk_agent.file_manager import FileManager


# ── /update ────────────────────────────────────────────────────────────────

def _pypi(monkeypatch, latest="9.9.9", up_to_date=False):
    info = updater.UpdateInfo(
        up_to_date=up_to_date, local_sha="pypi-install", remote_sha=latest,
        remote_message="", remote_author="", remote_date="", commits_behind=1,
    )
    monkeypatch.setattr(updater, "check_pypi_version", lambda: info)
    monkeypatch.setattr(updater, "_pending_handoff_version", None)


def test_update_installs_the_exact_version_it_checked(monkeypatch) -> None:
    _pypi(monkeypatch)
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(update_install.subprocess, "run", fake_run)
    monkeypatch.setattr(update_install, "move_launchers_aside", lambda: [])
    ok, msg = updater.apply_pypi_update()
    assert ok and "9.9.9" in msg
    assert "pocket-desk-agent==9.9.9" in seen["cmd"]
    assert updater._pending_handoff_version is None


def test_locked_files_on_windows_hand_the_install_to_the_helper(monkeypatch) -> None:
    _pypi(monkeypatch)
    lock_error = "ERROR: [WinError 32] The process cannot access the file because it is being used by another process"
    monkeypatch.setattr(update_install, "install_version", lambda version: (False, lock_error))
    monkeypatch.setattr(updater.os, "name", "nt")
    ok, msg = updater.apply_pypi_update()
    assert ok, "a lock error must lead to a restart through the helper, not a failure"
    assert updater._pending_handoff_version == "9.9.9"
    assert "in use" in msg


def test_other_pip_errors_fail_with_the_manual_fix(monkeypatch) -> None:
    _pypi(monkeypatch)
    monkeypatch.setattr(update_install, "install_version", lambda version: (False, "No matching distribution"))
    ok, msg = updater.apply_pypi_update()
    assert not ok and "pdagent stop" in msg
    assert updater._pending_handoff_version is None


def test_bad_version_strings_are_never_passed_to_pip() -> None:
    assert update_install.is_valid_version("3.7.0")
    assert update_install.is_valid_version("3.8.0rc1")
    for bad in ("", "3.7.0; rm -rf", "--index-url=http://x", "latest"):
        assert not update_install.is_valid_version(bad)
        assert update_install.install_version(bad)[0] is False


def test_launchers_are_renamed_and_restored_on_failure(monkeypatch, tmp_path) -> None:
    exe = tmp_path / "pdagent.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(update_install.os, "name", "nt")
    monkeypatch.setattr(update_install, "_script_dirs", lambda: [tmp_path])
    moved = update_install.move_launchers_aside()
    assert not exe.exists() and len(moved) == 1 and moved[0][1].exists()
    update_install.restore_launchers(moved)
    assert exe.exists()


def test_update_result_round_trip(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(update_install, "app_path", lambda *parts: tmp_path.joinpath(*parts))
    update_install.save_update_result(ok=False, version="9.9.9", detail="boom")
    result = update_install.pop_update_result()
    assert result["version"] == "9.9.9" and result["ok"] is False
    assert update_install.pop_update_result() is None
    assert "did not finish" in updater.format_update_result(result)


# ── one-time confirmations ─────────────────────────────────────────────────

def _callback_data(markup, index):
    return markup.inline_keyboard[0][index].callback_data


def test_confirmation_works_once_and_only_for_the_requester() -> None:
    markup = confirmations.confirm_keyboard("shutdown", 7, "Yes")
    yes = _callback_data(markup, 0)
    assert len(yes.encode()) <= 64
    assert confirmations.parse_confirm_callback(yes, 8)[0] is None
    assert confirmations.parse_confirm_callback(yes, 7)[:2] == ("shutdown", True)
    assert confirmations.parse_confirm_callback(yes, 7)[0] is None  # second tap


def test_confirmation_expires(monkeypatch) -> None:
    markup = confirmations.confirm_keyboard("sleep", 7, "Yes")
    yes = _callback_data(markup, 0)
    real_time = confirmations.time.time
    monkeypatch.setattr(confirmations.time, "time", lambda: real_time() + confirmations.CONFIRM_TTL_SECS + 1)
    assert confirmations.parse_confirm_callback(yes, 7)[0] is None


# ── sandbox ────────────────────────────────────────────────────────────────

@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    return tmp_path


@pytest.mark.parametrize(
    "relative",
    [
        ".git-credentials",
        ".npmrc",
        "AppData/Local/Google/Chrome/User Data/Default/Login Data",
        "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/run.bat",
    ],
)
def test_more_secret_locations_are_protected(home, relative) -> None:
    manager = FileManager()
    manager.approved_dirs = [home]
    manager.current_dirs[1] = home
    ok, _ = manager.write_file(1, relative, "x")
    assert not ok
    assert not (home / relative).exists()


# ── AI file approvals pin the absolute path ────────────────────────────────

def test_file_approval_pins_the_absolute_path(monkeypatch, tmp_path) -> None:
    manager = FileManager()
    manager.approved_dirs = [tmp_path]
    manager.current_dirs[1] = tmp_path
    seen = {}

    async def fake_queue(**kwargs):
        seen.update(kwargs)
        return ga.GeminiToolResult(True, "queued", awaiting_confirmation=True)

    monkeypatch.setattr(ga, "_queue_confirmation", fake_queue)
    asyncio.run(ga.dispatch_gemini_tool(1, "write_file", {"path": "notes.txt", "content": "hi"}, manager, {}))
    pinned = Path(seen["args"]["path"])
    assert pinned.is_absolute() and pinned == (tmp_path / "notes.txt").resolve()
    assert str(pinned) in seen["summary"]

    outside = asyncio.run(
        ga.dispatch_gemini_tool(1, "delete_file", {"path": "../escape.txt"}, manager, {})
    )
    assert outside.success is False


# ── scheduled tasks of removed users do not run ────────────────────────────

def test_scheduled_task_of_removed_user_is_skipped(monkeypatch) -> None:
    from pocket_desk_agent.config import Config
    from pocket_desk_agent.handlers import scheduling

    monkeypatch.setattr(Config, "AUTHORIZED_USER_IDS", [1])
    task = SimpleNamespace(id="t", user_id=2, task_type="system_shutdown", command="system_shutdown")
    ok, message = asyncio.run(scheduling.execute_scheduled_task(task, bot=None))
    assert ok is False and "no longer authorized" in message


# ── IDE launcher never goes through a shell ────────────────────────────────

def test_ide_launcher_starts_the_exe_directly(monkeypatch, tmp_path) -> None:
    from pocket_desk_agent import ide_launcher

    exe = tmp_path / "Antigravity.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("ANTIGRAVITY_PATH", str(exe))
    monkeypatch.setattr(ide_launcher, "_agent_desktop_available", lambda: True)
    calls = []
    monkeypatch.setattr(ide_launcher.subprocess, "Popen", lambda args, **kw: calls.append((args, kw)))
    ok, _ = ide_launcher.launch_ide("antigravity", r"C:\work\a&b")
    assert ok
    args, kwargs = calls[0]
    assert args == [str(exe), "--force-renderer-accessibility", r"C:\work\a&b"]
    assert kwargs.get("shell") is False


def test_ide_launcher_reports_missing_install(monkeypatch) -> None:
    from pocket_desk_agent import ide_launcher

    monkeypatch.setenv("VSCODE_PATH", "")
    monkeypatch.setattr(ide_launcher, "find_ide_executable", lambda kind: None)
    ok, msg = ide_launcher.launch_ide("vscode", "x")
    assert not ok and "VSCODE_PATH" in msg


def test_claude_cli_title_matches_elevated_console() -> None:
    from pocket_desk_agent.handlers import antigravity

    win = SimpleNamespace(title="Administrator: Claude CLI", visible=True)
    assert antigravity._is_claude_cli_window(win)
    assert antigravity._claude_cli_env()["CLAUDE_CODE_DISABLE_TERMINAL_TITLE"] == "1"
