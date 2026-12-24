"""/remote on a PC where nothing is set up yet, and what the user is told."""
import asyncio
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import remote
from pocket_desk_agent.remote import capture, health, install, tunnel, web_server, winstate
from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession

REAL_FAILURES = {
    # Lines cloudflared prints, and a word the explanation must hold.
    "ERR error=\"failed to request quick Tunnel: Post https://api.trycloudflare.com/tunnel: dial tcp: lookup api.trycloudflare.com: no such host\"": "look up",
    "ERR quick tunnel provisioning failed with status 429": "error 429",
    "ERR tls: failed to verify certificate: x509: certificate signed by unknown authority": "date and time",
    "ERR Failed to dial to edge with quic: timeout: handshake did not complete in time": "7844",
    "ERR Something new went wrong": "Something new",
}


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    install._working.clear()
    monkeypatch.setattr(Config, "REMOTE_TUNNEL", "quick")
    monkeypatch.setattr(Config, "CLOUDFLARED_PATH", "")
    yield
    ACTIVE_SESSIONS.clear()
    remote.pending_cloudflared_install.clear()


def _session() -> RemoteSession:
    return RemoteSession.create(user_id=7, chat_id=7, port=0, fps=10, quality=60, max_width=1280)


# ── The tunnel program ──────────────────────────────────────────────────
class _Proc:
    def __init__(self, lines, stays_open=True):
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        for line in lines:
            self.stdout.feed_data(line.encode() + b"\n")
        if not stays_open:
            self.returncode = 1
            self.stdout.feed_eof()

    def terminate(self):
        self.returncode = 0

    async def wait(self):
        return self.returncode


URL_LINE = "INF |  https://calm-blue-sky-test.trycloudflare.com  |"
READY_LINE = "INF Registered tunnel connection connIndex=0 protocol=quic"


def _spawner(monkeypatch, scripts):
    calls = []

    async def fake_exec(*argv, **kwargs):
        calls.append((argv, kwargs))
        return _Proc(*scripts[min(len(calls), len(scripts)) - 1])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cloudflared")
    monkeypatch.setattr(tunnel, "_READY_WAIT_SECS", 0.1)
    monkeypatch.setattr(tunnel, "_READY_WAIT_LAST_SECS", 0.1)
    monkeypatch.setattr(tunnel, "_START_RETRY_BACKOFF_SECS", 0)
    return calls


def test_quick_link_ignores_cloudflare_settings_already_on_the_pc(monkeypatch) -> None:
    monkeypatch.setenv("TUNNEL_TOKEN", "someone-elses")
    monkeypatch.setenv("TUNNEL_URL", "http://localhost:80")
    calls = _spawner(monkeypatch, [([URL_LINE, READY_LINE],)])

    async def scenario():
        proc, url = await tunnel.start_quick_tunnel(9000)
        confirmed = tunnel.connection_confirmed(proc)
        await tunnel.stop_tunnel(proc)
        return url, confirmed, tunnel.connection_confirmed(proc)

    assert _run(scenario()) == ("https://calm-blue-sky-test.trycloudflare.com", True, False)
    argv, kwargs = calls[0]
    config = argv[argv.index("--config") + 1]
    with open(config, encoding="utf-8") as handle:
        rules = [line for line in handle.read().splitlines() if not line.startswith("#")]
    assert rules == ["{}"], "the settings file must hold no rules of its own"
    assert "--protocol" not in argv
    assert not [name for name in kwargs["env"] if name.upper().startswith("TUNNEL_")]
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_second_try_uses_http2_for_networks_that_block_udp(monkeypatch) -> None:
    calls = _spawner(monkeypatch, [([URL_LINE],), ([URL_LINE, READY_LINE],)])

    async def scenario():
        proc, _ = await tunnel.start_quick_tunnel(9000)
        confirmed = tunnel.connection_confirmed(proc)
        await tunnel.stop_tunnel(proc)
        return confirmed

    assert _run(scenario()) is True
    assert "--protocol" not in calls[0][0]
    assert calls[1][0][-2:] == ("--protocol", "http2")


def test_unconfirmed_link_is_returned_marked_as_such(monkeypatch) -> None:
    _spawner(monkeypatch, [([URL_LINE],)])

    async def scenario():
        proc, url = await tunnel.start_quick_tunnel(9000)
        confirmed = tunnel.connection_confirmed(proc)
        await tunnel.stop_tunnel(proc)
        return url, confirmed

    assert _run(scenario()) == ("https://calm-blue-sky-test.trycloudflare.com", False)


