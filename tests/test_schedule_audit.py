"""Schedules, recordings and recipes: what the December audit found."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from pocket_desk_agent import json_store, scheduler_registry
from pocket_desk_agent.handlers import _shared, scheduling, workflow_recipes
from pocket_desk_agent.scheduler_registry import ScheduledTask, SchedulerRegistry
from pocket_desk_agent.scheduling_utils import local_now, parse_iso_datetime


@pytest.fixture
def registry(monkeypatch, tmp_path):
    path = tmp_path / "scheduled_tasks.json"
    monkeypatch.setattr(scheduler_registry, "SCHEDULER_PATH", path)
    monkeypatch.setattr(scheduler_registry, "existing_app_path", lambda _name: path)
    return SchedulerRegistry()


def make(task_id="t1", due=0, **kwargs) -> ScheduledTask:
    at = (local_now() + dt.timedelta(seconds=due)).isoformat()
    return ScheduledTask(id=task_id, user_id=7, command="custom_cmd:x", execute_at=at, **kwargs)


class Bot:
    def __init__(self, fails: bool = False) -> None:
        self.sent: list[str] = []
        self.fails = fails

    async def send_message(self, chat_id=None, text="", **_kwargs):
        if self.fails:
            raise ConnectionError("offline")
        self.sent.append(text)


class Message:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str, **_kwargs):
        self.replies.append(text)


def command_update(message: Message):
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=7))


def run_loop_once(monkeypatch, registry, execute, bot=None) -> Bot:
    from pocket_desk_agent import main

    bot = bot or Bot()
    monkeypatch.setattr(main, "get_scheduler_registry", lambda: registry)
    monkeypatch.setattr(main, "execute_scheduled_task", execute)
    monkeypatch.setattr(main, "cleanup_scheduled_task_artifacts", lambda _task: None)
    monkeypatch.setattr(main.Config, "AUTHORIZED_USER_IDS", [7])

    async def stop(_secs):
        raise asyncio.CancelledError

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await main.scheduler_loop(SimpleNamespace(bot=bot))

    monkeypatch.setattr(main.asyncio, "sleep", stop)
    asyncio.run(scenario())
    return bot


def test_a_task_cancelled_while_another_runs_is_not_run(monkeypatch, registry) -> None:
    registry.add_task(make("first", -5))
    registry.add_task(make("second", -4))
    ran = []

    async def execute(task, _bot):
        ran.append(task.id)
        registry.pop_task("second")
        return True, None

    run_loop_once(monkeypatch, registry, execute)
    assert ran == ["first"]


def test_a_repeating_task_whose_time_is_over_does_not_run_again(monkeypatch, registry) -> None:
    registry.add_task(make("rep", -900, interval_seconds=60, repeat_until=(local_now() - dt.timedelta(seconds=60)).isoformat()))

    async def execute(_task, _bot):
        raise AssertionError("must not run")

    bot = run_loop_once(monkeypatch, registry, execute)
    assert "finished" in bot.sent[0]
    assert registry.get_all_pending() == []


def test_a_task_cut_off_by_a_restart_is_reported_not_repeated(monkeypatch, registry) -> None:
    registry.add_task(make("cut", -1))
    assert registry.begin_run("cut")
    after_restart = SchedulerRegistry()
    assert after_restart.get_all_pending() == [] and len(after_restart.interrupted) == 1

    async def execute(_task, _bot):
        raise AssertionError("must not run")

    bot = run_loop_once(monkeypatch, after_restart, execute)
    assert "half done" in bot.sent[0]
    assert SchedulerRegistry().interrupted == []  # told once


def test_a_removed_user_gets_no_message_about_a_missed_task(monkeypatch, registry) -> None:
    task = make("old", -90000)
    task.user_id = 99
    registry.add_task(task)
    assert run_loop_once(monkeypatch, registry, None).sent == []


def test_a_repeat_keeps_its_rhythm(registry) -> None:
    start = local_now().replace(microsecond=0)
    registry.add_task(make("rep", 0, interval_seconds=60, next_run_at=start.isoformat(),
                           repeat_until=(start + dt.timedelta(hours=1)).isoformat()))
    done = registry.finalize_task_run("rep", success=True, executed_at=start + dt.timedelta(seconds=20))
    assert parse_iso_datetime(done.next_run_at) == start + dt.timedelta(seconds=60)
    late = registry.finalize_task_run("rep", success=True, executed_at=start + dt.timedelta(seconds=200))
    assert parse_iso_datetime(late.next_run_at) == start + dt.timedelta(seconds=240)


def test_a_task_that_cannot_be_saved_says_so(monkeypatch, registry) -> None:
    monkeypatch.setattr(registry, "save", lambda: False)
    with pytest.raises(OSError, match="isn't scheduled"):
        registry.add_task(make())
    assert registry.tasks == []


def test_a_briefly_locked_file_is_read_again(monkeypatch, tmp_path) -> None:
    path = tmp_path / "x.json"
    path.write_text("[1]")
    real, tries = type(path).read_text, []

    def flaky(self, *args, **kwargs):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("in use")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", flaky)
    monkeypatch.setattr(json_store.time, "sleep", lambda _s: None)
    assert json_store.read_json(path, list) == [1]


def test_no_message_can_stop_a_scheduled_task(monkeypatch) -> None:
    from pocket_desk_agent import command_registry

    ran = []

    async def run(actions):
        ran.append(actions)

    monkeypatch.setattr(command_registry, "get_registry", lambda: SimpleNamespace(get_command=lambda _n: ["step"]))
    monkeypatch.setattr(scheduling, "run_custom_actions", run)
    ok, _error = asyncio.run(scheduling._execute_scheduled_custom_command(make(), Bot(fails=True)))
    assert ok and ran == [["step"]]


@pytest.mark.parametrize(("text", "expected"), [
    ("Ready every 30 seconds in claude cooldown 2 min", ("Ready", 30, "claude", 120)),
    ("Ready every 30s cooldown 2m", ("Ready", 30, "screen", 120)),
    ("Ready every 30s in firefox", None),
    ("Ready every 30s cooldown soon", None),
])
def test_watch_requests_read_spaced_durations(text, expected) -> None:
    assert scheduling.parse_screen_notify_request(text) == expected


def test_watch_press_request_with_spaces() -> None:
    parse = scheduling.parse_screen_watch_request
    assert parse("Allow every 1 minute press enter cooldown 2 min") == ("Allow", 60, "enter", "screen", 120)
    assert parse("Allow every 1m enter cooldown soon") is None


def test_done_keeps_steps_when_the_time_has_passed(monkeypatch, registry) -> None:
    from pocket_desk_agent import command_registry
    from pocket_desk_agent.command_registry import CommandAction
    from pocket_desk_agent.handlers import custom_commands

    saved = {}
    monkeypatch.setattr(command_registry, "get_registry", lambda: SimpleNamespace(
        add_command=lambda name, actions: saved.setdefault(name, actions) is not None))
    monkeypatch.setattr(scheduler_registry, "get_scheduler_registry", lambda: registry)
    _shared.recording_sessions[7] = {
        "command_name": "s", "actions": [CommandAction("hotkey", ["enter"])], "started_at": 0,
        "scheduled_at": (local_now() - dt.timedelta(minutes=1)).isoformat(),
    }
    message = Message()
    asyncio.run(custom_commands.done_command(command_update(message), SimpleNamespace(args=[])))
    assert "/done now" in message.replies[-1] and 7 in _shared.recording_sessions
    asyncio.run(custom_commands.done_command(command_update(message), SimpleNamespace(args=["now"])))
    assert 7 not in _shared.recording_sessions and len(registry.get_all_pending()) == 1


def test_recipe_values_may_hold_spaces() -> None:
    parse = workflow_recipes._parse_template_variables
    assert parse("repo=my project branch=main note='two words'".split(" ")) == {
        "repo": "my project", "branch": "main", "note": "two words"}


def test_recipe_wait_text_works_without_options(monkeypatch) -> None:
    steps = []
    monkeypatch.setattr(workflow_recipes, "get_recipe_registry", lambda: SimpleNamespace(
        append_step=lambda name, step: (steps.append((name, step)) or True, "ok")))
    message = Message()
    asyncio.run(workflow_recipes.recipeaddwaittext_command(
        command_update(message), SimpleNamespace(args="fix Ready to code".split())))
    asyncio.run(workflow_recipes.recipeaddwaittext_command(
        command_update(message), SimpleNamespace(args="fix Ready | timeout=5m scope=claude".split())))
    assert steps[0][1].payload == "Ready to code" and steps[0][1].metadata["timeout_seconds"] == 120
    assert steps[1][1].payload == "Ready" and steps[1][1].metadata == {
        "scope": "claude", "timeout_seconds": 300, "interval_seconds": 10}
