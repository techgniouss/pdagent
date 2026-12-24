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
@pytest.mark.parametrize("answer", [
    "error: listener already exists for port 443", "error: foreground already exists under this port",
    "background configuration already exists, use `tailscale serve --https=443 off` to remove it",
])
def test_an_address_in_use_moves_the_viewer_next_to_it(monkeypatch, answer) -> None:
    calls = []

    async def spawn(*argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return _Proc([answer], stays_open=False)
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

    def look(start=True):
        late.started_app = late.started_app or start
        return late.state

    late.started_app = False
    monkeypatch.setattr(tailscale, "look", look)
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


def test_cloudflares_link_keeps_its_address_when_tailscale_is_quicker(both, monkeypatch) -> None:
    """The Tailscale link can be out before the wait for Cloudflare's gets its first turn."""
    usual = asyncio.to_thread

    async def at_once(work, *args, **kwargs):
        return work(*args, **kwargs)

    async def scenario(world):
        monkeypatch.setattr(asyncio, "to_thread", at_once)
        await remote.start_remote_session(7, 7, world.bot)
        monkeypatch.setattr(asyncio, "to_thread", usual)
        world.look = OPEN
        await _until(lambda: world.bot.sent)
        assert f"Open: {LINK}?t=" in world.bot.sent[0][0] and remote.get_for_user(7).base_url == LINK

    both.run(scenario)


def test_a_link_that_never_comes_leaves_the_tailscale_one_alone(both, monkeypatch) -> None:
    monkeypatch.setattr(remote, "_LINK_WAIT_SECS", 0.05)

    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        await _until(lambda: world.bot.sent)
        assert "Your Tailscale link still works" in world.bot.sent[0][0] and world.procs[0].returncode is not None
        assert not session.torn_down and session.base_url == TS
        assert not world.started_app  # nothing on the PC is started without a tap

    both.run(scenario)


def test_no_time_limit_ends_the_wait_for_cloudflare(both, monkeypatch) -> None:
    """The Tailscale link is out, but the phone may not have Tailscale on: Cloudflare's link must still come."""
    monkeypatch.setattr(Config, "REMOTE_IDLE_TIMEOUT_SECS", 0.1)
    monkeypatch.setattr(Config, "REMOTE_MAX_SESSION_SECS", 0.1)

    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        await asyncio.sleep(0.3)
        assert not session.torn_down
        world.look = OPEN
        await _until(lambda: world.bot.sent)
        assert "Cloudflare's link is online too" in world.bot.sent[0][0] and session.idle_seconds() < 0.1
        await _until(lambda: session.torn_down)  # now somebody can open it, so the limits run

    both.run(scenario)


def test_the_limits_start_when_the_wait_for_cloudflare_ends(both, monkeypatch) -> None:
    monkeypatch.setattr(remote, "_LINK_WAIT_SECS", 0.1)
    monkeypatch.setattr(Config, "REMOTE_IDLE_TIMEOUT_SECS", 0.1)

    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        await _until(lambda: world.procs[0].returncode is not None)
        assert not session.torn_down and session.idle_seconds() < 0.1

    both.run(scenario)


def test_the_other_link_goes_on_when_one_stops(both) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        session = remote.get_for_user(7)
        assert remote.sanitized_status(7)["url"] == TS
        world.ts[0].returncode = 1
        await _until(lambda: world.bot.sent)
        assert remote.sanitized_status(7)["url"] == "" and not remote.sanitized_status(7)["link_online"]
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
        assert ok and "another quick link right now" in text and "tap Stop and send /remote" in text
        assert "goes through Tailscale" in text and "looks off on your phone" in text and "ends tomorrow" in text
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
        # Why, without the advice that fits only when there is no link.
        assert text.split("What went wrong: ")[1].split("\n")[0].endswith("so the phone would show an empty page.")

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
            # Where Tailscale is set up, "set it up" would be the wrong advice.
            assert ("Restart Tailscale" if why == "serve fails" else "tap Set up Tailscale") in text
            assert ("tap Set up Tailscale" if why == "serve fails" else "Restart Tailscale") not in text

    both.run(scenario)


def test_a_failed_start_says_that_tailscale_failed_too(both, monkeypatch) -> None:
    async def broken(port, public=False):
        raise RuntimeError("no")

    monkeypatch.setattr(tunnel, "start_tunnel", broken)
    monkeypatch.setattr(tunnel, "start_tailscale", broken)
    ok, text = both.run(lambda world: remote.start_remote_session(7, 7, world.bot))
    assert not ok and "Step that failed: opening the link" in text and "Restart Tailscale" in text


def _without_cloudflared(monkeypatch, how) -> None:
    def missing():
        raise tunnel.CloudflaredMissingError("cloudflared not found")

    if how == "missing":
        monkeypatch.setattr(tunnel, "resolve_binary", missing)
        monkeypatch.setattr(remote, "_hydrate_cloudflared_path_from_installs", lambda: False)
    else:
        monkeypatch.setattr("pocket_desk_agent.remote.install.pick_working_binary", lambda path: (None, "it was blocked"))


class _Progress:
    def __init__(self, bot):
        self.bot = bot

    async def reply_text(self, text, reply_markup=None, **kwargs):
        self.bot.sent.append((text, reply_markup))
        return self

    async def edit_text(self, text, reply_markup=None, **kwargs):
        self.bot.sent.append((text, reply_markup))

    async def delete(self):
        pass


def _send_remote(bot):
    update = SimpleNamespace(
        message=_Progress(bot), effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(id=7, type="private"))
    return remote.remote_command(update, SimpleNamespace(args=[], bot=bot))


@pytest.mark.parametrize("how, says", [("missing", "isn't on this PC"), ("broken", "doesn't start on this PC")])
def test_without_cloudflared_tailscale_is_used_and_the_install_still_offered(both, monkeypatch, how, says) -> None:
    _without_cloudflared(monkeypatch, how)

    async def scenario(world):
        await _send_remote(world.bot)
        text, markup = world.bot.sent[-1]
        assert says in text and f"Open: {TS}?t=" in text and "rmt:stop" in _callbacks(markup)
        assert any("install_cf_yes" in _callbacks(m) for _, m in world.bot.sent if m) and world.procs == []
        assert not world.started_app
        await remote.stop_remote_session(7)
        # Without Tailscale it's the install alone, as always.
        world.bot.sent.clear()
        world.state = tailscale.State(tailscale.SIGNED_OUT)
        await _send_remote(world.bot)
        assert "install_cf_yes" in _callbacks(world.bot.sent[-1][1]) and len(world.ts) == 1
        assert remote.get_for_user(7) is None

    both.run(scenario)


def _install_tap(bot, answer):
    async def edit(text, **kwargs):
        bot.sent.append((text, None))

    query = SimpleNamespace(data=answer, edit_message_text=edit, message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    return remote.handle_install_cloudflared_callback(
        SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7)), SimpleNamespace(bot=bot))


