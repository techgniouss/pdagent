"""Tailscale as the second way into /remote, and its setup from Telegram."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import stat
import sys
import textwrap
from types import SimpleNamespace

import pytest

from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import remote, tailscale_setup
from pocket_desk_agent.log_redaction import redact_secrets
from pocket_desk_agent.remote import health, tailscale, tunnel
from tests.test_pc_findings import LINK, NOT_YET, OPEN, _callbacks, _until, late  # noqa: F401
from tests.test_remote_new_pc import _Bot, _Proc

TS = "https://pc.words.ts.net"
READY = tailscale.State(tailscale.READY, address="pc.words.ts.net", account="me@example.com", has_phone=True, phone_on=True)


# ── What Tailscale says ─────────────────────────────────────────────────
def _status(**changes) -> dict:
    base = {
        "BackendState": "Running",
        "Self": {"DNSName": "PC.words.ts.net.", "UserID": 1, "OS": "windows"},
        "User": {"1": {"LoginName": "me@example.com"}},
        "CertDomains": ["pc.words.ts.net"],
        "Peer": {"a": {"OS": "android", "UserID": 1, "Online": True}},
    }
    base.update(changes)
    return base


@pytest.mark.parametrize("changes, step", [
    ({}, tailscale.READY),
    ({"BackendState": "NeedsLogin", "Self": {}, "User": None, "Peer": None, "CertDomains": None}, tailscale.SIGNED_OUT),
    ({"BackendState": "NeedsMachineAuth"}, tailscale.NOT_APPROVED),
    ({"BackendState": "Stopped"}, tailscale.TURNED_OFF),
    ({"BackendState": "Starting"}, tailscale.CONNECTING),
    ({"BackendState": "NoState"}, tailscale.CONNECTING),
    ({"CertDomains": None}, tailscale.NO_HTTPS),
    ({"Peer": None}, tailscale.NO_DEVICE),
    # Someone else's phone, one whose sign-in ended, and one only shared with this account don't count.
    ({"Peer": {"a": {"OS": "iOS", "UserID": 2, "Online": True}}}, tailscale.NO_DEVICE),
    ({"Peer": {"a": {"OS": "iOS", "UserID": 1, "Expired": True}}}, tailscale.NO_DEVICE),
    ({"Peer": {"a": {"OS": "iOS", "UserID": 1, "ShareeNode": True}}}, tailscale.NO_DEVICE),
])
def test_the_one_missing_step_is_found(changes, step) -> None:
    state = tailscale._read(_status(**changes))
    assert state.step == step and state.usable is (step == tailscale.READY)


def test_phones_and_the_end_of_the_sign_in_are_read() -> None:
    soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3, hours=1)).isoformat().replace("+00:00", "Z")
    me = {"DNSName": "pc.words.ts.net.", "UserID": 1, "KeyExpiry": soon}
    state = tailscale._read(_status(Self=me, Peer={"a": {"OS": "iOS", "UserID": 1, "Online": False}}))
    assert (state.has_phone, state.phone_on, state.days_left) == (True, False, 3)
    assert "in 3 days" in tailscale_setup.expiry_note(state)
    laptop = tailscale._read(_status(Peer={"a": {"OS": "linux", "UserID": 1, "Online": True}}))
    assert laptop.usable and not laptop.has_phone and laptop.days_left is None
    assert tailscale_setup.expiry_note(laptop) == ""
    # Nanoseconds, as Tailscale writes them, and rubbish.
    assert tailscale._days_left("2020-01-01T00:00:00.123456789Z") == 0 and tailscale._days_left("soon") is None
    # A PC that belongs to no person: any person's phone will do.
    tagged = tailscale._read(_status(Self={"DNSName": "pc.w.ts.net.", "UserID": 9, "Tags": ["tag:pc"]}))
    assert tagged.usable


@pytest.mark.parametrize("answer, step", [
    ((1, "", "failed to connect to local Tailscale service; is Tailscale running?"), tailscale.NOT_RUNNING),
    ((None, "", "TimeoutExpired"), tailscale.NOT_RUNNING),
    ((1, "", "Tailscale already in use by PC\\anna, pid 12"), tailscale.OTHER_USER),
])
def test_a_tailscale_that_does_not_answer(monkeypatch, answer, step) -> None:
    started = []
    monkeypatch.setattr(tunnel, "resolve_tailscale", lambda: "ts")
    monkeypatch.setattr(tailscale, "_run", lambda args, timeout: answer)
    monkeypatch.setattr(tailscale, "start_app", started.append)
    monkeypatch.setattr(tailscale, "_CONNECT_WAIT_SECS", 0.01)
    monkeypatch.setattr(tailscale, "_POLL_SECS", 0.01)
    assert tailscale.look().step == step
    assert started == ([] if step == tailscale.OTHER_USER else ["ts"])


def test_not_installed(monkeypatch) -> None:
    def missing():
        raise tunnel.TailscaleMissingError("no")

    monkeypatch.setattr(tunnel, "resolve_tailscale", missing)
    assert tailscale.look().step == tailscale.MISSING


def test_the_install_is_judged_by_what_is_there(monkeypatch) -> None:
    monkeypatch.setattr(tailscale.platform, "system", lambda: "Windows")
    monkeypatch.setattr(tailscale, "winget_available", lambda: True)
    calls = []

    def run(args, timeout):
        calls.append(args)
        return 1, "", ""

    def missing():
        raise tunnel.TailscaleMissingError("no")

    monkeypatch.setattr(tailscale, "_run", run)
    monkeypatch.setattr(tunnel, "resolve_tailscale", lambda: "ts")
    assert tailscale.install() == "" and "Tailscale.Tailscale" in calls[0]
    monkeypatch.setattr(tunnel, "resolve_tailscale", missing)
    assert "nobody pressed Yes" in tailscale.install()
    monkeypatch.setattr(tailscale, "_run", lambda args, timeout: (None, "", ""))
    assert "still asking for permission" in tailscale.install()
    monkeypatch.setattr(tailscale, "winget_available", lambda: False)
    assert "winget" in tailscale.install()


def test_the_sign_in_page_never_reaches_the_log() -> None:
    line = "To authenticate, visit: https://login.tailscale.com/a/0123456789abcdef now"
    assert "0123456789" not in redact_secrets(line) and "login.tailscale.com" in redact_secrets(line)


# ── The address ─────────────────────────────────────────────────────────
def test_an_address_in_use_moves_the_viewer_next_to_it(monkeypatch) -> None:
    calls = []

    async def spawn(*argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return _Proc(["error: listener already exists for port 443"], stays_open=False)
        return _Proc(["Available within your tailnet:", "", f"{TS}:8443/", "|-- proxy http://127.0.0.1:9000"])

    async def go():
        proc, url = await tunnel.start_tailscale(9000, public=False)
        await tunnel.stop_tunnel(proc)
        return url

    monkeypatch.setattr(tunnel, "resolve_tailscale", lambda: "ts")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert asyncio.run(go()) == f"{TS}:8443"
    assert calls == [("ts", "serve", "9000"), ("ts", "serve", "--https=8443", "9000")]


# ── /remote with a second way in ────────────────────────────────────────
@pytest.fixture
def both(late, monkeypatch):  # noqa: F811
    """/remote with Cloudflare's link late and Tailscale ready."""
    late.state, late.ts = READY, []

    async def start_tailscale(port, public):
        assert public is False
        late.ts.append(_Proc([]))
        return late.ts[-1], TS

    monkeypatch.setattr(tailscale, "look", lambda: late.state)
    monkeypatch.setattr(tunnel, "start_tailscale", start_tailscale)
    monkeypatch.setattr(health, "probe", lambda url, probe_id: OPEN)
    monkeypatch.setattr(Config, "REMOTE_TAILSCALE_BACKUP", True)
    return late


