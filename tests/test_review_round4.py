"""Review fixes for Freefall, localdive and numbered labels."""
import asyncio
import sys

import pytest

from pocket_desk_agent.integrations import screen_agents as sa
from pocket_desk_agent.integrations import tools


def test_programs_the_bot_starts_never_see_its_secrets(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setenv("PDAGENT_OPENAI_API_KEY", "sk-x")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = tools.child_env({"ANTHROPIC_API_KEY": "sk-ant-for-this-run"})
    assert "TELEGRAM_BOT_TOKEN" not in env and "NVIDIA_API_KEY" not in env and "PDAGENT_OPENAI_API_KEY" not in env
    assert env["PATH"] == "/usr/bin" and env["ANTHROPIC_API_KEY"] == "sk-ant-for-this-run"


def test_only_a_prompt_left_open_counts_as_a_question() -> None:
    assert sa.waiting_question("Continue? [y/N] ") == "Continue? [y/N]"
    # A question that ends its line is only text: answering it could answer a later one by itself.
    assert sa.waiting_question("Should I continue? [y/N]\n") is None
    assert sa.waiting_question("The model asked: proceed?\nWorking…") is None


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the stand-in program")
def test_no_answer_is_typed_when_the_program_moved_on(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "localdive"
    # Prints something that looks like a question, waits, then carries on by itself.
    fake.write_text('#!/bin/sh\nprintf "Allow this? [y/N] "\nsleep 2\necho\necho "carried on"\n'
                    'read -t 3 answer || answer=none\necho "stdin had: $answer"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(sa.LOCALDIVE, "executable", lambda: str(fake))

    async def slow_yes(question):
        await asyncio.sleep(1.8)  # the program moves on while you're deciding
        return True

    out = asyncio.run(sa.run(sa.LOCALDIVE, "x", False, slow_yes))
    assert "stdin had: none" in out


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the stand-in program")
def test_time_spent_deciding_does_not_count_against_the_run(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "localdive"
    fake.write_text('#!/bin/sh\nprintf "Continue? [y/N] "\nread a\necho "answer $a"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(sa.LOCALDIVE, "executable", lambda: str(fake))
    monkeypatch.setattr(sa, "RUN_TIMEOUT_SECS", 2)

    async def slow_yes(question):
        await asyncio.sleep(2.5)
        return True

    out = asyncio.run(sa.run(sa.LOCALDIVE, "x", False, slow_yes))
    assert "answer y" in out and "15 minutes" not in out


def test_only_a_full_toml_path_from_localdive_is_written(tmp_path, monkeypatch) -> None:
    class _Proc:
        def __init__(self, text):
            self.text = text

        async def communicate(self):
            return self.text.encode(), b""

    async def fake_exec(*a, **k):
        return _Proc(fake_exec.output)

    monkeypatch.setattr(sa.LOCALDIVE, "executable", lambda: "/bin/localdive")
    monkeypatch.setattr(sa.asyncio, "create_subprocess_exec", fake_exec)
    fake_exec.output = "Config file:\nsomething odd"
    assert asyncio.run(sa.config_path()) is None
    good = str(tmp_path / "config.toml")
    fake_exec.output = good + "\n"
    assert asyncio.run(sa.config_path()) == good


def test_a_second_approved_task_does_not_start_while_one_runs(monkeypatch) -> None:
    from types import SimpleNamespace

    from pocket_desk_agent.handlers import screen_agents as handler
    from pocket_desk_agent.integrations import approvals

    offered = {}

    async def fake_offer(bot, **kw):
        offered.update(kw)
        return "id"

    sent = []

    class _Bot:
        async def send_message(self, chat_id, text):
            sent.append(text)

    monkeypatch.setattr(approvals, "offer", fake_offer)
    monkeypatch.setattr(sa.LOCALDIVE, "executable", lambda: "/bin/localdive")
    asyncio.run(handler.offer_task(_Bot(), 1, 1, sa.LOCALDIVE, "open notepad", preview=False))
    monkeypatch.setattr(sa, "running", lambda: SimpleNamespace(agent=sa.FREEFALL))
    reply = asyncio.run(offered["on_choice"](approvals.APPROVE))
    assert "already doing a task" in reply