@pytest.mark.parametrize("then", ["cancel", "install, link not opened", "install, link in use"])
def test_the_install_offer_beside_a_running_session(both, monkeypatch, then) -> None:
    from pocket_desk_agent.remote import install

    _without_cloudflared(monkeypatch, "missing")

    async def installed(force=False):
        monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cf")
        return True, ""

    monkeypatch.setattr(install, "winget_install_cloudflared", installed)

    async def scenario(world):
        await _send_remote(world.bot)
        first = remote.get_for_user(7)
        if then == "cancel":
            await _install_tap(world.bot, "install_cf_no")
            assert "Tailscale link stays" in world.bot.sent[-1][0] and not first.torn_down
            return
        if then.endswith("in use"):
            first.bound_fingerprint = ("a", "b")
        await _install_tap(world.bot, "install_cf_yes")
        text = world.bot.sent[-1][0]
        if then.endswith("in use"):
            assert "goes on over Tailscale" in text and not first.torn_down and world.procs == []
        else:
            # It may not open on that phone, so Cloudflare's link is on its way now as well.
            assert first.torn_down and "Cloudflare's link isn't online yet" in text and len(world.procs) == 1

    both.run(scenario)


def test_a_group_never_sees_the_account(both) -> None:
    async def scenario(world):
        _ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert "me@example.com" in text
        await remote.stop_remote_session(7)
        _ok, text = await remote.start_remote_session(7, -100, world.bot)
        assert f"Open: {TS}?t=" in text and "me@example.com" not in text

    both.run(scenario)


def test_a_stop_while_the_link_is_sent_sends_no_dead_link(both, monkeypatch) -> None:
    async def scenario(world):
        world.state = tailscale.State(tailscale.NO_DEVICE)
        await remote.start_remote_session(7, 7, world.bot)
        world.state = READY

        async def stop_meanwhile(**kwargs):
            await remote.stop_remote_session(7)

        world.bot.send_photo = stop_meanwhile
        await remote.use_backup_now(7, world.bot)
        assert not any(TS in text for text, _ in world.bot.sent) and world.ts[0].returncode is not None

    both.run(scenario)