def test_a_late_link_brings_the_tailscale_link_and_the_opened_one_stays(both) -> None:
    async def scenario(world):
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        assert ok and text.startswith("⏳ Cloudflare's link isn't online yet") and f"Open: {TS}?t=" in text
        assert not session.waiting and session.base_url == TS and session.spare_proc is world.procs[0]
        assert "Still waiting for: quick link" in remote.status_text(7)
        # The phone opens the Tailscale link: Cloudflare's is closed and its wait ends.
        session.entered("pc.words.ts.net")
        await _until(lambda: world.procs[0].returncode is not None and session.link_task.done())
        assert world.ts[0].returncode is None and session.spare_proc is None and session.base_url == TS
        world.look = OPEN
        await asyncio.sleep(0.05)
        assert world.bot.sent == [] and not session.torn_down

    both.run(scenario)


@pytest.mark.parametrize("opened, stays", [("cloudflare", LINK), ("tailscale", TS), ("stranger", LINK)])
def test_when_both_links_work_the_first_one_opened_stays(both, opened, stays) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        world.look = OPEN
        await _until(lambda: world.bot.sent)
        text, markup = world.bot.sent[0]
        assert "Cloudflare's link is online too" in text and f"{LINK}?t=" in text and "rmt:new" in _callbacks(markup)
        # Nobody opened the Tailscale link, so the buttons give out this one now.
        assert session.base_url == LINK and session.spare_url == TS and session.spare_ready
        assert "Also open: Tailscale" in remote.status_text(7)
        host = {"cloudflare": LINK, "tailscale": TS}.get(opened, "https://127.0.0.1")[8:]
        session.entered(host)
        await asyncio.sleep(0.05)
        assert session.base_url == stays and not session.torn_down
        ended = (world.procs[0].returncode is not None, world.ts[0].returncode is not None)
        assert ended == {"cloudflare": (False, True), "tailscale": (True, False), "stranger": (False, False)}[opened]
        await remote.stop_remote_session(7)
        assert world.procs[0].returncode is not None and world.ts[0].returncode is not None

    both.run(scenario)


