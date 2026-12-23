"""Settings files, first start and startup task: what the December audit found."""

from __future__ import annotations

import configparser
import subprocess
from types import SimpleNamespace

import pytest

from pocket_desk_agent import cli, config, configure
from pocket_desk_agent.startup_manager import StartupManager


def load(monkeypatch, tmp_path, text: str) -> dict[str, str]:
    """The environment the bot would see from a config file with ``text``."""
    path = tmp_path / "config"
    path.write_text(text, encoding="utf-8")
    env: dict[str, str] = {}
    monkeypatch.setattr(configure.os, "environ", env)
    configure._load_file("config", path)
    return env


def test_every_remote_setting_works_from_the_config_file(monkeypatch, tmp_path) -> None:
    env = load(monkeypatch, tmp_path, "[remote]\nenabled = false\njpeg_quality = 40\nmax_width = 1000\nbind_host = 127.0.0.1\n")
    assert env["REMOTE_ENABLED"] == "false" and env["REMOTE_JPEG_QUALITY"] == "40" and env["REMOTE_MAX_WIDTH"] == "1000"


def test_a_setting_under_its_documented_name_works_in_any_section(monkeypatch, tmp_path) -> None:
    env = load(monkeypatch, tmp_path, "REMOTE_DEFAULT_FPS = 15\n[bot]\nREMOTE_ENABLED = false\ngemini_model = g\n")
    assert env == {"REMOTE_DEFAULT_FPS": "15", "REMOTE_ENABLED": "false", "GEMINI_MODEL": "g"}


@pytest.mark.parametrize(("value", "expected"), [
    ("yes", True), ("1", True), ("On", True), ("no", False), ("0", False), ("off", False), ("", True), ("maybe", True)])
def test_on_off_settings_take_the_usual_words(monkeypatch, value, expected) -> None:
    monkeypatch.setenv("REMOTE_ENABLED", value)
    assert config._env_bool("REMOTE_ENABLED", True) is expected


HAND_WRITTEN = """\
# my notes
[bot]
; which model
gemini_model = old
system_prompt = first line
\tsecond line
authorized_user_ids = 1

# remote things
[remote]
port: 9000
"""


def test_changing_one_setting_keeps_the_notes_in_the_file(tmp_path) -> None:
    path = tmp_path / "config"
    path.write_text(HAND_WRITTEN, encoding="utf-8")
    parser = configure.read_config(path)
    parser["bot"]["gemini_model"] = "new"
    parser["bot"]["nvidia_model"] = "n"
    parser["bot"]["system_prompt"] = "one\ntwo"
    parser["features"] = {"log_level": "INFO"}
    del parser["remote"]["port"]
    configure.write_config_file(path, parser)
    text = path.read_text(encoding="utf-8")
    for note in ("# my notes", "; which model", "# remote things"):
        assert note in text
    after = configparser.ConfigParser(interpolation=None)
    after.read_string(text)
    assert after["bot"]["gemini_model"] == "new" and after["bot"]["nvidia_model"] == "n"
    assert after["bot"]["system_prompt"] == "one\ntwo" and after["bot"]["authorized_user_ids"] == "1"
    assert after["features"]["log_level"] == "INFO" and not after.has_option("remote", "port")


def test_saving_works_on_a_file_with_a_line_typed_twice(tmp_path) -> None:
    path = tmp_path / "config"
    path.write_text("[bot]\ngemini_model = a\ngemini_model = b\n", encoding="utf-8")
    parser = configure.read_config(path)
    parser["bot"]["nvidia_model"] = "n"
    configure.write_config_file(path, parser)
    strict = configparser.ConfigParser(interpolation=None)
    strict.read_string(path.read_text(encoding="utf-8"))
    assert dict(strict["bot"]) == {"gemini_model": "b", "nvidia_model": "n"}


def test_a_file_that_cannot_be_read_is_never_written_over(tmp_path) -> None:
    path = tmp_path / "config"
    path.write_text("[bot\nnonsense", encoding="utf-8")
    with pytest.raises(configparser.Error):
        configure.read_config(path)


def test_a_dash_clears_a_saved_value(monkeypatch) -> None:
    monkeypatch.setattr("builtins.input", lambda _prompt: "-")
    assert configure._prompt_optional("Model", default="old") == ""
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    assert configure._prompt_optional("Model", default="old") == "old"


def test_settings_from_the_environment_need_no_wizard(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(configure, "has_config", lambda: False)
    monkeypatch.setattr(cli, "existing_app_path", lambda name: tmp_path / name)
    monkeypatch.setattr(configure, "run_configure_wizard", lambda **_kw: pytest.fail("asked"))
    monkeypatch.setattr(config.Config, "validate", classmethod(lambda cls: []))
    cli._auto_configure()


def test_a_question_without_a_terminal_ends_cleanly(monkeypatch, capsys) -> None:
    def ask():
        raise EOFError

    monkeypatch.setattr(cli, "_configure", ask)
    assert cli.main(["configure"]) == 1
    assert "terminal" in capsys.readouterr().out


def test_setup_goes_on_without_winget(monkeypatch, capsys) -> None:
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("winget")

    monkeypatch.setattr(cli.subprocess, "run", missing)
    assert cli._winget_install("x") is False
    assert "winget" in capsys.readouterr().out


def answer(code: int, out: str = "", err: str = ""):
    return subprocess.CompletedProcess([], code, stdout=out, stderr=err)


def test_a_missing_startup_task_is_seen_in_any_language(monkeypatch) -> None:
    def run(command):
        if "/TN" in command:
            return answer(1, err="FEHLER: Das System kann die angegebene Datei nicht finden.")
        return answer(0, out='"\\OtherTask","N/A","Bereit"\n')

    monkeypatch.setattr("pocket_desk_agent.startup_manager.shutil.which", lambda _name: "schtasks")
    status = StartupManager(runner=run, platform_name="win32").get_status()
    assert status.state == "disabled"


def test_startup_task_uses_the_users_own_name(monkeypatch) -> None:
    monkeypatch.setenv("USERNAME", "José")
    monkeypatch.setenv("USERDOMAIN", "PC")
    manager = StartupManager(runner=lambda _c: pytest.fail("not needed"), platform_name="win32")
    assert manager._get_current_user() == "PC\\José"


def test_one_failed_build_picture_does_not_end_the_rest(monkeypatch) -> None:
    import asyncio

    from pocket_desk_agent.handlers import build

    sent = []

    class Bot:
        async def send_photo(self, **kwargs):
            sent.append(kwargs["caption"])
            if len(sent) == 1:
                raise ConnectionError("offline")

        async def send_message(self, **_kwargs):
            pass

    async def no_wait(_secs):
        pass

    monkeypatch.setattr(build, "capture_full_screen", lambda: b"x")
    monkeypatch.setattr(build, "asyncio", SimpleNamespace(
        sleep=no_wait, to_thread=asyncio.to_thread, current_task=asyncio.current_task, CancelledError=asyncio.CancelledError))
    asyncio.run(build.monitor_build_window(Bot(), 1, 7, "t", "r", "debug"))
    assert len(sent) == 20