def test_a_stop_of_the_bot_ends_a_link_that_is_being_opened(both, monkeypatch) -> None:
    ended = []

    async def slow(port, public):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            ended.append(port)
            raise

    async def scenario(world):
        world.state = tailscale.State(tailscale.NO_DEVICE)
        await remote.start_remote_session(7, 7, world.bot)
        world.state = READY
        monkeypatch.setattr(tunnel, "start_tailscale", slow)
        await _tap(world.bot, "show")
        await _until(lambda: any("is ready" in text for text, _ in world.bot.sent))
        await asyncio.sleep(0.02)
        await remote.teardown_all_sessions()
        assert ended and not tailscale_setup._looks

    both.run(scenario)


def test_the_answer_to_an_ai_request_goes_out_with_buttons(monkeypatch) -> None:
    import time

    from pocket_desk_agent import gemini_actions

    bot, wanted = _Bot(), []

    async def execute(pending, bot):
        return gemini_actions.GeminiToolResult(False, remote._failed("opening the link", "no"))

    async def edit(text, **kwargs):
        wanted.append(text)

    monkeypatch.setattr(gemini_actions, "_execute_confirmed_action", execute)
    monkeypatch.setattr(remote, "_tunnel_mode", lambda: "quick")
    monkeypatch.setitem(gemini_actions.pending_gemini_actions, "x", gemini_actions.PendingGeminiAction(
        "x", 7, "start_remote_session_ai", {}, "remote", time.time(), 7))
    query = SimpleNamespace(data=gemini_actions._CONFIRM_PREFIX + "x", edit_message_text=edit)
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7))
    assert asyncio.run(gemini_actions.handle_gemini_confirmation_callback(update, SimpleNamespace(bot=bot)))
    assert _callbacks(bot.sent[-1][1]) == ["rmt:ts"]


def test_a_cloudflared_found_on_the_disk_needs_no_install(monkeypatch) -> None:
    found = []

    def resolve():
        if not found:
            raise tunnel.CloudflaredMissingError("cloudflared not found")
        return found[0]

    monkeypatch.setattr(Config, "REMOTE_TUNNEL", "quick")
    monkeypatch.setattr(tunnel, "resolve_binary", resolve)
    monkeypatch.setattr(remote, "_hydrate_cloudflared_path_from_installs", lambda: found.append("cf") or True)
    assert not remote._needs_cloudflared_install()
    found.clear()
    monkeypatch.setattr(remote, "_hydrate_cloudflared_path_from_installs", lambda: True)  # found, and gone again
    assert remote._needs_cloudflared_install()


def test_an_ai_that_starts_remote_sends_the_buttons_too(both, monkeypatch) -> None:
    async def scenario(world):
        await remote.send_start_result(world.bot, 7, 7, *await remote.start_remote_session(7, 7, world.bot))
        assert "rmt:stop" in _callbacks(world.bot.sent[-1][1])
        await remote.stop_remote_session(7)
        await remote.send_start_result(world.bot, 7, 7, False, remote._failed("opening the link", "no"))
        assert _callbacks(world.bot.sent[-1][1]) == ["rmt:ts"]
        await remote.send_start_result(world.bot, 7, 7, False, remote._CLOUDFLARED_INSTALL_HINT)
        assert "install_cf_yes" in _callbacks(world.bot.sent[-1][1])

    both.run(scenario)


@pytest.mark.parametrize("ended", ["while looking", "while starting"])
def test_a_session_stopped_meanwhile_gets_no_link(both, monkeypatch, ended) -> None:
    async def slow(port, public):
        await remote.stop_remote_session(7)
        both.ts.append(_Proc([]))
        return both.ts[-1], TS

    async def scenario(world):
        if ended == "while starting":
            monkeypatch.setattr(tunnel, "start_tailscale", slow)
        else:
            def look(start=True):
                asyncio.run_coroutine_threadsafe(remote.stop_remote_session(7), loop).result(5)
                return READY

            loop = asyncio.get_running_loop()
            monkeypatch.setattr(tailscale, "look", look)
        _ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert "ended meanwhile" in text and all(proc.returncode is not None for proc in world.ts + world.procs)
        assert len(world.ts) == (1 if ended == "while starting" else 0) and remote.get_for_user(7) is None

    both.run(scenario)


