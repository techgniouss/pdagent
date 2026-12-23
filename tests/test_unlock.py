"""Unlocking a locked PC from the viewer: who may, and that the PIN stays private."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import struct
from types import SimpleNamespace

import pytest

from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import remote, unlock_setup
from pocket_desk_agent.remote import tailscale, unlock, unlock_web, web_server
from pocket_desk_agent.remote.session import RemoteSession, get_for_user
from tests.test_remote_new_pc import _Bot

PIN = "4815162342"
HOST = "pc.words.ts.net"
ME = {"Tailscale-User-Login": "Me@example.com", "X-Forwarded-Host": HOST, "Origin": f"https://{HOST}"}


class _Helper:
    """The helper's end of the pipe, with its rules."""

    def __init__(self) -> None:
        self.locked, self.off, self.left, self.typed, self.calls, self.dies = True, False, 2, [], 0, False
        self.out = b""

    def connect(self):
        self.calls += 1
        self.dies = False
        return self

    def close(self) -> None:
        self.out = b""

    def write(self, message) -> None:
        if self.dies:
            raise unlock.HelperError("went away")
        command, size = struct.unpack("<BH", message[:3])
        data = bytes(message[3:])
        assert len(data) == size
        answer, more = unlock.DONE, b""
        if command == 5:
            self.off = True
        elif self.off:
            answer = unlock.TURNED_OFF
        elif not self.locked:
            answer = unlock.NOT_LOCKED
        elif command == 2:
            more = struct.pack("<II", 4, 2) + bytes(range(32))
        elif command == 4:
            if self.left == 0:
                answer = unlock.NO_TRIES_LEFT
            else:
                self.typed.append(data.decode())
                good = data.decode() == PIN
                answer = unlock.DONE if good else unlock.STILL_LOCKED
                self.locked, self.left = not good, 2 if good else self.left - 1
                more = bytes([self.left])
        if command == 1:
            more = bytes([unlock.PROTOCOL, self.locked, self.left])
        self.out += struct.pack("<BI", answer, len(more)) + more

    def read(self, size: int) -> bytes:
        got, self.out = self.out[:size], self.out[size:]
        assert len(got) == size
        return got


@pytest.fixture
def helper(monkeypatch):
    fake = _Helper()
    monkeypatch.setattr(unlock, "_connect", fake.connect)
    monkeypatch.setattr(unlock, "is_locked", lambda: fake.locked)
    monkeypatch.setattr(unlock, "installed", lambda: True)
    monkeypatch.setattr(unlock_web, "_account", (0.0, ""))
    monkeypatch.setattr(tailscale, "look", lambda start=True: tailscale.State(
        tailscale.READY, address=HOST, account="me@example.com"))
    return fake


# ── The pipe ────────────────────────────────────────────────────────────
def test_the_messages_are_the_ones_the_helper_knows() -> None:
    """Both ends must agree, so the numbers are read from the Rust side."""
    import re
    from pathlib import Path

    rust = (Path(__file__).parents[1] / "helper" / "src" / "protocol.rs").read_text(encoding="utf-8")
    numbers = dict(re.findall(r"pub const (\w+): (?:u8|usize) = (\d+);", rust))
    ours = {"VERSION": unlock.PROTOCOL, "STATUS": unlock._STATUS, "PICTURE": unlock._PICTURE, "WAKE": unlock._WAKE,
            "PIN": unlock._PIN, "TURN_OFF": unlock._TURN_OFF, "MIN_PIN": unlock.MIN_PIN, "MAX_PIN": unlock.MAX_PIN}
    assert {name: int(numbers[name]) for name in ours} == ours
    answers = re.findall(r"^    (\w+) = (\d+),$", rust, re.M)
    assert len(answers) == 8
    for name, number in answers:
        assert getattr(unlock, re.sub(r"(?<!^)(?=[A-Z])", "_", name).upper()) == int(number)
    service = (Path(__file__).parents[1] / "helper" / "src" / "service.rs").read_text(encoding="utf-8")
    assert unlock.PIPE in service


