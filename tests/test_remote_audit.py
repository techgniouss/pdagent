"""Remote desktop: ending sessions, held buttons, the screen corner and the file list."""
import asyncio
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from pocket_desk_agent import process_utils  # noqa: E402
from pocket_desk_agent.config import Config  # noqa: E402
from pocket_desk_agent.handlers import remote  # noqa: E402
from pocket_desk_agent.log_redaction import redact_secrets  # noqa: E402
from pocket_desk_agent.remote import capture, files, input_bridge, session as session_mod, web_server  # noqa: E402


def _session(user_id=501):
    return session_mod.RemoteSession.create(user_id=user_id, chat_id=1, port=0, fps=5, quality=60, max_width=1280)


class _Corner(Exception):
    pass


class _Gui:
    """pyautogui's check: with the pointer at (0, 0) every call is refused."""

    FailSafeException = _Corner

    def __init__(self):
        self.FAILSAFE = True
        self.pos = (50, 50)
        self.calls = []

    def _check(self):
        if self.FAILSAFE and self.pos == (0, 0):
            raise _Corner("corner")

    def size(self):
        return (1000, 1000)

    def position(self):
        return self.pos

    def moveTo(self, x, y, _pause=True):
        self._check()
        self.pos = (x, y)

    def moveRel(self, dx, dy, _pause=True):
        self._check()
        self.pos = (self.pos[0] + dx, self.pos[1] + dy)

    def mouseDown(self, *_a, button="left", _pause=True):
        self._check()
        self.calls.append(("down", button))

    def mouseUp(self, *_a, button="left", _pause=True):
        self._check()
        self.calls.append(("up", button))

    def click(self, *_a, button="left", _pause=True):
        self._check()
        self.calls.append(("click", button))


@pytest.fixture()
def gui(monkeypatch):
    fake = _Gui()
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    return fake


@pytest.fixture(autouse=True)
def _no_sessions():
    yield
    session_mod.ACTIVE_SESSIONS.clear()


def test_an_idle_session_is_ended_completely(monkeypatch) -> None:
    """Ending from the watchdog used to cancel the watchdog, and with it the rest of the clean-up."""
    monkeypatch.setattr(remote, "_WATCHDOG_INTERVAL_SECS", 0.01)
    stopped, sent = [], []

    async def stop_tunnel(proc):
        await asyncio.sleep(0.01)
        stopped.append(proc)

    monkeypatch.setattr("pocket_desk_agent.remote.tunnel.stop_tunnel", stop_tunnel)

    async def send_message(**kwargs):
        sent.append(kwargs["text"])

    async def scenario():
        session = _session()
        session.server_runner, session.server_site = await web_server.start(session, "127.0.0.1")
        session.tunnel_proc = SimpleNamespace(returncode=None)
        session.last_input_at -= 10**6
        ended = []
        session.on_teardown.append(lambda: ended.append(True))
        session.watchdog_task = asyncio.create_task(remote._idle_watchdog(session, SimpleNamespace(send_message=send_message)))
        await asyncio.wait_for(session.watchdog_task, timeout=5)
        return ended

    assert asyncio.run(scenario()) == [True]
    assert len(stopped) == 1 and sent and session_mod.ACTIVE_SESSIONS == {}


def test_the_public_link_stops_even_when_phones_do_not_answer(monkeypatch) -> None:
    order = []

    async def stop_tunnel(_proc):
        order.append("tunnel")

    monkeypatch.setattr("pocket_desk_agent.remote.tunnel.stop_tunnel", stop_tunnel)
    monkeypatch.setattr(session_mod, "_WS_CLOSE_SECS", 0.05)

    async def never():
        await asyncio.sleep(60)

    async def scenario():
        session = _session()
        session.tunnel_proc = object()
        session.active_ws = [SimpleNamespace(close=never), SimpleNamespace(close=never)]
        await asyncio.wait_for(session_mod.teardown(session), timeout=3)

    asyncio.run(scenario())
    assert order == ["tunnel"]


def test_a_session_started_while_the_old_one_ends_is_kept() -> None:
    async def scenario():
        old = _session()
        new = _session()
        await session_mod.teardown(old)
        return new

    assert session_mod.ACTIVE_SESSIONS == {501: asyncio.run(scenario())}


def test_the_screen_corner_does_not_lock_the_phone_out(gui) -> None:
    dispatcher = input_bridge.InputDispatcher(_session())
    gui.pos = (0, 0)
    assert dispatcher.apply({"type": "relmove", "dx": 30, "dy": 40}) is None
    assert gui.pos == (30, 40) and gui.FAILSAFE is True


def test_releases_and_clicks_are_never_dropped_for_speed(gui) -> None:
    dispatcher = input_bridge.InputDispatcher(_session())
    dispatcher.apply({"type": "down"})
    for _ in range(400):
        dispatcher.apply({"type": "relmove", "dx": 1, "dy": 0})
    dispatcher.apply({"type": "up"})
    dispatcher.apply({"type": "pointer_click"})
    assert gui.calls == [("down", "left"), ("up", "left"), ("click", "left")]