@pytest.mark.parametrize("line,word", REAL_FAILURES.items())
def test_a_tunnel_that_fails_says_why_in_plain_words(monkeypatch, line, word) -> None:
    _spawner(monkeypatch, [(["INF Requesting new quick Tunnel on trycloudflare.com...", line], False)])
    with pytest.raises(RuntimeError) as info:
        _run(tunnel.start_quick_tunnel(9000))
    assert word in str(info.value)


def test_the_harmless_certificate_line_is_not_blamed() -> None:
    text = tunnel.explain_output([
        "INF Cannot determine default origin certificate path. No file cert.pem in [~/.cloudflared]",
        "ERR Cannot determine default origin certificate path.",
    ])
    assert "certificate" not in text and "date and time" not in text


# ── Finding and checking cloudflared ────────────────────────────────────
def test_finds_the_winget_package_folder_when_winget_made_no_link(monkeypatch, tmp_path) -> None:
    package = tmp_path / "Microsoft" / "WinGet" / "Packages" / "Cloudflare.cloudflared_Microsoft.Winget.Source_8wekyb3d8bbwe"
    package.mkdir(parents=True)
    exe = package / "cloudflared.exe"
    exe.write_bytes(b"x")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(install.shutil, "which", lambda name: None)
    assert str(exe) in install.find_installed_binaries()


def test_finds_a_copy_added_to_path_after_the_bot_started(monkeypatch, tmp_path) -> None:
    (tmp_path / "cloudflared.exe").write_bytes(b"x")
    monkeypatch.setattr(install.shutil, "which", lambda name: None)
    monkeypatch.setattr(install, "_registry_path_dirs", lambda: [str(tmp_path)])
    assert str(tmp_path / "cloudflared.exe") in install.find_installed_binaries()


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows registry")
def test_reads_the_current_path_from_the_registry() -> None:
    assert any("system32" in folder.lower() for folder in install._registry_path_dirs())


@pytest.mark.parametrize("winerror,word", [(225, "Windows Security"), (4551, "app control"), (193, "damaged"), (5, "denied")])
def test_a_copy_that_does_not_start_is_explained(monkeypatch, winerror, word) -> None:
    def fail(*args, **kwargs):
        error = OSError("no")
        error.winerror = winerror
        raise error

    monkeypatch.setattr(install.subprocess, "run", fail)
    assert word in install.run_problem("cloudflared.exe")


def test_a_real_program_that_is_not_cloudflared_is_refused() -> None:
    assert install.run_problem(sys.executable)


def test_a_working_copy_is_used_instead_of_a_broken_one(monkeypatch) -> None:
    monkeypatch.setattr(install, "run_problem", lambda path: "" if path == "good" else "it is broken")
    monkeypatch.setattr(install, "find_installed_binaries", lambda: ["bad", "good"])
    assert install.pick_working_binary("bad") == ("good", "")
    monkeypatch.setattr(install, "find_installed_binaries", lambda: ["bad"])
    assert install.pick_working_binary("bad") == (None, "it is broken")


def _winget(monkeypatch, results, working_after):
    """Fake winget: exit codes in order; a copy works after ``working_after`` runs."""
    calls = []

    async def run(extra):
        calls.append(extra)
        return results[len(calls) - 1]

    monkeypatch.setattr(install.platform, "system", lambda: "Windows")
    monkeypatch.setattr(install, "winget_available", lambda: True)
    monkeypatch.setattr(install, "_run_winget", run)
    monkeypatch.setattr(install, "_find_working", lambda: ("cf.exe", "") if len(calls) >= working_after else (None, ""))
    return calls


def test_install_starts_with_the_package_that_needs_no_permission(monkeypatch) -> None:
    calls = _winget(monkeypatch, [(0, "ok")], working_after=1)
    assert _run(install.winget_install_cloudflared()) == (True, "cf.exe")
    assert calls == [["--installer-type", "portable"]]
    assert Config.CLOUDFLARED_PATH == "cf.exe"


def test_install_falls_back_to_the_normal_package(monkeypatch) -> None:
    calls = _winget(monkeypatch, [(1, "unknown argument"), (0, "ok")], working_after=2)
    assert _run(install.winget_install_cloudflared())[0] is True
    assert calls[1] == []


