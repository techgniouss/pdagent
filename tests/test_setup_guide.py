"""Installing agent-desktop with one tap, /setup, and the guided first setup on the PC."""

from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from types import SimpleNamespace

import pytest
import requests

from pocket_desk_agent import agent_desktop, cli, configure, setup_check
from pocket_desk_agent import agent_desktop_install as adi
from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import setup

PROGRAM = b"MZ the program"
MEMBER = "package/bin/agent-desktop-win32-x64.exe"


def _package(content=PROGRAM, name=MEMBER) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        info = tarfile.TarInfo(name)
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    return out.getvalue()


@pytest.fixture
def pc(monkeypatch, tmp_path):
    """A 64-bit Windows PC without agent-desktop; ``pc.package`` is what the download gives."""
    world = SimpleNamespace(package=_package(), status=200, downloads=0, answer={"ok": True, "data": {}}, home=tmp_path)

    class Download:
        def __init__(self):
            self.status_code = world.status

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def iter_content(self, size):
            yield world.package

    def get(url, **kwargs):
        world.downloads += 1
        if isinstance(world.package, Exception):
            raise world.package
        return Download()

    folder = lambda *parts: tmp_path.joinpath(*parts)  # noqa: E731
    monkeypatch.setattr(adi, "app_path", folder)
    monkeypatch.setattr(agent_desktop, "app_path", folder)
    monkeypatch.setattr(adi.requests, "get", get)
    monkeypatch.setattr(adi.platform, "system", lambda: "Windows")
    monkeypatch.setattr(adi.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(agent_desktop.shutil, "which", lambda name: None)
    monkeypatch.setattr(agent_desktop, "run", lambda args, exe=None, **kw: world.answer)
    monkeypatch.setattr(adi, "_PACKAGE_SHA256", hashlib.sha256(world.package).hexdigest())
    monkeypatch.setattr(adi, "_PROGRAMS", {"x64": (MEMBER, hashlib.sha256(PROGRAM).hexdigest())})
    monkeypatch.delenv("AGENT_DESKTOP_ENABLED", raising=False)
    monkeypatch.delenv("AGENT_DESKTOP_PATH", raising=False)
    agent_desktop.reset_cache()
    yield world
    agent_desktop.reset_cache()


# ── The install itself ────────────────────────────────────────────────────
def test_it_installs_without_node_and_is_used_right_away(pc) -> None:
    assert adi.is_offered() is True
    steps = []
    exe = adi.install(steps.append)
    assert steps == ["downloading", "checking", "trying"]
    assert exe.read_bytes() == PROGRAM and agent_desktop.find_executable() == exe
    assert adi.is_offered() is False
    # Only the program is kept, and a second go downloads nothing.
    assert [p.name for p in (pc.home / "tools").rglob("*") if p.is_file()] == ["agent-desktop.exe"]
    adi.install()
    assert pc.downloads == 1


@pytest.mark.parametrize("change, words", [
    ({"package": _package(b"MZ something else")}, "wasn't the file I expected"),
    ({"package": b"<html>login</html>"}, "wasn't the file I expected"),
    ({"status": 503}, "503"),
    ({"package": requests.ConnectionError("no route")}, "internet connection"),
    ({"package": requests.exceptions.SSLError("self-signed")}, "secure connection"),
    ({"answer": None}, "doesn't start on this PC"),
    # The way agent-desktop 1.4.1 says it.
    ({"answer": {"ok": True, "data": {"permissions": {"accessibility": {"state": "denied", "suggestion": "x"}}}}},
     "signed-in Windows session"),
])
def test_a_failed_install_leaves_nothing_behind_and_says_why(pc, change, words) -> None:
    vars(pc).update(change)
    with pytest.raises(adi.InstallError, match=words):
        adi.install()
    assert not [p for p in (pc.home / "tools").rglob("*") if p.is_file()]
    assert agent_desktop.is_available() is False and adi.is_offered() is True


def test_an_antivirus_is_named_with_the_folder_to_allow(pc, monkeypatch) -> None:
    def quarantined(args, exe=None, **kw):
        exe.unlink()

    monkeypatch.setattr(agent_desktop, "run", quarantined)
    with pytest.raises(adi.InstallError, match="antivirus") as problem:
        adi.install()
    assert "agent-desktop" in str(problem.value)

    def blocked(*args):
        error = OSError("blocked")
        error.winerror = 225
        raise error

    monkeypatch.setattr(adi.os, "replace", blocked)
    with pytest.raises(adi.InstallError, match="antivirus"):
        adi.install()


def test_two_taps_install_it_once(pc) -> None:
    adi._busy.acquire()
    try:
        with pytest.raises(adi.InstallError, match="already"):
            adi.install()
    finally:
        adi._busy.release()
    assert pc.downloads == 0


@pytest.mark.parametrize("system, machine, turned_off", [
    ("Linux", "x86_64", ""), ("Windows", "x86", ""), ("Windows", "AMD64", "false"),
])
def test_it_is_not_offered_where_it_cannot_work_or_is_off(pc, monkeypatch, system, machine, turned_off) -> None:
    monkeypatch.setattr(adi.platform, "system", lambda: system)
    monkeypatch.setattr(adi.platform, "machine", lambda: machine)
    monkeypatch.setenv("AGENT_DESKTOP_ENABLED", turned_off or "auto")
    assert adi.is_offered() is False and setup.agent_desktop_markup() is None
    with pytest.raises(adi.InstallError):
        adi.install()
    assert pc.downloads == 0


def test_a_copy_from_npm_is_used_and_left_alone(pc, monkeypatch) -> None:
    theirs = pc.home / "npm" / "agent-desktop.exe"
    theirs.parent.mkdir()
    theirs.write_bytes(b"MZ")
    monkeypatch.setattr(agent_desktop.shutil, "which", lambda name: str(theirs))
    agent_desktop.reset_cache()
    assert agent_desktop.find_executable() == theirs and adi.is_offered() is False
    assert adi.remove() is False and theirs.exists()


def test_an_update_of_the_bot_brings_its_own_copy_up_to_date(pc) -> None:
    old = pc.home / "tools" / "agent-desktop" / "1.0.9" / "agent-desktop.exe"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"MZ old")
    assert adi.needs_newer_copy() is True
    report = setup_check.Report()
    setup_check._check_agent_desktop(report)
    assert report.fixed and not report.offers and not old.exists()
    assert agent_desktop.find_executable().parent.name == adi.VERSION and adi.needs_newer_copy() is False


