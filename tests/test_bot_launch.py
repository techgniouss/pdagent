"""Starting in the background: what `pdagent start`, /restart and /update rely on."""

import logging
import os
import subprocess
import sys

import pytest

from pocket_desk_agent import bot_launch, cli, config, configure


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_launch, "app_path", lambda name: tmp_path / name)
    return tmp_path


def _script(folder, code):
    def start():
        with open(folder / bot_launch.CONSOLE_LOG, "wb") as out:
            return subprocess.Popen([sys.executable, "-c", code], stdout=out, stderr=out, stdin=subprocess.DEVNULL)

    return start


def test_a_bot_that_connects_is_reported_as_running(folder) -> None:
    log = str(folder / "bot.log")
    code = f"import time; open({log!r}, 'a').write('x - INFO - {bot_launch.CONNECTED_TEXT}\\n'); time.sleep(20)"
    started = []

    def start():
        started.append(_script(folder, code)())
        return started[0]

    try:
        assert bot_launch.start_and_check(15, start) == (True, "")
    finally:
        started[0].kill()
        started[0].wait()


def test_a_bot_that_stops_says_why_and_old_log_lines_do_not_count(folder) -> None:
    log = folder / "bot.log"
    log.write_text(f"old - INFO - {bot_launch.CONNECTED_TEXT}\nold - ERROR - an old problem\n")
    code = f"open({str(log)!r}, 'a').write('t - main - ERROR - TELEGRAM_BOT_TOKEN is required\\n'); raise SystemExit(1)"
    assert bot_launch.start_and_check(15, _script(folder, code)) == (False, "TELEGRAM_BOT_TOKEN is required")


def test_a_crash_before_logging_is_read_from_the_console_without_secrets(folder) -> None:
    token = "123456789:" + "A" * 35
    connected, reason = bot_launch.start_and_check(15, _script(folder, f"raise ImportError('no module {token}')"))
    assert connected is False and "ImportError" in reason and token not in reason


def test_a_bot_still_waiting_for_the_network_is_neither(folder) -> None:
    started = []

    def start():
        started.append(_script(folder, "import time; time.sleep(20)")())
        return started[0]

    try:
        assert bot_launch.start_and_check(1, start) == (None, "")
    finally:
        started[0].kill()
        started[0].wait()


@pytest.mark.parametrize("result, code, words", [
    ((True, ""), 0, "running in the background"),
    ((False, "the token is wrong"), 1, "the token is wrong"),
    ((None, ""), 0, "hasn't reached Telegram"),
])
def test_pdagent_start_tells_the_truth(monkeypatch, capsys, tmp_path, result, code, words) -> None:
    monkeypatch.setattr(cli, "existing_app_path", lambda name: tmp_path / name)
    monkeypatch.setattr(cli, "_auto_configure", lambda: None)
    monkeypatch.setattr(bot_launch, "start_and_check", lambda: result)
    assert cli._run_background() == code
    assert words in capsys.readouterr().out


def test_pdagent_start_does_not_start_a_second_bot(monkeypatch, capsys) -> None:
    from pocket_desk_agent import process_utils

    monkeypatch.setattr(process_utils, "running_bot_pid", lambda path: 42)
    monkeypatch.setattr(bot_launch, "start_and_check", lambda: pytest.fail("started a second bot"))
    assert cli._run_background() == 0
    assert "already running (PID 42)" in capsys.readouterr().out


def test_file_settings_are_not_handed_to_the_new_process(monkeypatch, tmp_path) -> None:
    """A setting changed on the PC must win after /restart; one set in the shell stays."""
    monkeypatch.setattr(configure, "_env_from_files", set())
    monkeypatch.delenv("NVIDIA_MODEL", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    path = tmp_path / "config"
    path.write_text("[bot]\nnvidia_model = from-file\n[features]\nlog_level = INFO\n", encoding="utf-8")
    try:
        configure._load_file("config", path)
        assert os.environ["NVIDIA_MODEL"] == "from-file"
        env = bot_launch.child_env()
        assert "NVIDIA_MODEL" not in env and env["LOG_LEVEL"] == "DEBUG"
    finally:
        os.environ.pop("NVIDIA_MODEL", None)
        config.Config.load()


def test_a_bot_started_by_an_older_version_lets_go_of_its_log(tmp_path) -> None:
    """Older versions send the console into bot.log, which blocks its rotation on Windows."""
    log, console = tmp_path / "bot.log", tmp_path / "bot-console.log"
    code = (
        "import sys, os, time, logging, logging.handlers\n"
        "time.sleep(1)\n"  # the older bot ends first and lets go of its own handle
        "from pathlib import Path\n"
        "from pocket_desk_agent.bot_launch import release_log_file\n"
        f"log, console = Path({str(log)!r}), Path({str(console)!r})\n"
        "assert release_log_file(log, console)\n"
        "assert not release_log_file(log, console)\n"
        "h = logging.handlers.RotatingFileHandler(log, maxBytes=200, backupCount=1)\n"
        "logging.raiseExceptions = False\n"
        "root = logging.getLogger(); root.addHandler(h); root.setLevel(20)\n"
        "[root.info('x' * 60) for _ in range(10)]\n"
        "print('console text'); sys.stdout.flush()\n"
        "os.write(2, b'raw error')\n"
    )
    # Not a virtual environment's python.exe: on Windows that is a small starter
    # that keeps the log open for as long as the bot runs (see the next test).
    python = getattr(sys, "_base_executable", None) or sys.executable
    with open(log, "ab") as out:
        started = subprocess.Popen([python, "-c", code], stdout=out, stderr=out,
                                   env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                                   cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert started.wait(60) == 0, log.read_text() + console.read_text()
    assert (tmp_path / "bot.log.1").exists() and log.stat().st_size < 400
    assert "console text" in console.read_text() and "raw error" in console.read_text()


def test_a_log_that_cannot_be_renamed_goes_on_and_rotates_later(tmp_path, monkeypatch) -> None:
    log = tmp_path / "bot.log"
    (tmp_path / "bot.log.1").write_text("older", encoding="utf-8")
    now, locked = [1000.0], [True]
    replace = os.replace

    def held_open(source, target):
        if locked[0]:
            raise PermissionError(32, "in use")
        replace(source, target)

    monkeypatch.setattr(bot_launch.os, "replace", held_open)
    monkeypatch.setattr(bot_launch.time, "monotonic", lambda: now[0])
    handler = bot_launch.BotLogHandler(log, maxBytes=100, backupCount=2, encoding="utf-8")
    logger = logging.Logger("test")
    logger.addHandler(handler)
    for number in range(5):
        logger.info("line %d %s", number, "x" * 60)
    assert [f"line {number}" in log.read_text() for number in range(5)] == [True] * 5
    assert (tmp_path / "bot.log.1").read_text() == "older"  # and no older log was lost
    locked[0], now[0] = False, now[0] + 3601
    logger.info("after")
    handler.close()
    assert log.read_text() == "after\n" and "line 4" in (tmp_path / "bot.log.1").read_text()
    assert (tmp_path / "bot.log.2").read_text() == "older"


def test_background_start_keeps_the_log_to_the_bot_alone(folder, monkeypatch) -> None:
    calls = {}

    class Fake:
        def __init__(self, args, **kwargs):
            calls.update(kwargs, args=args)

    monkeypatch.setattr(bot_launch.subprocess, "Popen", Fake)
    bot_launch.start_bot()
    assert calls["stdout"].name.endswith(bot_launch.CONSOLE_LOG)
    assert calls["env"][bot_launch.BACKGROUND_ENV] == "1"