def test_a_pin_is_wiped_and_only_digits_are_taken(helper) -> None:
    screen = unlock.LockScreen()
    pin = bytearray(PIN.encode())
    assert screen.enter(pin) == (unlock.DONE, 2) and set(pin) == {0} and helper.typed == [PIN]
    for wrong in (b"", b"123", b"12a4", b"1234\n", b"1" * 65):
        pin = bytearray(wrong)
        assert screen.enter(pin) == (unlock.BAD_REQUEST, None) and set(pin) <= {0}
    assert helper.typed == [PIN]


def test_a_helper_that_ended_is_called_again_but_a_pin_is_never_sent_twice(helper) -> None:
    screen = unlock.LockScreen()
    assert screen.status().ready
    helper.dies = True
    assert screen.status().ready and helper.calls == 2
    helper.dies = True  # it notices before the PIN goes out
    assert screen.enter(bytearray(b"1111")) == (unlock.STILL_LOCKED, 1) and helper.typed == ["1111"]

    write, sent = helper.write, []

    def lost(message) -> None:
        if message[0] == unlock._PIN:
            sent.append(1)
            raise unlock.HelperError("went away")
        write(message)

    helper.write = lost
    with pytest.raises(unlock.HelperError):
        screen.enter(bytearray(b"2222"))
    assert sent == [1]


def test_a_helper_of_another_version_is_not_used(helper, monkeypatch) -> None:
    monkeypatch.setattr(unlock, "PROTOCOL", 2)
    monkeypatch.setattr(helper, "write", lambda message: setattr(helper, "out", b"\0\3\0\0\0\1\1\2"))
    with pytest.raises(unlock.HelperError, match="Update both"):
        unlock.LockScreen().status()


# ── The viewer's routes ─────────────────────────────────────────────────
def _visit(scenario, **session_changes):
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        session = RemoteSession.create(71, 71, 1, 10, 60, 1280)
        session.link_mode, session.base_url, session.bot = "tailscale-private", f"https://{HOST}", _Bot()
        for name, value in session_changes.items():
            setattr(session, name, value)
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            client.session.cookie_jar.update_cookies({web_server.COOKIE_NAME: session.token})
            result = await scenario(client, session)
        await asyncio.sleep(0)
        for callback in session.on_teardown:
            await callback()
        session.torn_down = True
        get_for_user(71)
        return result

    return asyncio.run(go())


def test_the_pin_unlocks_and_every_try_is_told(helper, caplog) -> None:
    caplog.set_level(logging.DEBUG)

    async def scenario(client, session):
        state = await (await client.get("/unlock", headers=ME)).json()
        assert state == {"ok": True, "show": True, "left": 2}
        picture = await client.get("/unlock/picture", headers=ME)
        assert picture.content_type == "image/jpeg" and (await picture.read())[:2] == b"\xff\xd8"
        assert (await (await client.post("/unlock/wake", headers=ME)).json())["ok"]
        wrong = await (await client.post("/unlock/pin", data=b"1111", headers=ME)).json()
        assert (wrong["ok"], wrong["left"]) == (False, 1) and "one more try" in wrong["message"]
        right = await (await client.post("/unlock/pin", data=PIN.encode(), headers=ME)).json()
        assert right["ok"] and session.keyframe_requests == 1
        assert (await (await client.get("/unlock", headers=ME)).json())["show"] is False  # not locked any more
        await asyncio.sleep(0.01)
        return [text for text, _ in session.bot.sent]

    told = _visit(scenario)
    assert len(told) == 2 and "didn't unlock" in told[0] and "was unlocked" in told[1]
    assert PIN not in caplog.text + str(told) and "1111" not in caplog.text + str(told)