# ── From Telegram ─────────────────────────────────────────────────────────
class Chat:
    def __init__(self):
        self.said, self.markup, self.chat_id = [], None, 1

    async def reply_text(self, text, reply_markup=None, **kwargs):
        self.said.append(text)
        self.markup = reply_markup
        return self

    async def edit_text(self, text, reply_markup=None):
        return await self.reply_text(text, reply_markup)


def _buttons(markup) -> list[str]:
    return [button.callback_data for row in (markup.inline_keyboard if markup else []) for button in row]


def _run(work) -> None:
    async def go():
        await work
        for _ in range(300):
            if len(asyncio.all_tasks()) == 1:
                return
            await asyncio.sleep(0.01)

    asyncio.run(go())


def _setup(chat, *args):
    update = SimpleNamespace(message=chat, effective_user=SimpleNamespace(id=1))
    _run(setup.setup_command(update, SimpleNamespace(args=list(args), bot=None)))


def _tap(chat, data):
    async def edit(text, reply_markup=None):
        await chat.reply_text(text, reply_markup)

    query = SimpleNamespace(data=data, message=chat, edit_message_text=edit)
    _run(setup.handle_setup_callback(
        SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=1)), None))


@pytest.mark.parametrize("start", [
    lambda chat: _setup(chat, "agent-desktop"), lambda chat: _tap(chat, setup.INSTALL_CALLBACK),
])
def test_one_tap_or_command_installs_it_and_says_when_it_is_ready(pc, start) -> None:
    chat = Chat()
    start(chat)
    assert "downloading" in " ".join(chat.said) and "is ready, no restart needed" in chat.said[-1]
    assert agent_desktop.is_available()
    again = Chat()
    start(again)
    assert "already installed" in again.said[0] and pc.downloads == 1


def test_a_failed_tap_gives_the_reason_and_the_button_again(pc) -> None:
    pc.package = requests.ConnectionError("x")
    chat = Chat()
    _tap(chat, setup.INSTALL_CALLBACK)
    assert "internet connection" in chat.said[-1] and _buttons(chat.markup) == [setup.INSTALL_CALLBACK]


def test_it_can_be_removed_again(pc) -> None:
    adi.install()
    chat = Chat()
    _setup(chat, "agent-desktop", "remove")
    assert "Removed" in chat.said[0] and agent_desktop.is_available() is False


def test_setup_shows_what_is_left_and_explains_the_next_step(monkeypatch) -> None:
    from telegram import InlineKeyboardButton

    button = InlineKeyboardButton("x", callback_data="aim:all")
    chat = Chat()
    monkeypatch.setattr(setup, "parts", lambda user_id: [
        setup.Part("AI chat", False, "no AI is connected", "Connect an AI.", button),
        setup.Part("Your apps", True, "agent-desktop is installed"),
        setup.Part("Reading the screen", False, "Tesseract isn't installed", "Run pdagent setup."),
    ])
    _setup(chat)
    assert "2 steps are left" in chat.said[0] and "Next: Connect an AI." in chat.said[0]
    assert _buttons(chat.markup) == ["aim:all", "su:list"]
    monkeypatch.setattr(setup, "parts", lambda user_id: [setup.Part("Your apps", True, "fine")])
    _tap(chat, "su:list")
    assert "all set up" in chat.said[-1]