def test_a_link_that_never_comes_leaves_the_tailscale_one_alone(both, monkeypatch) -> None:
    monkeypatch.setattr(remote, "_LINK_WAIT_SECS", 0.05)

    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        await _until(lambda: world.procs[0].returncode is not None)
        assert not session.torn_down and session.base_url == TS and world.bot.sent == []

    both.run(scenario)


def test_the_other_link_goes_on_when_one_stops(both) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        world.ts[0].returncode = 1
        await _until(lambda: world.bot.sent)
        assert "The Tailscale link stopped" in world.bot.sent[0][0] and session.waiting and not session.torn_down
        world.look = OPEN
        await _until(lambda: len(world.bot.sent) == 2)
        assert "Your link is online" in world.bot.sent[1][0] and session.base_url == LINK

    both.run(scenario)


def test_the_tailscale_link_takes_over_when_cloudflares_stops_unopened(both) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        world.look = OPEN
        await _until(lambda: world.bot.sent)
        world.procs[0].returncode = 1
        await _until(lambda: len(world.bot.sent) == 2)
        assert f"Open: {TS}?t=" in world.bot.sent[1][0] and session.base_url == TS and not session.torn_down

    both.run(scenario)


def test_a_link_that_fails_goes_through_tailscale(both, monkeypatch) -> None:
    async def refuse(port):
        raise RuntimeError("Cloudflare isn't giving your network another quick link right now")

    monkeypatch.setattr(tunnel, "start_tunnel", refuse)

    async def scenario(world):
        world.state = tailscale.State(tailscale.READY, address="pc.words.ts.net", has_phone=True, days_left=1)
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert ok and "goes through Tailscale" in text and "looks off on your phone" in text and "ends tomorrow" in text
        assert remote.get_for_user(7).link_mode == "tailscale-private"
        await remote.stop_remote_session(7)
        # Not set up: the reason as before, with the button.
        world.state = tailscale.State(tailscale.SIGNED_OUT)
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert not ok and "another quick link" in text and _callbacks(remote.failure_markup(text)) == ["rmt:ts"]
        assert remote.get_for_user(7) is None

    both.run(scenario)


def test_a_link_that_reaches_nothing_goes_through_tailscale(both, monkeypatch) -> None:
    monkeypatch.setattr(health, "check_link", lambda url, probe_id: health.LinkCheck(health.OTHER_SERVER))

    async def scenario(world):
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert ok and f"Open: {TS}?t=" in text and world.procs[0].returncode is not None

    both.run(scenario)