def test_install_that_leaves_nothing_behind_says_so(monkeypatch) -> None:
    _winget(monkeypatch, [(1, "a"), (5, "no network")], working_after=9)
    ok, text = _run(install.winget_install_cloudflared())
    assert not ok and "no network" in text


def test_reinstall_forces_a_fresh_copy(monkeypatch) -> None:
    calls = _winget(monkeypatch, [(0, "ok")], working_after=1)
    monkeypatch.setattr(install, "_find_working", lambda: ("cf.exe", ""))
    assert _run(install.winget_install_cloudflared(force=True))[0] is True
    assert calls == [["--installer-type", "portable", "--force"]]


# ── Checking that the link reaches the viewer ───────────────────────────
@pytest.fixture()
def answering():
    class Handler(BaseHTTPRequestHandler):
        status, probe = 200, None

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(type(self).status)
            if type(self).probe:
                self.send_header(health.PROBE_HEADER, type(self).probe)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Handler, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize("status,probe,expected", [
    (200, "mine", health.OK),
    (200, "another-session", health.OTHER_SERVER),
    (404, None, health.OTHER_SERVER),  # rules from another Cloudflare setup: an empty page
    (530, None, health.NOT_CONNECTED),
    (502, None, health.NO_VIEWER),
    (302, None, health.SIGN_IN),
])
def test_link_check_tells_the_cases_apart(answering, status, probe, expected) -> None:
    handler, url = answering
    handler.status, handler.probe = status, probe
    assert health.check_link(url, "mine", total_secs=0, sleep=lambda s: None).status == expected


def test_link_check_keeps_looking_until_the_link_is_up(answering) -> None:
    handler, url = answering
    handler.status = 530
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            handler.status, handler.probe = 200, "mine"

    assert health.check_link(url, "mine", total_secs=30, sleep=sleep).ok
    assert len(waits) == 3


def test_unknown_name_is_a_name_problem() -> None:
    error = OSError("HTTPSConnection: Failed to resolve 'x' ([Errno 11001] getaddrinfo failed)")
    assert health._classify_error(error) == health.DNS
    assert health._classify_error(OSError("connection reset")) == health.NETWORK


def test_every_failed_check_has_words_and_the_hopeless_ones_stop() -> None:
    for mode in ("quick", "cloudflare"):
        for status in (health.NO_VIEWER, health.OTHER_SERVER, health.NOT_CONNECTED):
            assert remote._link_problem(status, mode, 8765, True)[0] is True
        for status in (health.DNS, health.NETWORK, health.SIGN_IN):
            stop, text = remote._link_problem(status, mode, 8765, True)
            assert stop is False and text
        # Never confirmed and never reached: a dead link is not handed out.
        assert remote._link_problem(health.DNS, mode, 8765, False)[0] is True
    assert "localhost:8765" in remote._link_problem(health.OTHER_SERVER, "cloudflare", 8765, True)[1]


# ── The picture ─────────────────────────────────────────────────────────
class _Shot:
    def __init__(self, color, size=(64, 48)):
        self.size = size
        self.bgra = bytes(color) * (size[0] * size[1])


def _fake_mss(color=None, error=None, name="mss"):
    class Capture:
        monitors = [{"left": 0, "top": 0, "width": 64, "height": 48}] * 2

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def grab(self, region):
            if error:
                raise error
            return _Shot(color)

    return SimpleNamespace(**{name: Capture})


@pytest.mark.parametrize("name", ["mss", "MSS"])
def test_capture_works_with_old_and_new_mss_names(monkeypatch, name) -> None:
    monkeypatch.setattr(capture, "_try_import_mss", lambda: _fake_mss((200, 10, 10, 0), name=name))
    assert capture.check_screen(_session()) == ""


def test_a_screen_that_cannot_be_seen_is_named(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "pyautogui", None)  # the fallback is missing too
    monkeypatch.setattr(capture, "_try_import_mss", lambda: _fake_mss(error=OSError("BitBlt failed")))
    assert capture.check_screen(_session()) == capture.FAILED_TEXT
    monkeypatch.setattr(winstate, "input_block", lambda: {"reason": "locked"})
    assert capture.check_screen(_session()) == capture.LOCKED_TEXT