def test_after_two_wrong_ones_the_box_goes_away(helper) -> None:
    async def scenario(client, session):
        for left in (1, 0):
            answer = await (await client.post("/unlock/pin", data=b"1111", headers=ME)).json()
            assert answer["left"] == left
        assert "Unlock the PC once at the PC" in answer["message"]
        state = await (await client.get("/unlock", headers=ME)).json()
        assert not state["show"] and "Unlock the PC once at the PC" in state["message"]
        answer = await (await client.post("/unlock/pin", data=PIN.encode(), headers=ME)).json()
        assert not answer["ok"] and helper.typed == ["1111", "1111"]

    _visit(scenario)


_SPARE = SimpleNamespace(returncode=None)


@pytest.mark.parametrize("headers, session", [
    ({}, {"link_mode": "quick"}), ({}, {"link_mode": "tailscale"}), ({}, {"link_mode": "cloudflare"}),
    ({}, {"spare_proc": _SPARE}),                               # Cloudflare's link may still lead here
    ({"Tailscale-Funnel-Request": "?1"}, {}), ({"Cf-Connecting-IP": "1.2.3.4"}, {}),
    ({"X-Forwarded-Host": "evil.example"}, {}), ({"X-Forwarded-Host": ""}, {}),
    ({"Tailscale-User-Login": "other@example.com"}, {}), ({"Tailscale-User-Login": ""}, {}),
    ({"Tailscale-User-Login": None}, {}), ({"Tailscale-User-Login": "me@example.com, other@example.com"}, {}),
])
def test_only_the_private_link_and_the_pcs_own_account_get_through(helper, headers, session) -> None:
    sent = {name: value for name, value in {**ME, **headers}.items() if value is not None}
    if "X-Forwarded-Host" in headers:
        sent["Host"] = HOST if headers["X-Forwarded-Host"] else "127.0.0.1:9000"
        sent["Origin"] = f"https://{sent['Host']}"

    async def scenario(client, _session):
        state = await (await client.get("/unlock", headers=sent)).json()
        assert state["show"] is False and state["message"] in (unlock_web.LINK_TEXT, unlock_web.ACCOUNT_TEXT)
        for path in ("/unlock/picture",):
            assert (await client.get(path, headers=sent)).content_type == "application/json"
        for path in ("/unlock/wake", "/unlock/pin"):
            answer = await client.post(path, data=PIN.encode(), headers=sent)
            assert not (await answer.json())["ok"]

    _visit(scenario, **session)
    assert helper.typed == [] and helper.calls == 0


def test_a_visitor_from_the_local_network_gets_nothing(helper, monkeypatch) -> None:
    """With another bind address someone could reach the port directly and write any header."""
    request = SimpleNamespace(transport=SimpleNamespace(get_extra_info=lambda name: ("192.168.1.9", 5)))
    assert not unlock_web._from_this_pc(request)
    for address, here in (("127.0.0.1", True), ("::1", True), ("", False), ("::ffff:10.0.0.1", False)):
        request.transport.get_extra_info = lambda name, address=address: (address, 5)
        assert unlock_web._from_this_pc(request) is here


def test_the_account_of_a_pc_that_signed_out_lets_nobody_in(helper, monkeypatch) -> None:
    monkeypatch.setattr(tailscale, "look", lambda start=True: tailscale.State(tailscale.SIGNED_OUT))

    async def scenario(client, _session):
        for login in ("", "me@example.com"):
            state = await (await client.get("/unlock", headers={**ME, "Tailscale-User-Login": login})).json()
            assert state["message"] == unlock_web.ACCOUNT_TEXT

    _visit(scenario)


def test_no_cookie_or_a_strange_page_gets_nothing(helper) -> None:
    async def scenario(client, _session):
        assert (await client.post("/unlock/pin", data=PIN.encode(), headers={**ME, "Origin": "https://evil.example"})).status == 401
        without = {name: value for name, value in ME.items() if name != "Origin"}
        assert (await client.post("/unlock/pin", data=PIN.encode(), headers=without)).status == 401
        client.session.cookie_jar.clear()
        for path in ("/unlock", "/unlock/picture"):
            assert (await client.get(path, headers=ME)).status == 401
        assert (await client.post("/unlock/pin", data=PIN.encode(), headers=ME)).status == 401

    _visit(scenario)
    assert helper.typed == []