@pytest.mark.parametrize("why", ["off", "own mode", "serve fails"])
def test_no_backup_where_it_is_not_wanted_or_does_not_work(both, monkeypatch, why) -> None:
    async def broken(port, public):
        raise RuntimeError("no")

    async def scenario(world):
        if why == "off":
            monkeypatch.setattr(Config, "REMOTE_TAILSCALE_BACKUP", False)
        elif why == "serve fails":
            monkeypatch.setattr(tunnel, "start_tailscale", broken)
        else:
            monkeypatch.setattr(Config, "REMOTE_TUNNEL", "cloudflare")
            monkeypatch.setattr(health, "check_link", lambda url, probe_id: health.LinkCheck(health.NO_VIEWER))
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert world.ts == []
        if why == "own mode":
            assert not ok and "localhost" in text and remote.failure_markup(text) is None
        else:
            assert ok and "isn't online yet" in text and remote.get_for_user(7).waiting

    both.run(scenario)


def test_a_session_that_waits_gets_its_link_when_setup_ends(both) -> None:
    async def scenario(world):
        world.state = tailscale.State(tailscale.NO_DEVICE)
        await remote.start_remote_session(7, 7, world.bot)
        assert remote.get_for_user(7).waiting and world.ts == []
        world.state = READY
        await tailscale_setup.handle("show", user_id=7, chat_id=7, private=True, bot=world.bot)
        assert len(world.ts) == 1 and any(f"Open: {TS}?t=" in text for text, _ in world.bot.sent)
        # Asked again, nothing more is opened.
        await tailscale_setup.handle("show", user_id=7, chat_id=7, private=True, bot=world.bot)
        assert len(world.ts) == 1

    both.run(scenario)


def test_a_link_that_comes_online_meanwhile_wins(both, monkeypatch) -> None:
    async def slow(port, public):
        session = remote.get_for_user(7)
        both.look = OPEN
        await _until(lambda: not session.waiting)
        both.ts.append(_Proc([]))
        return both.ts[-1], TS

    monkeypatch.setattr(tunnel, "start_tailscale", slow)

    async def scenario(world):
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        assert ok and "came online" in text and session.base_url == LINK
        assert world.ts[0].returncode is not None and session.spare_proc is None

    both.run(scenario)


def test_opening_the_viewer_reports_the_address_it_was_opened_at() -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from pocket_desk_agent.remote import web_server
    from pocket_desk_agent.remote.session import RemoteSession

    async def go():
        session, opened = RemoteSession.create(70, 70, 1, 10, 60, 1280), []
        session.on_entry = opened.append
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            await client.get("/", headers={"Host": "pc.words.ts.net"})  # no link code
            await client.get("/healthz", headers={"Host": "pc.words.ts.net"})
            assert opened == []
            await client.get(f"/?t={session.link_token}", headers={"Host": "PC.words.ts.net:8443"})
        session.torn_down = True
        return opened

    assert asyncio.run(go()) == ["pc.words.ts.net:8443"]


# ── The setup pages ─────────────────────────────────────────────────────
def _urls(markup):
    return [button.url for row in markup.inline_keyboard for button in row if button.url]


@pytest.mark.parametrize("step, button", [
    (tailscale.MISSING, "install"), (tailscale.SIGNED_OUT, "signin"), (tailscale.TURNED_OFF, "signin"),
    (tailscale.NO_HTTPS, "https"), (tailscale.NO_DEVICE, None), (tailscale.NOT_APPROVED, None),
    (tailscale.OTHER_USER, None), (tailscale.CONNECTING, None), (tailscale.NOT_RUNNING, None),
])
def test_every_step_has_a_page_and_a_way_on(step, button) -> None:
    text, markup = tailscale_setup.page(tailscale.State(step, address="pc.words.ts.net"))
    data = _callbacks(markup)
    assert text and "rmt:ts:show" in data and (button is None or f"rmt:ts:{button}" in data)
    assert all(len(item.encode()) <= 64 for item in data if item)


def test_the_ready_page_can_turn_the_backup_off(monkeypatch) -> None:
    monkeypatch.setattr(Config, "REMOTE_TAILSCALE_BACKUP", True)
    text, markup = tailscale_setup.page(READY)
    assert "by itself" in text and "rmt:ts:backup:off" in _callbacks(markup)
    monkeypatch.setattr(Config, "REMOTE_TAILSCALE_BACKUP", False)
    text, markup = tailscale_setup.page(READY)
    assert "turned that off" in text and "rmt:ts:backup:on" in _callbacks(markup)