def test_a_missing_part_is_named(monkeypatch) -> None:
    monkeypatch.setattr(winstate, "input_block", lambda: None)
    assert "pillow" in capture.problem_from_error(ImportError("No module named 'PIL'", name="PIL"))
    assert "pillow" in capture.problem_from_error(ImportError("DLL load failed while importing _imaging"))
    assert "mss" in capture.problem_from_error(ImportError("No module named 'pyautogui'", name="pyautogui"))


def test_a_black_picture_is_noticed_and_the_note_goes_away(monkeypatch) -> None:
    monkeypatch.setattr(winstate, "input_block", lambda: None)
    session = _session()
    stream = capture.FrameStream(session)
    hasher = capture._load_hasher()
    stream.next_frame(_fake_mss((0, 0, 0, 0)), hasher, True)
    assert session.picture_problem == capture.BLACK_TEXT
    stream.next_frame(_fake_mss((90, 90, 90, 0)), hasher, True)
    assert session.picture_problem == ""


def test_the_picture_works_without_xxhash(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "xxhash", None)
    hasher = capture._load_hasher()
    assert hasher.xxh64_intdigest(b"a") == hasher.xxh64_intdigest(b"a") != hasher.xxh64_intdigest(b"b")


def _viewer(test):
    async def scenario():
        session = _session()
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            try:
                await test(client, session)
            finally:
                session.torn_down = True

    _run(scenario())


def test_the_viewer_is_told_why_there_is_no_picture_and_when_it_is_back(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "pyautogui", None)
    monkeypatch.setattr(winstate, "input_block", lambda: None)
    screens = [_fake_mss(error=OSError("BitBlt failed")), _fake_mss((90, 90, 90, 0))]
    monkeypatch.setattr(capture, "_try_import_mss", lambda: SimpleNamespace(mss=lambda: screens[0].mss()))

    async def test(client, session):
        client.session.cookie_jar.update_cookies({"pdremote": session.token})
        async with client.ws_connect("/ws/video") as ws:
            told = await ws.receive_json(timeout=5)
            assert told == {"type": "problem", "message": capture.FAILED_TEXT}
            state = await (await client.get("/state")).json()
            assert state == {"ok": True, "problem": capture.FAILED_TEXT}
            screens.pop(0)
            assert await ws.receive_json(timeout=5) == {"type": "problem", "message": ""}
            frame = await ws.receive(timeout=5)
            assert frame.type == WSMsgType.BINARY and frame.data.startswith(b"\xff\xd8")

    _viewer(test)


def test_state_needs_the_cookie_and_healthz_names_the_session() -> None:
    async def test(client, session):
        assert (await client.get("/state")).status == 401
        response = await client.get("/healthz")
        assert response.headers[health.PROBE_HEADER] == session.probe_id
        assert session.token not in response.headers[health.PROBE_HEADER]

    _viewer(test)


def test_inside_telegram_web_the_cookie_is_one_the_browser_keeps() -> None:
    async def test(client, session):
        framed = await client.get(f"/?t={session.link_token}", headers={"Sec-Fetch-Dest": "iframe"})
        cookie = framed.headers["Set-Cookie"]
        assert "SameSite=None" in cookie and "Partitioned" in cookie and "HttpOnly" in cookie and "Secure" in cookie
        session.new_link_token()
        normal = await client.get(f"/?t={session.link_token}", headers={"Sec-Fetch-Dest": "document"})
        assert "SameSite=Lax" in normal.headers["Set-Cookie"]
        assert normal.headers["Cache-Control"] == "no-store"

    _viewer(test)


@pytest.mark.skipif(
    sys.platform != "win32" and not os.environ.get("DISPLAY"), reason="needs a screen"
)
def test_a_real_screen_reaches_a_real_viewer_connection() -> None:
    """The whole PC side with the packages a new install gets: capture, JPEG, server, WebSocket."""
    pytest.importorskip("mss")

    async def test(client, session):
        client.session.cookie_jar.update_cookies({"pdremote": session.token})
        problem = await asyncio.to_thread(capture.check_screen, session)
        async with client.ws_connect("/ws/video") as ws:
            message = await ws.receive(timeout=20)
            if message.type == WSMsgType.TEXT:
                # A test PC may have a black or locked screen; then the viewer
                # must be told exactly that.
                assert message.json()["message"] == problem != ""
                return
            assert message.data.startswith(b"\xff\xd8") and len(message.data) > 500

    _viewer(test)