def test_slow_touchpad_moves_add_up(gui) -> None:
    dispatcher = input_bridge.InputDispatcher(_session())
    for _ in range(100):
        dispatcher.apply({"type": "relmove", "dx": 0.5, "dy": 0})
    assert gui.pos[0] == 100


def test_a_button_is_let_go_when_the_phone_disconnects(gui) -> None:
    async def scenario():
        session = _session()
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            await client.get(f"/?t={session.link_token}")
            headers = {"Cookie": f"{web_server.COOKIE_NAME}={session.token}"}
            ws = await client.ws_connect("/ws/input", headers=headers)
            await ws.send_json({"type": "down", "x": 0.5, "y": 0.5})
            await ws.close()
            for _ in range(50):
                if ("up", "left") in gui.calls:
                    break
                await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert gui.calls == [("down", "left"), ("up", "left")]


def test_a_slow_link_lowers_the_picture_quality(monkeypatch) -> None:
    session = _session()

    async def frames(_session, stream=None):
        for _ in range(3):
            yield b"\xff\xd8x"

    async def slow_send(self, _data, *a, **k):
        await asyncio.sleep(0.05)

    async def scenario():
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            headers = {"Cookie": f"{web_server.COOKIE_NAME}={session.token}"}
            ws = await client.ws_connect("/ws/video", headers=headers)
            await ws.receive(timeout=3)

    monkeypatch.setattr(capture, "frame_iter", frames)
    monkeypatch.setattr(web_server, "_SLOW_SEND_SECS", 0.01)
    session.fps = 1000
    from aiohttp import web

    monkeypatch.setattr(web.WebSocketResponse, "send_bytes", slow_send)
    asyncio.run(scenario())
    assert session.quality < session.target_quality


def test_the_sign_in_lasts_as_long_as_the_session_can() -> None:
    async def scenario():
        session = _session()
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            head = await client.head(f"/?t={session.link_token}")
            page = await client.get(f"/?t={session.link_token}")
            return head.status, page.status, page.headers["Set-Cookie"]

    head, page, cookie = asyncio.run(scenario())
    assert head == 405 and page == 200  # looking at the link doesn't use it up
    assert f"Max-Age={Config.REMOTE_MAX_SESSION_SECS}" in cookie


def test_end_works_without_the_control_connection() -> None:
    async def scenario():
        session = _session()
        async with TestClient(TestServer(web_server.build_app(session))) as client:
            headers = {"Cookie": f"{web_server.COOKIE_NAME}={session.token}"}
            refused = await client.post("/end", headers=headers)
            origin = f"http://{client.host}:{client.port}"
            answer = await client.post("/end", headers={**headers, "Origin": origin})
            for _ in range(60):
                if session.torn_down:
                    break
                await asyncio.sleep(0.02)
            return refused.status, answer.status, session.torn_down

    assert asyncio.run(scenario()) == (401, 200, True)


def test_a_skipped_item_is_not_a_cut_list(tmp_path, monkeypatch) -> None:
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "secret").mkdir()
    manager = SimpleNamespace(
        approved_dirs=[tmp_path],
        _is_safe_path=lambda p: "secret" not in str(p),
        is_blocked_download_file=lambda p: False,
    )
    monkeypatch.setattr(files, "_file_manager", lambda: manager)
    monkeypatch.setattr(files, "_folder", lambda _s, _r: (tmp_path, ""))
    result = files.list_folder(_session())
    assert [f["name"] for f in result["files"]] == ["a.txt"] and result["more"] is False
    monkeypatch.setattr(files, "_MAX_LIST_ITEMS", 0)
    assert files.list_folder(_session())["more"] is True


def test_link_codes_are_masked_in_logs() -> None:
    assert "SECRET" not in redact_secrets("GET /?t=SECRET HTTP/1.1") + redact_secrets("/download?path=a&k=SECRET")


def test_stopping_the_bot_stops_its_tunnel_but_not_your_apps(monkeypatch) -> None:
    killed = []
    child = lambda pid, name, *cmd: SimpleNamespace(pid=pid, name=lambda: name, cmdline=lambda: list(cmd))  # noqa: E731
    bot = SimpleNamespace(
        children=lambda recursive: [
            child(1, "cloudflared.exe"), child(2, "Code.exe"), child(3, "node.exe", "claude", "remote-control"),
        ],
        terminate=lambda: None, wait=lambda timeout: None,
    )
    monkeypatch.setattr(process_utils.psutil, "Process", lambda pid: bot)
    monkeypatch.setattr(process_utils.psutil, "pid_exists", lambda pid: False)
    monkeypatch.setattr(process_utils, "kill_tree", killed.append)
    assert process_utils.stop_process(77) is True
    assert killed == [1, 3]


def test_kill_tree_ends_the_program_behind_a_wrapper() -> None:
    import subprocess

    import psutil

    code = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); print(p.pid, flush=True); p.wait()"
    wrapper = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    real = int(wrapper.stdout.readline())
    process_utils.kill_tree(wrapper.pid)
    wrapper.wait(5)
    assert not psutil.pid_exists(real) or psutil.Process(real).status() == psutil.STATUS_ZOMBIE