def test_one_part_that_cannot_be_checked_does_not_stop_setup(pc, monkeypatch) -> None:
    monkeypatch.setattr(setup, "_ai_part", lambda user_id: 1 / 0)
    assert "Your apps" in [part.name for part in setup.parts(1)]


def test_existing_users_are_offered_it_once_after_an_update(pc, monkeypatch) -> None:
    monkeypatch.setattr(setup_check, "app_path", lambda name: pc.home / name)
    for step in ("_check_packages", "_check_models", "_check_startup", "_check_remote", "_check_folders"):
        monkeypatch.setattr(setup_check, step, lambda *args: None)
    text, points = setup_check.check_at_start("9.0")
    assert "Recommended:" in text and "agent-desktop" in text and "Needs you" not in text
    assert _buttons(setup_check.markup(points)) == [setup.INSTALL_CALLBACK]
    assert setup_check.check_at_start("9.0") == ("", set())  # not at every start
    assert pc.downloads == 0  # nothing before the tap


# ── The first setup on the PC ─────────────────────────────────────────────
@pytest.fixture
def telegram(monkeypatch):
    world = SimpleNamespace(answers={}, typed=[], now=0.0)

    def ask(token, method, timeout=15, **params):
        answer = world.answers.get((token, method), (None, "offline"))
        return answer.pop(0) if isinstance(answer, list) else answer

    monkeypatch.setattr(configure, "_ask_telegram", ask)
    monkeypatch.setattr(configure.getpass, "getpass", lambda _prompt: world.typed.pop(0))
    monkeypatch.setattr("builtins.input", lambda _prompt: world.typed.pop(0))
    clock = SimpleNamespace(monotonic=lambda: world.now, sleep=lambda secs: setattr(world, "now", world.now + 20))
    monkeypatch.setattr(configure, "time", clock)
    return world


def test_a_wrong_token_is_noticed_while_the_user_is_there(telegram, capsys) -> None:
    telegram.typed = ["bad", "good"]
    telegram.answers = {("bad", "getMe"): (None, "refused"), ("good", "getMe"): ({"username": "my_bot"}, "")}
    assert configure._ask_bot_token() == ("good", "my_bot")
    out = capsys.readouterr().out
    assert "doesn't know this token" in out and "@my_bot" in out


def test_without_internet_the_token_is_kept(telegram) -> None:
    telegram.typed = ["good"]
    assert configure._ask_bot_token() == ("good", "")


def _message(user_id, name, is_bot=False):
    return {"message": {"from": {"id": user_id, "first_name": name, "is_bot": is_bot}}}


def test_the_user_id_is_read_from_their_message_and_confirmed(telegram) -> None:
    telegram.typed = ["", "n", "y"]
    telegram.answers = {("t", "getUpdates"): [
        ([], ""), ([_message(7, "Me"), _message(9, "Stranger"), {"message": None}, "odd"], "")]}
    assert configure._find_user_id("t", "my_bot") == "7"


@pytest.mark.parametrize("typed, answers, found", [
    (["12345"], None, "12345"),  # they know it
    ([""], (None, "busy"), ""),  # another copy of the bot is running
    ([""], ([], ""), ""),  # no message came
])
def test_the_user_id_can_always_be_typed(telegram, typed, answers, found) -> None:
    telegram.typed = typed
    telegram.answers = {("t", "getUpdates"): answers}
    assert configure._find_user_id("t", "my_bot") == found


def test_the_token_never_shows_when_telegram_cannot_be_reached(monkeypatch, capsys) -> None:
    def get(url, **kwargs):
        raise requests.ConnectionError(url)

    monkeypatch.setattr(requests, "get", get)
    assert configure._ask_telegram("123:SECRET", "getMe") == (None, "offline")
    assert "SECRET" not in capsys.readouterr().out


def test_the_pc_setup_installs_it_after_a_yes(pc, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    cli._ensure_agent_desktop()
    assert pc.downloads == 0 and "/setup" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    cli._ensure_agent_desktop()
    assert agent_desktop.is_available() and "agent-desktop installed." in capsys.readouterr().out


def test_the_first_setup_ends_with_what_to_do_next(monkeypatch, capsys) -> None:
    monkeypatch.setattr(Config, "load", classmethod(lambda cls: None))
    monkeypatch.setattr(Config, "TELEGRAM_BOT_USERNAME", "my_bot")
    cli._print_next_steps()
    out = capsys.readouterr().out
    assert "https://t.me/my_bot" in out and "/setup" in out