def test_without_the_helper_the_page_says_what_it_always_said(helper, monkeypatch) -> None:
    monkeypatch.setattr(unlock, "installed", lambda: False)

    async def scenario(client, _session):
        assert await (await client.get("/unlock", headers=ME)).json() == {"ok": False, "show": False}

    _visit(scenario)


# ── The chat ────────────────────────────────────────────────────────────
def _tap(action="show"):
    bot = _Bot()

    async def go():
        await unlock_setup.handle(action, chat_id=7, bot=bot)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not unlock_setup._installing and bot.sent:
                break

    asyncio.run(go())
    return bot.sent


def _data(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def test_nothing_shows_while_there_is_no_helper_to_install(monkeypatch) -> None:
    monkeypatch.setattr(Config, "REMOTE_TUNNEL", "quick")
    monkeypatch.setattr(unlock, "_on_windows", lambda: True)
    monkeypatch.setattr(unlock, "installed", lambda: False)
    assert unlock.RELEASE is None, "a release needs its real SHA-256, and the user's yes"
    assert "rmt:pin" not in _data(remote._setup_markup())
    monkeypatch.setattr(unlock, "installed", lambda: True)
    assert "rmt:pin" in _data(remote._setup_markup())


def test_the_page_says_how_it_stands_and_turns_it_off(helper) -> None:
    text, markup = _tap()[0]
    assert "It's ready" in text and "rmt:pin:off" in _data(markup)
    helper.left = 0
    assert "Two PINs didn't work" in _tap()[0][0]
    text, markup = _tap("off")[0]
    assert "Turned off" in text and "needs a Yes at the PC" in text and helper.off and "rmt:pin:off" not in _data(markup)


def test_a_pin_typed_in_the_chat_is_taken_out_of_it(helper) -> None:
    bot, deleted = _Bot(), []

    async def delete_message(chat_id, message_id):
        deleted.append((chat_id, message_id))

    bot.delete_message = delete_message
    update = SimpleNamespace(message=SimpleNamespace(message_id=5), effective_chat=SimpleNamespace(id=7))
    asyncio.run(unlock_setup.unlock_command(update, SimpleNamespace(args=[PIN], bot=bot)))
    assert deleted == [(7, 5)] and helper.typed == [] and PIN not in bot.sent[0][0]
    assert "deleted your message" in bot.sent[0][0]


class _HeldFile:
    open_now = False

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        _HeldFile.open_now = True
        return self

    def __exit__(self, *exc):
        _HeldFile.open_now = False

    def sha256(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()


@pytest.mark.parametrize("trouble, says", [
    ("", "is on the PC"), ("other file", "isn't the published helper"), ("nobody", "Nobody pressed Yes"),
    ("failed", "didn't finish"),
])
def test_only_the_published_helper_is_installed(helper, monkeypatch, trouble, says) -> None:
    program, started = b"MZ helper", []
    monkeypatch.setattr(unlock, "_on_windows", lambda: True)
    monkeypatch.setattr(unlock, "RELEASE", unlock.Release("1", "https://example.com/x", hashlib.sha256(program).hexdigest()))
    monkeypatch.setattr(unlock, "_download", lambda release, target: target.write_bytes(
        b"MZ other" if trouble == "other file" else program))
    monkeypatch.setattr(unlock, "_Held", _HeldFile)
    monkeypatch.setattr(unlock, "_own_sid", lambda: "S-1-5-21-1-2-3-1001")

    def run(path, arguments):
        assert _HeldFile.open_now, "nothing may change the file before the installation has ended"
        started.append(arguments)
        if trouble == "nobody":
            raise unlock.HelperError("Nobody pressed Yes on the PC's screen.")
        return 1 if trouble == "failed" else 0

    monkeypatch.setattr(unlock, "_run_as_administrator", run)
    sent = _tap("install")
    assert says in sent[-1][0] and started == ([] if trouble == "other file" else ["install S-1-5-21-1-2-3-1001"])
    assert not unlock_setup._installing