def _setup(monkeypatch, scenario) -> list:
    bot = _Bot()

    async def go():
        await scenario(bot)
        task = tailscale_setup._running
        if task is not None:
            await task

    asyncio.run(go())
    assert tailscale_setup._running is None
    return bot.sent


async def _tap(bot, action, private=True):
    await tailscale_setup.handle(action, user_id=7, chat_id=7, private=private, bot=bot)


def test_signing_in_from_the_phone(monkeypatch) -> None:
    async def sign_in(on_link):
        await on_link("https://login.tailscale.com/a/secret")
        return tailscale.State(tailscale.NO_HTTPS, address="pc.words.ts.net", account="me@example.com")

    monkeypatch.setattr(tailscale, "sign_in", sign_in)
    sent = _setup(monkeypatch, lambda bot: _tap(bot, "signin"))
    page = next(item for item in sent if item[1] and _urls(item[1]))
    assert _urls(page[1]) == ["https://login.tailscale.com/a/secret"] and "secret" not in page[0]
    assert any("me@example.com" in text and "rmt:ts:signout" in _callbacks(markup) for text, markup in sent if markup)
    assert "rmt:ts:https" in _callbacks(sent[-1][1])


def test_a_sign_in_page_that_ran_out(monkeypatch) -> None:
    async def sign_in(on_link):
        await on_link("https://login.tailscale.com/a/secret")
        return tailscale.State(tailscale.SIGNED_OUT)

    monkeypatch.setattr(tailscale, "sign_in", sign_in)
    sent = _setup(monkeypatch, lambda bot: _tap(bot, "signin"))
    assert "isn't signed in yet" in sent[-1][0] and "rmt:ts:signin" in _callbacks(sent[-1][1])


def test_the_steps_stay_out_of_groups(monkeypatch) -> None:
    async def never(on_link):
        raise AssertionError

    monkeypatch.setattr(tailscale, "sign_in", never)
    sent = _setup(monkeypatch, lambda bot: _tap(bot, "signin", private=False))
    assert len(sent) == 1 and "private chat" in sent[0][0]


def test_an_error_never_repeats_the_sign_in_page(monkeypatch, caplog) -> None:
    async def broken(on_link):
        raise RuntimeError("https://login.tailscale.com/a/secret")

    monkeypatch.setattr(tailscale, "sign_in", broken)
    sent = _setup(monkeypatch, lambda bot: _tap(bot, "signin"))
    assert "didn't work" in sent[-1][0] and "secret" not in str(sent) + caplog.text


def test_a_new_tap_starts_the_step_over_but_not_an_install(monkeypatch) -> None:
    started, gate = [], None

    async def sign_in(on_link):
        started.append("signin")
        await asyncio.sleep(0 if len(started) > 1 else 60)
        return tailscale.State(tailscale.SIGNED_OUT)

    def install():
        started.append("install")
        while not gate.is_set():
            pass
        return "nope"

    import threading

    gate = threading.Event()
    monkeypatch.setattr(tailscale, "sign_in", sign_in)
    monkeypatch.setattr(tailscale, "install", install)

    async def twice(bot):
        await _tap(bot, "signin")
        await asyncio.sleep(0.01)
        await _tap(bot, "signin")
        await tailscale_setup._running
        assert started == ["signin", "signin"]
        await _tap(bot, "install")
        await asyncio.sleep(0.05)
        await _tap(bot, "install")
        assert "still installing" in bot.sent[-1][0]
        gate.set()

    sent = _setup(monkeypatch, twice)
    assert started.count("install") == 1 and "nope" in sent[-1][0]


def test_the_backup_setting_is_saved(monkeypatch) -> None:
    saved = []
    monkeypatch.setattr(remote, "_save_remote_setting", lambda *args: saved.append(args))
    monkeypatch.setattr(tailscale, "look", lambda: READY)
    _setup(monkeypatch, lambda bot: _tap(bot, "backup:off"))
    assert saved == [("tailscale_backup", "REMOTE_TAILSCALE_BACKUP", "false")]