# ── The whole start, as Telegram sees it ────────────────────────────────
class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self.sent.append((text, reply_markup))

    async def send_photo(self, **kwargs):
        pass

    async def set_chat_menu_button(self, **kwargs):
        pass


def _start(monkeypatch, *, check=health.LinkCheck(health.OK), screen="", confirmed=True, tunnel_error=None):
    procs = []

    async def start_tunnel(port):
        if tunnel_error:
            raise RuntimeError(tunnel_error)
        procs.append(_Proc([]))
        return procs[-1], "https://calm-blue-sky-test.trycloudflare.com"

    monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cf")
    monkeypatch.setattr(install, "pick_working_binary", lambda path: (path, ""))
    monkeypatch.setattr(tunnel, "start_tunnel", start_tunnel)
    monkeypatch.setattr(tunnel, "connection_confirmed", lambda proc: confirmed)
    monkeypatch.setattr(health, "check_link", lambda url, probe_id: check)
    monkeypatch.setattr(capture, "check_screen", lambda session: screen)

    async def scenario():
        ok, text = await remote.start_remote_session(7, 7, _Bot())
        running = remote.get_for_user(7) is not None
        await remote.teardown_all_sessions()
        return ok, text, running

    result = _run(scenario())
    return (*result, procs)


def test_a_good_start_gives_the_link_without_warnings(monkeypatch) -> None:
    ok, text, running, _ = _start(monkeypatch)
    assert ok and running and "https://calm-blue-sky-test.trycloudflare.com" in text and "⚠️" not in text


def test_a_link_that_cannot_work_is_not_sent_and_leaves_nothing_running(monkeypatch) -> None:
    ok, text, running, procs = _start(monkeypatch, check=health.LinkCheck(health.OTHER_SERVER))
    assert not ok and not running and procs[0].returncode is not None
    assert "Step that failed: checking the link" in text and "trycloudflare.com" not in text


def test_a_blocked_connection_names_the_step_and_a_fix(monkeypatch) -> None:
    ok, text, _, _ = _start(monkeypatch, tunnel_error=tunnel.explain_output(["ERR failed to dial to edge with quic"]))
    assert not ok and "Step that failed: opening the link" in text and "/remote setup" in text


def test_a_screen_problem_comes_with_the_link(monkeypatch) -> None:
    ok, text, _, _ = _start(monkeypatch, screen=capture.BLACK_TEXT)
    assert ok and capture.BLACK_TEXT in text


def test_the_menu_button_offers_the_install_too(monkeypatch) -> None:
    def missing():
        raise tunnel.CloudflaredMissingError("cloudflared binary not found")

    monkeypatch.setattr(tunnel, "resolve_binary", missing)
    bot = _Bot()
    query = SimpleNamespace(data="rmt:start", message=SimpleNamespace(chat=SimpleNamespace(id=7, type="private")))
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7))
    _run(remote.handle_remote_callback(update, SimpleNamespace(bot=bot)))
    buttons = [b.callback_data for row in bot.sent[-1][1].inline_keyboard for b in row]
    assert buttons == ["install_cf_yes", "install_cf_no"]
    assert remote.pending_cloudflared_install[7]["force"] is False


def test_a_cloudflared_that_does_not_start_offers_a_fresh_copy(monkeypatch) -> None:
    monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cf")
    monkeypatch.setattr(install, "pick_working_binary", lambda path: (None, "Windows Security blocked it"))
    bot = _Bot()

    async def scenario():
        ok, text = await remote.start_remote_session(7, 7, bot)
        assert not ok
        assert await remote._offer_install_if_needed(bot, 7, 7, text)

    _run(scenario())
    assert "Windows Security blocked it" in bot.sent[-1][0]
    assert remote.pending_cloudflared_install[7]["force"] is True


def test_the_user_hears_when_the_link_program_dies(monkeypatch) -> None:
    monkeypatch.setattr(remote, "_WATCHDOG_INTERVAL_SECS", 0.01)
    bot = _Bot()

    async def scenario():
        session = _session()
        session.tunnel_proc = SimpleNamespace(returncode=1)
        await asyncio.wait_for(remote._idle_watchdog(session, bot), timeout=5)
        return session.torn_down

    assert _run(scenario()) is True
    assert "send /remote for a new link" in bot.sent[-1][0]