def test_a_session_that_waits_gets_its_link_when_setup_ends(both) -> None:
    async def scenario(world):
        world.state = tailscale.State(tailscale.NO_DEVICE)
        await remote.start_remote_session(7, 7, world.bot)
        assert remote.get_for_user(7).waiting and world.ts == []
        world.state = READY
        await tailscale_setup.handle("show", user_id=7, chat_id=7, private=True, bot=world.bot)
        await _until(lambda: any(f"Open: {TS}?t=" in text for text, _ in world.bot.sent))
        assert len(world.ts) == 1
        # Asked again, nothing more is opened.
        sent = len(world.bot.sent)
        await tailscale_setup.handle("show", user_id=7, chat_id=7, private=True, bot=world.bot)
        await _until(lambda: len(world.bot.sent) > sent)
        await asyncio.sleep(0.05)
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


def test_opening_the_viewer_reports_the_address_it_was_opened_at(monkeypatch) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from pocket_desk_agent.remote import web_server
    from pocket_desk_agent.remote.session import RemoteSession, get_for_user

    async def go():
        session, opened = RemoteSession.create(70, 70, 1, 10, 60, 1280), []
        session.on_entry = opened.append
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            await client.get("/", headers={"Host": "pc.words.ts.net"})  # no link code
            await client.get("/healthz", headers={"Host": "pc.words.ts.net"})
            assert opened == []
            await client.get(f"/?t={session.link_token}", headers={"Host": "PC.words.ts.net:8443"})
            # Tailscale and Cloudflare name the address the phone used in a header of their own.
            await client.get(f"/?t={session.new_link_token()}", headers={
                "Host": "127.0.0.1:9000", "X-Forwarded-Host": "pc.words.ts.net"})
            monkeypatch.setattr(web_server, "check_telegram_init_data", lambda *args, **kwargs: True)
            answer = await client.post("/tgauth", data="x", headers={"Host": "pc.words.ts.net"})
            assert answer.status < 400
        session.torn_down = True
        get_for_user(70)
        return opened

    assert asyncio.run(go()) == ["pc.words.ts.net:8443", "pc.words.ts.net", "pc.words.ts.net"]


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
        await tailscale_setup.shutdown()

    asyncio.run(go())
    assert tailscale_setup._running is None and tailscale_setup._late_watch is None
    return bot.sent


async def _tap(bot, action, private=True, user=7):
    await tailscale_setup.handle(action, user_id=user, chat_id=user, private=private, bot=bot)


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


@pytest.mark.parametrize("action", ["show", "signin", "signout", "backup:off"])
def test_the_pages_stay_out_of_groups(monkeypatch, action) -> None:
    def never(*args, **kwargs):
        raise AssertionError

    for name in ("look", "sign_in", "sign_out"):
        monkeypatch.setattr(tailscale, name, never)
    sent = _setup(monkeypatch, lambda bot: _tap(bot, action, private=False))
    assert len(sent) == 1 and "private chat" in sent[0][0]


def test_a_late_sign_in_is_told_and_can_be_undone(monkeypatch) -> None:
    """Tailscale's page outlives the step, so whoever has it can still take the PC into their account."""
    state = tailscale.State(tailscale.SIGNED_OUT)

    async def sign_in(on_link):
        await on_link("https://login.tailscale.com/a/secret")
        return state

    looked = []

    def look(start=True):
        looked.append(start)
        return state if len(looked) < 3 else tailscale.State(tailscale.NO_HTTPS, address="pc.w.ts.net", account="who@example.com")

    monkeypatch.setattr(tailscale, "sign_in", sign_in)
    monkeypatch.setattr(tailscale, "look", look)
    monkeypatch.setattr(tailscale_setup, "_LATE_LOOK_SECS", 0.01)

    async def scenario(bot):
        await _tap(bot, "signin")
        await _until(lambda: any("who@example.com" in text for text, _ in bot.sent))
        await asyncio.sleep(0.05)

    sent = _setup(monkeypatch, scenario)
    told = [markup for text, markup in sent if "is now in the Tailscale account who@example.com" in text]
    assert len(told) == 1 and "rmt:ts:signout" in _callbacks(told[0]) and not any(looked)


@pytest.mark.parametrize("step", [tailscale.NO_HTTPS, tailscale.NO_DEVICE, tailscale.READY])
def test_a_signed_in_pc_shows_its_account_and_the_way_out(monkeypatch, step) -> None:
    text, markup = tailscale_setup.page(tailscale.State(step, address="pc.w.ts.net", account="me@example.com"))
    assert "me@example.com" in text and "rmt:ts:askout" in _callbacks(markup)
    monkeypatch.setattr(tailscale, "sign_out", lambda: pytest.fail("not without a second tap"))

    async def ask(bot):
        await _tap(bot, "askout")
        await _until(lambda: bot.sent)

    assert "rmt:ts:signout" in _callbacks(_setup(monkeypatch, ask)[0][1])