# ── The real command flow, against a stand-in for Tailscale's program ───
_STAND_IN = '''#!{python}
import json, os, sys, time
box = {box!r}
def read():
    return json.load(open(box))
def write(**changes):
    data = read(); data.update(changes)
    with open(box + ".new", "w") as handle:
        json.dump(data, handle)
    os.replace(box + ".new", box)
args = sys.argv[1:]
write(calls=read()["calls"] + [args])
if args == ["status", "--json"]:
    now = read()
    print(json.dumps({{
        "BackendState": now["backend"], "Self": {{"DNSName": now["name"] + ".words.ts.net.", "UserID": 1}},
        "User": {{"1": {{"LoginName": "me@example.com"}}}},
        "CertDomains": ["x"] if now["https"] else None,
        "Peer": {{"a": {{"OS": "iOS", "UserID": 1, "Online": True}}}},
    }}))
elif args == ["up"]:
    print("\\nTo authenticate, visit:\\n\\n\\thttps://login.tailscale.com/a/secret\\n", file=sys.stderr, flush=True)
    while not read()["opened"]:
        time.sleep(0.02)
    write(backend="Running")
    print("Success.", file=sys.stderr)
elif args[0] == "serve":
    if not read()["https"]:
        print("\\nServe is not enabled on your tailnet.\\nTo enable, visit:\\n\\n         https://login.tailscale.com/f/serve?node=n1\\n", flush=True)
        while not read()["https"]:
            time.sleep(0.02)
        print("Success.", flush=True)
    print("Available within your tailnet:\\n\\nhttps://" + read()["name"] + ".words.ts.net/\\n|-- proxy http://127.0.0.1:" + args[-1], flush=True)
    time.sleep(60)
elif args[0] == "set":
    write(name=args[1].split("=")[1])
elif args == ["logout"]:
    write(backend="NeedsLogin")
'''


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the stand-in is a script with a #! line")
    box, program = tmp_path / "box.json", tmp_path / "tailscale"
    box.write_text(json.dumps({"calls": [], "backend": "NeedsLogin", "https": False, "opened": False, "name": "pc"}))
    program.write_text(textwrap.dedent(_STAND_IN).format(python=sys.executable, box=str(box)))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(Config, "TAILSCALE_PATH", str(program))
    monkeypatch.setattr(tailscale, "_POLL_SECS", 0.02)

    def change(**changes):
        data = json.loads(box.read_text())
        data.update(changes)
        (tmp_path / "test.new").write_text(json.dumps(data))
        os.replace(tmp_path / "test.new", box)

    return SimpleNamespace(change=change, calls=lambda: json.loads(box.read_text())["calls"])


def test_the_whole_setup_against_a_stand_in(stand_in, caplog) -> None:
    caplog.set_level("DEBUG")
    links = []

    async def go():
        assert tailscale.look().step == tailscale.SIGNED_OUT

        async def signed(link):
            links.append(link)
            stand_in.change(opened=True)

        state = await tailscale.sign_in(signed)
        assert state.step == tailscale.NO_HTTPS and state.account == "me@example.com"
        assert tailscale.rename(tailscale.NEUTRAL_NAME) and tailscale.look().address == "my-pc.words.ts.net"

        async def approved(link):
            links.append(link)
            stand_in.change(https=True)

        assert (await tailscale.turn_on_https(approved)).step == tailscale.READY
        proc, url = await tunnel.start_tailscale(9000, public=False)
        assert url == "https://my-pc.words.ts.net" and proc.returncode is None
        await tunnel.stop_tunnel(proc)
        assert proc.returncode is not None
        assert tailscale.sign_out() and tailscale.look().step == tailscale.SIGNED_OUT

    asyncio.run(go())
    assert links == ["https://login.tailscale.com/a/secret", "https://login.tailscale.com/f/serve?node=n1"]
    assert "secret" not in caplog.text


def test_a_page_nobody_opens_ends_the_step_and_its_program(stand_in, monkeypatch) -> None:
    monkeypatch.setattr(tailscale, "_LINK_WAIT_SECS", 0.5)

    async def ignored(link):
        pass

    assert asyncio.run(tailscale.sign_in(ignored)).step == tailscale.SIGNED_OUT