@pytest.mark.parametrize("trouble", ["the page's answer got lost", "the news didn't go out at first"])
def test_a_sign_in_is_told_through_network_trouble(monkeypatch, trouble) -> None:
    state = tailscale.State(tailscale.NO_HTTPS, address="pc.w.ts.net", account="who@example.com")

    async def sign_in(on_link):
        await on_link("https://login.tailscale.com/a/secret")
        return state

    monkeypatch.setattr(tailscale, "sign_in", sign_in)
    monkeypatch.setattr(tailscale, "look", lambda start=True: state)
    monkeypatch.setattr(tailscale_setup, "_LATE_LOOK_SECS", 0.01)
    monkeypatch.setattr(tailscale_setup, "_SEND_AGAIN_SECS", 0.01)
    failed = []

    async def scenario(bot):
        usual = bot.send_message

        async def send_message(**kwargs):
            hit = "Open this page" if trouble.startswith("the page") else "is now in"
            if hit in kwargs["text"] and len(failed) < (1 if trouble.startswith("the page") else 3):
                failed.append(1)
                raise TimeoutError
            await usual(**kwargs)

        bot.send_message = send_message
        await _tap(bot, "signin")
        await _until(lambda: any("who@example.com" in text for text, _ in bot.sent))

    told = [text for text, _ in _setup(monkeypatch, scenario) if "is now in the Tailscale account" in text]
    assert len(told) == 1 and failed


def test_a_wrong_account_can_be_signed_out_while_someone_else_is_busy(monkeypatch) -> None:
    out = []

    async def sign_in(on_link):
        await asyncio.sleep(5)

    monkeypatch.setattr(tailscale, "sign_in", sign_in)
    monkeypatch.setattr(tailscale, "sign_out", lambda: out.append(1) or True)
    monkeypatch.setattr(tailscale, "look", lambda start=True: tailscale.State(tailscale.SIGNED_OUT))

    async def two(bot):
        await _tap(bot, "signin")
        await _tap(bot, "signout", user=8)

    assert "Signed out" in _setup(monkeypatch, two)[-1][0] and out


def test_no_tick_where_tailscale_is_not_on(monkeypatch) -> None:
    for step in (tailscale.OTHER_USER, tailscale.MISSING, tailscale.CONNECTING):
        async def sign_in(on_link, step=step):
            return tailscale.State(step)

        monkeypatch.setattr(tailscale, "sign_in", sign_in)
        monkeypatch.setattr(tailscale, "turn_on_https", sign_in)
        for action in ("signin", "https"):
            assert "✅" not in str([text for text, _ in _setup(monkeypatch, lambda bot: _tap(bot, action))])


def test_nobody_else_can_cut_a_step_short(monkeypatch) -> None:
    async def sign_in(on_link):
        await asyncio.sleep(0.05)
        return tailscale.State(tailscale.NO_HTTPS, address="pc.w.ts.net")

    monkeypatch.setattr(tailscale, "sign_in", sign_in)

    async def two(bot):
        await _tap(bot, "signin")
        await _tap(bot, "signin", user=8)
        assert "Someone else" in bot.sent[-1][0]

    assert "rmt:ts:https" in _callbacks(_setup(monkeypatch, two)[-1][1])


def test_looking_does_not_hold_up_the_bot(monkeypatch) -> None:
    import threading

    gate = threading.Event()

    def look(start=True):
        gate.wait(5)
        return READY

    monkeypatch.setattr(tailscale, "look", look)

    async def scenario(bot):
        await _tap(bot, "show")
        assert bot.sent == []
        gate.set()
        await _until(lambda: bot.sent)

    assert "is ready" in _setup(monkeypatch, scenario)[0][0]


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
    monkeypatch.setattr(tailscale, "look", lambda start=True: READY)

    async def scenario(bot):
        await _tap(bot, "backup:off")
        await _until(lambda: bot.sent)

    _setup(monkeypatch, scenario)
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
if args == ["up"]:
    write(pid=os.getpid())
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

    def running() -> bool:
        pid = json.loads(box.read_text()).get("pid")
        assert pid, "it never started"
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    return SimpleNamespace(change=change, running=running, calls=lambda: json.loads(box.read_text())["calls"])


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
    assert not stand_in.running()


def test_a_restart_ends_the_step_and_its_program(stand_in) -> None:
    bot = _Bot()

    async def go():
        await _tap(bot, "signin")
        await _until(lambda: any(markup and _urls(markup) for _, markup in bot.sent))
        assert stand_in.running()
        await remote.teardown_all_sessions(bot)
        assert not stand_in.running() and tailscale_setup._running is None and tailscale_setup._late_watch is None

    asyncio.run(go())
