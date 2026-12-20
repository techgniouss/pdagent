"""Remote control upgrades: session buttons and the chat's Remote button,
fixed links, changed-parts frames, window view, blocked-click warnings,
files in the viewer, PC sound and /remote setup."""
import asyncio
import hashlib
import hmac
import json
import time
import types
from pathlib import Path
from urllib.parse import urlencode

import pytest

PIL = pytest.importorskip("PIL")
xxhash = pytest.importorskip("xxhash")
pytest.importorskip("aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from PIL import Image  # noqa: E402

from pocket_desk_agent.config import Config  # noqa: E402
from pocket_desk_agent.handlers import remote  # noqa: E402
from pocket_desk_agent.remote import audio, capture, files, input_bridge, tunnel, web_server, winstate  # noqa: E402
from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession, teardown  # noqa: E402

UID = 4242
BOT_TOKEN = "123456:TEST-token-for-hmac"


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    ACTIVE_SESSIONS.pop(UID, None)


def _session(**kw) -> RemoteSession:
    session = RemoteSession.create(user_id=UID, chat_id=UID, port=0, fps=10, quality=60, max_width=1280)
    for key, value in kw.items():
        setattr(session, key, value)
    return session


def _run(coro):
    return asyncio.run(coro)


# ── Changed parts only ──────────────────────────────────────────────────
def _image(color=(10, 20, 30), size=(320, 180)):
    return Image.new("RGB", size, color)


def test_changed_rects_finds_only_the_changed_tiles() -> None:
    before = _image()
    after = before.copy()
    after.putpixel((70, 10), (255, 255, 255))  # tile column 1, row 0
    after.putpixel((300, 170), (255, 255, 255))  # last column, last row
    rects = capture.changed_rects(before, after)
    assert rects == [(64, 0, 64, 64), (256, 128, 64, 52)]
    assert capture.changed_rects(before, before.copy()) == []


def test_neighbouring_changed_tiles_join_into_one_part() -> None:
    before = _image()
    after = before.copy()
    for x in range(0, 140):
        after.putpixel((x, 5), (200, 0, 0))
    assert capture.changed_rects(before, after) == [(0, 0, 192, 64)]


def test_a_big_change_sends_a_whole_picture() -> None:
    assert capture.changed_rects(_image((0, 0, 0)), _image((255, 255, 255))) is None


def test_patch_round_trip_and_format() -> None:
    image = _image()
    patch = capture.encode_patch(image, [(0, 0, 64, 64), (128, 64, 64, 32)], 60)
    assert patch.startswith(capture.PATCH_MAGIC)
    width, height, parts = capture.decode_patch(patch)
    assert (width, height) == (320, 180)
    assert [(x, y, w, h) for x, y, w, h, _ in parts] == [(0, 0, 64, 64), (128, 64, 64, 32)]
    assert all(data.startswith(b"\xff\xd8") for *_rest, data in parts)


class _Screen:
    """Stands in for mss with one editable monitor."""

    def __init__(self, width=320, height=180):
        self.monitor = {"left": 0, "top": 0, "width": width, "height": height}
        self.monitors = [dict(self.monitor), self.monitor]
        self.pixels = bytearray(width * height * 4)
        self.regions: list[dict] = []
        outer = self

        class _Ctx:
            monitors = outer.monitors

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def grab(self, region):
                outer.regions.append(dict(region))
                if region is outer.monitor:
                    return types.SimpleNamespace(bgra=bytes(outer.pixels), size=(region["width"], region["height"]))
                return types.SimpleNamespace(
                    bgra=bytes(region["width"] * region["height"] * 4), size=(region["width"], region["height"])
                )

        self.mss = lambda: _Ctx()

    def poke(self, x, y, width=320):
        self.pixels[(y * width + x) * 4] = 255


def test_frame_stream_sends_whole_then_parts_then_whole_on_request() -> None:
    session, screen = _session(), _Screen()
    stream = capture.FrameStream(session)
    first = stream.next_frame(screen, xxhash, force=False)
    assert first.startswith(b"\xff\xd8")
    assert stream.next_frame(screen, xxhash, force=False) == b""
    screen.poke(5, 5)
    patch = stream.next_frame(screen, xxhash, force=False)
    assert patch.startswith(capture.PATCH_MAGIC) and len(patch) < len(first)
    assert session.stats["patch"] == 1.0
    stream.request_keyframe()
    screen.poke(6, 6)
    assert stream.next_frame(screen, xxhash, force=False).startswith(b"\xff\xd8")
    # A viewer that fell behind asks for a whole picture through the session.
    session.keyframe_requests += 1
    screen.poke(7, 7)
    assert stream.next_frame(screen, xxhash, force=False).startswith(b"\xff\xd8")


def test_frame_stream_can_be_told_to_send_whole_pictures_only() -> None:
    session, screen = _session(), _Screen()
    stream = capture.FrameStream(session, patches=False)
    stream.next_frame(screen, xxhash, force=False)
    screen.poke(5, 5)
    assert stream.next_frame(screen, xxhash, force=False).startswith(b"\xff\xd8")


def test_video_socket_asks_for_a_whole_picture_after_dropping_one() -> None:
    # The web server must call request_keyframe() where it drops a frame.
    source = Path(web_server.__file__).read_text(encoding="utf-8")
    drop = source[source.index("get_write_buffer_size() > _BACKPRESSURE_BYTES:"):]
    assert "stream.request_keyframe()" in drop.split("continue", 1)[0]


# ── Window view ─────────────────────────────────────────────────────────
def test_window_view_crops_to_the_app_in_front_and_input_follows(monkeypatch) -> None:
    session, screen = _session(), _Screen(width=1000, height=600)
    monkeypatch.setattr(winstate, "foreground_window", lambda: (1, (100, 50, 400, 300), "Notepad"))
    session.update_config(window=True)
    capture.grab_screen(screen, session)
    assert screen.regions[-1] == {"left": 100, "top": 50, "width": 400, "height": 300}
    assert session.capture_rect == (100, 50, 400, 300) and session.capture_title == "Notepad"

    calls = []
    monkeypatch.setitem(__import__("sys").modules, "pyautogui", types.SimpleNamespace(
        click=lambda *a, **k: calls.append(a), FailSafeException=RuntimeError,
    ))
    dispatcher = input_bridge.InputDispatcher(session)
    dispatcher.apply({"type": "click", "x": 0.0, "y": 0.0})
    dispatcher.apply({"type": "click", "x": 1.0, "y": 1.0})
    assert calls == [(100, 50), (499, 349)]

    # Picking a monitor goes back to the whole screen.
    session.update_config(monitor=1)
    capture.grab_screen(screen, session)
    assert session.window_mode is False and session.capture_rect is None


def test_window_view_falls_back_to_the_monitor_without_an_app_in_front(monkeypatch) -> None:
    session, screen = _session(), _Screen()
    monkeypatch.setattr(winstate, "foreground_window", lambda: None)
    session.update_config(window=True)
    capture.grab_screen(screen, session)
    assert screen.regions[-1] == screen.monitor and session.capture_rect is None


def test_clip_rect_keeps_a_maximized_window_on_screen() -> None:
    assert winstate.clip_rect((-8, -8, 1936, 1056), (0, 0, 1920, 1080)) == (0, 0, 1920, 1048)
    assert winstate.clip_rect((1900, 0, 400, 400), (0, 0, 1920, 1080)) is None  # 20 px left on screen
    assert winstate.clip_rect((0, 0, 301, 301), (0, 0, 1920, 1080)) == (0, 0, 300, 300)


def test_app_list_and_switching_are_replies(monkeypatch) -> None:
    session = _session()
    monkeypatch.setattr(winstate, "open_windows", lambda limit=30: [{"id": 7, "title": "Mail", "active": False, "minimized": True}])
    switched = []
    monkeypatch.setattr(winstate, "focus_window", lambda handle: switched.append(handle) or True)
    dispatcher = input_bridge.InputDispatcher(session)
    assert dispatcher.apply({"type": "windows"})["items"][0]["title"] == "Mail"
    assert dispatcher.apply({"type": "focus_window", "id": 7}) == {"type": "focus_window", "ok": True}
    assert switched == [7]


def test_focus_window_refuses_handles_not_in_the_list(monkeypatch) -> None:
    monkeypatch.setattr(winstate, "_IS_WINDOWS", True)
    monkeypatch.setattr(winstate, "open_windows", lambda limit=30: [{"id": 7, "title": "Mail"}])
    import pocket_desk_agent.window_utils as wu

    monkeypatch.setattr(wu, "activate_window", lambda handle: True)
    assert winstate.focus_window(7) is True
    assert winstate.focus_window(8) is False


# ── Warning when Windows ignores clicks ─────────────────────────────────
def test_pong_says_why_windows_ignores_clicks(monkeypatch) -> None:
    session = _session()
    monkeypatch.setattr(winstate, "input_block", lambda: {"reason": "admin", "app": "regedit.exe"})
    reply = input_bridge.InputDispatcher(session).apply({"type": "ping", "t": 1})
    assert reply["blocked"] == {"reason": "admin", "app": "regedit.exe"}
    assert reply["view"] == "screen"


def test_input_block_is_quiet_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(winstate, "_IS_WINDOWS", False)
    assert winstate.input_block() is None
    assert winstate.open_windows() == [] and winstate.foreground_window() is None


def test_input_block_reports_lock_screen_and_admin_apps(monkeypatch) -> None:
    monkeypatch.setattr(winstate, "_IS_WINDOWS", True)
    monkeypatch.setattr(winstate, "_block_cache", (0.0, None))
    monkeypatch.setattr(winstate, "_input_desktop_name", lambda: "Winlogon")
    assert winstate.input_block() == {"reason": "locked"}

    monkeypatch.setattr(winstate, "_block_cache", (0.0, None))
    monkeypatch.setattr(winstate, "_input_desktop_name", lambda: "Default")
    monkeypatch.setattr(winstate, "_self_elevated", False)
    monkeypatch.setattr(winstate, "_user32", lambda: types.SimpleNamespace(GetForegroundWindow=lambda: 99))
    monkeypatch.setattr(winstate, "_window_pid", lambda hwnd: 4321)
    monkeypatch.setattr(winstate, "_process_name", lambda pid: "regedit.exe")
    monkeypatch.setattr(winstate, "_process_elevated", lambda pid=None: None)  # can't read: counts as admin
    assert winstate.input_block() == {"reason": "admin", "app": "regedit.exe"}

    monkeypatch.setattr(winstate, "_block_cache", (0.0, None))
    monkeypatch.setattr(winstate, "_process_elevated", lambda pid=None: False)
    assert winstate.input_block() is None

    # The bot itself runs as administrator: nothing is blocked.
    monkeypatch.setattr(winstate, "_block_cache", (0.0, None))
    monkeypatch.setattr(winstate, "_self_elevated", True)
    monkeypatch.setattr(winstate, "_process_elevated", lambda pid=None: True)
    assert winstate.input_block() is None


# ── Telegram sign-in for the chat's Remote button ───────────────────────
def _init_data(user_id=UID, auth_date=None, bot_token=BOT_TOKEN, extra=None):
    fields = {
        "auth_date": str(int(auth_date if auth_date is not None else time.time())),
        "query_id": "AAH",
        "user": json.dumps({"id": user_id, "first_name": "S"}),
    }
    fields.update(extra or {})
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_telegram_launch_data_is_checked() -> None:
    good = _init_data()
    assert web_server.check_telegram_init_data(good, BOT_TOKEN, UID)
    assert web_server.check_telegram_init_data(_init_data(extra={"signature": "abc"}), BOT_TOKEN, UID)
    assert web_server.check_telegram_init_data(good, BOT_TOKEN, UID + 1) is None  # someone else
    assert web_server.check_telegram_init_data(good, "999:other", UID) is None  # another bot
    assert web_server.check_telegram_init_data(_init_data(auth_date=time.time() - 3600), BOT_TOKEN, UID) is None
    assert web_server.check_telegram_init_data(good.replace("first_name", "last_name"), BOT_TOKEN, UID) is None
    assert web_server.check_telegram_init_data(good + "&user=x", BOT_TOKEN, UID) is None  # repeated field
    assert web_server.check_telegram_init_data("", BOT_TOKEN, UID) is None
    assert web_server.check_telegram_init_data(good, "", UID) is None


async def _client(session, test):
    server = TestServer(web_server.build_app(session))
    async with TestClient(server) as client:
        try:
            await test(client)
        finally:
            session.torn_down = True


def test_remote_button_page_signs_in_once_with_telegram(monkeypatch) -> None:
    monkeypatch.setattr(Config, "TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    session = _session()

    async def scenario(client):
        boot = await client.get("/?tg=1")
        assert boot.status == 200 and "tgWebAppData" in await boot.text()
        assert "pdremote" not in boot.headers.get("Set-Cookie", "")
        data = _init_data()
        ok = await client.post("/tgauth", data=data)
        assert ok.status == 200 and f"pdremote={session.token}" in ok.headers["Set-Cookie"]
        client.session.cookie_jar.clear()
        assert (await client.post("/tgauth", data=data)).status == 403  # no replay
        assert (await client.post("/tgauth", data=_init_data(user_id=1))).status == 403
        assert (await client.post("/tgauth", data=_init_data(), headers={"Origin": "https://evil.example"})).status == 403

    _run(_client(session, scenario))


def test_origin_check_accepts_the_proxy_public_name() -> None:
    request = types.SimpleNamespace(
        headers={"Origin": "https://pc.tailnet.ts.net", "X-Forwarded-Host": "pc.tailnet.ts.net"}, host="127.0.0.1:9000"
    )
    assert web_server._origin_allowed(request)
    request.headers["Origin"] = "https://evil.example"
    assert not web_server._origin_allowed(request)


# ── Files in the viewer ─────────────────────────────────────────────────
@pytest.fixture()
def approved(tmp_path, monkeypatch):
    from pocket_desk_agent.handlers import _shared

    folder = tmp_path / "work"
    folder.mkdir()
    (folder / "notes.txt").write_text("hello", encoding="utf-8")
    (folder / "tool.exe").write_bytes(b"MZ")
    (folder / "sub").mkdir()
    manager = _shared.file_manager
    monkeypatch.setattr(manager, "approved_dirs", [folder])
    monkeypatch.setattr(manager, "current_dirs", {UID: folder})
    return folder


def _cookie_client(client, session):
    client.session.cookie_jar.update_cookies({"pdremote": session.token})
    return {"Origin": f"http://{client.host}:{client.port}"}


def test_files_list_download_and_upload(approved, monkeypatch) -> None:
    monkeypatch.setattr(Config, "REMOTE_UPLOAD_MAX_MB", 1)
    session = _session()

    async def scenario(client):
        assert (await client.get("/files")).status == 401
        origin = _cookie_client(client, session)
        listing = await (await client.get("/files")).json()
        assert listing["ok"] and listing["path"] == str(approved.resolve())
        assert [d["name"] for d in listing["dirs"]] == ["sub"]
        names = {f["name"]: f for f in listing["files"]}
        assert names["tool.exe"]["blocked"] and not names["notes.txt"]["blocked"]
        assert listing["parent"] == ""  # above the approved folder is off limits

        outside = await client.get("/files", params={"path": str(approved.parent)})
        assert outside.status == 400

        got = await client.get("/download", params={"path": str(approved / "notes.txt")})
        assert got.status == 200 and await got.read() == b"hello"
        assert "attachment" in got.headers["Content-Disposition"]
        assert (await client.get("/download", params={"path": str(approved / "tool.exe")})).status == 400

        up = await client.post(
            "/upload", params={"path": str(approved / "sub")}, data=b"phone data",
            headers={**origin, "X-File-Name": "photo%20one.jpg"},
        )
        body = await up.json()
        assert body["ok"], body
        assert (approved / "sub" / "photo one.jpg").read_bytes() == b"phone data"
        again = await client.post("/upload", params={"path": str(approved / "sub")}, data=b"2",
                                  headers={**origin, "X-File-Name": "photo%20one.jpg"})
        assert (await again.json())["ok"] and (approved / "sub" / "photo one (1).jpg").exists()

        # Changes need the viewer's own origin.
        assert (await client.post("/upload", data=b"x", headers={"X-File-Name": "a.txt"})).status == 401
        bad = await client.post("/upload", data=b"x", headers={**origin, "X-File-Name": "run.bat"})
        assert bad.status == 400 and not (approved / "run.bat").exists()
        big = await client.post("/upload", data=b"x" * (1024 * 1024 + 10), headers={**origin, "X-File-Name": "big.bin"})
        assert big.status == 413 and not list(approved.glob("big.bin*"))
        sneaky = await client.post("/upload", data=b"x", headers={**origin, "X-File-Name": "..%2F..%2Fescape.txt"})
        assert (await sneaky.json())["ok"] and (approved / "escape.txt").exists()
        assert not (approved.parent / "escape.txt").exists()

    _run(_client(session, scenario))


def test_one_time_download_link_for_telegram(approved) -> None:
    session = _session()

    async def scenario(client):
        origin = _cookie_client(client, session)
        res = await (await client.post("/dlkey", json={"path": str(approved / "notes.txt")}, headers=origin)).json()
        assert res["ok"] and "&k=" in res["url"]
        client.session.cookie_jar.clear()  # Telegram's downloader has no cookie
        first = await client.get(res["url"])
        assert first.status == 200 and await first.read() == b"hello"
        assert (await client.get(res["url"])).status == 401  # works once
        other = res["url"].split("?")[0] + "?" + urlencode({"path": str(approved / "sub"), "k": res["url"].split("k=")[1]})
        assert (await client.get(other)).status == 401

    _run(_client(session, scenario))


def test_send_file_to_chat_uses_the_bot(approved) -> None:
    sent = []

    class Bot:
        async def send_document(self, chat_id, document, filename):
            sent.append((chat_id, filename, document.read()))

    session = _session(bot=Bot())

    async def scenario(client):
        origin = _cookie_client(client, session)
        res = await (await client.post("/sendfile", json={"path": str(approved / "notes.txt")}, headers=origin)).json()
        assert res["ok"]
        bad = await client.post("/sendfile", json={"path": str(approved / "tool.exe")}, headers=origin)
        assert bad.status == 400

    _run(_client(session, scenario))
    assert sent == [(UID, "notes.txt", b"hello")]


# ── PC sound ────────────────────────────────────────────────────────────
def test_mulaw_round_trip_is_close() -> None:
    np = pytest.importorskip("numpy")
    samples = np.linspace(-1, 1, 2001, dtype=np.float32)
    encoded = audio.mulaw_encode(samples)
    assert len(encoded) == 2001
    decoded = audio.mulaw_decode(encoded)
    assert float(np.max(np.abs(decoded - samples))) < 0.03
    assert audio.to_mono_24k(np.ones((960, 2), dtype=np.float32)).shape == (480,)


def test_sound_socket_says_what_to_install_when_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(audio, "unavailable_reason", lambda: "install soundcard")
    session = _session()

    async def scenario(client):
        origin = _cookie_client(client, session)
        async with client.ws_connect("/ws/audio", headers=origin) as ws:
            message = await ws.receive_json(timeout=2)
        assert message == {"type": "audio", "ok": False, "message": "install soundcard"}

    _run(_client(session, scenario))


def test_sound_needs_windows_and_the_add_on(monkeypatch) -> None:
    monkeypatch.setattr(audio.sys, "platform", "linux")
    assert "Windows" in audio.unavailable_reason()


# ── Fixed link (opt-in) ─────────────────────────────────────────────────
class _FakeProc:
    def __init__(self, lines):
        self._lines = [line.encode() + b"\n" for line in lines]
        self.returncode = None
        self.stdout = self

    async def readline(self):
        if self._lines:
            return self._lines.pop(0)
        await asyncio.sleep(0.01)
        return b""

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


def test_quick_link_stays_the_default(monkeypatch) -> None:
    monkeypatch.delenv("REMOTE_TUNNEL", raising=False)
    Config.load()
    assert Config.REMOTE_TUNNEL == "quick" and tunnel.tunnel_mode() == "quick"
    assert tunnel.local_port_for_mode() == 0
    monkeypatch.setenv("REMOTE_TUNNEL", "nonsense")
    Config.load()
    assert Config.REMOTE_TUNNEL == "quick"
    monkeypatch.delenv("REMOTE_TUNNEL")
    Config.load()


def test_cloudflare_tunnel_needs_its_token_and_address(monkeypatch) -> None:
    monkeypatch.setattr(Config, "REMOTE_TUNNEL", "cloudflare")
    monkeypatch.setattr(Config, "CLOUDFLARE_TUNNEL_TOKEN", "")
    with pytest.raises(tunnel.TunnelSetupError):
        _run(tunnel.start_tunnel(8765))
    monkeypatch.setattr(Config, "CLOUDFLARE_TUNNEL_TOKEN", "eyJ" + "a" * 80)
    monkeypatch.setattr(Config, "REMOTE_PUBLIC_URL", "http://not-https.example")
    with pytest.raises(tunnel.TunnelSetupError):
        _run(tunnel.start_tunnel(8765))
    assert tunnel.local_port_for_mode() == tunnel.CLOUDFLARE_DEFAULT_PORT


def test_cloudflare_token_goes_in_the_environment_not_the_command_line(monkeypatch) -> None:
    token = "eyJ" + "b" * 80
    monkeypatch.setattr(Config, "REMOTE_TUNNEL", "cloudflare")
    monkeypatch.setattr(Config, "CLOUDFLARE_TUNNEL_TOKEN", token)
    monkeypatch.setattr(Config, "REMOTE_PUBLIC_URL", "https://remote.example.com")
    monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cloudflared")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-secret")
    seen = {}

    async def fake_exec(*argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs.get("env")
        return _FakeProc(["INF Registered tunnel connection connIndex=0"])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def scenario():
        proc, url = await tunnel.start_tunnel(8765)
        await tunnel.stop_tunnel(proc)
        return url

    assert _run(scenario()) == "https://remote.example.com"
    assert token not in " ".join(seen["argv"]) and seen["argv"][1:] == ("tunnel", "--no-autoupdate", "run")
    assert seen["env"]["TUNNEL_TOKEN"] == token
    assert "TELEGRAM_BOT_TOKEN" not in seen["env"]


@pytest.mark.parametrize("public,verb", [(True, "funnel"), (False, "serve")])
def test_tailscale_runs_in_the_foreground_and_reads_its_address(monkeypatch, public, verb) -> None:
    monkeypatch.setattr(tunnel, "resolve_tailscale", lambda: "tailscale")
    seen = {}

    async def fake_exec(*argv, **kwargs):
        seen["argv"] = argv
        return _FakeProc(["Available on the internet:", "", "https://my-pc.tail1234.ts.net/", "|-- proxy http://127.0.0.1:9000"])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def scenario():
        proc, url = await tunnel.start_tailscale(9000, public=public)
        await tunnel.stop_tunnel(proc)
        return url

    assert _run(scenario()) == "https://my-pc.tail1234.ts.net"
    assert seen["argv"] == ("tailscale", verb, "9000")


def test_tailscale_asks_to_turn_on_funnel(monkeypatch) -> None:
    monkeypatch.setattr(tunnel, "resolve_tailscale", lambda: "tailscale")

    async def fake_exec(*argv, **kwargs):
        return _FakeProc(["Funnel is not enabled on your tailnet.", "To enable, visit:", "https://login.tailscale.com/f/funnel?node=abc"])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(tunnel.TunnelSetupError) as info:
        _run(tunnel.start_tailscale(9000, public=True))
    assert "https://login.tailscale.com/f/funnel?node=abc" in str(info.value)


# ── Telegram side: buttons, chat button, status, setup ──────────────────
class _Bot:
    def __init__(self):
        self.menu = []
        self.sent = []

    async def set_chat_menu_button(self, chat_id, menu_button):
        self.menu.append((chat_id, menu_button))

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.sent.append((text, reply_markup))

    async def delete_message(self, chat_id, message_id):
        self.sent.append(("deleted", message_id))


def test_session_buttons_open_new_link_status_stop() -> None:
    session = _session(base_url="https://abc.trycloudflare.com")
    markup = remote.session_markup(UID)
    buttons = [b for row in markup.inline_keyboard for b in row]
    opener = buttons[0]
    assert opener.web_app and session.is_unused_link_token(remote._extract_link_token(opener.web_app.url))
    assert [b.callback_data for b in buttons[1:]] == ["rmt:new", "rmt:status", "rmt:stop"]
    group = remote.session_markup(UID, private=False)  # Web App buttons only work in private chats
    assert all(b.web_app is None for row in group.inline_keyboard for b in row)
    ACTIVE_SESSIONS.pop(UID, None)
    none = remote.session_markup(UID)
    assert none.inline_keyboard[0][0].callback_data == "rmt:start"


def test_chat_remote_button_is_added_and_put_back(monkeypatch) -> None:
    from telegram import MenuButtonDefault, MenuButtonWebApp

    monkeypatch.setattr(Config, "REMOTE_MENU_BUTTON", True)
    bot = _Bot()
    session = _session(base_url="https://abc.trycloudflare.com")

    async def scenario():
        await remote._show_menu_button(session, bot)
        await teardown(session)

    _run(scenario())
    (chat, added), (chat2, back) = bot.menu
    assert chat == chat2 == UID
    assert isinstance(added, MenuButtonWebApp) and added.web_app.url == "https://abc.trycloudflare.com/?tg=1"
    assert "t=" not in added.web_app.url  # no code in the button's address
    assert isinstance(back, MenuButtonDefault)


def test_chat_remote_button_can_be_turned_off_and_skips_groups(monkeypatch) -> None:
    bot = _Bot()
    monkeypatch.setattr(Config, "REMOTE_MENU_BUTTON", False)
    _run(remote._show_menu_button(_session(base_url="https://x.example"), bot))
    ACTIVE_SESSIONS.pop(UID, None)
    monkeypatch.setattr(Config, "REMOTE_MENU_BUTTON", True)
    group = RemoteSession.create(user_id=UID, chat_id=-100, port=0, fps=10, quality=60, max_width=1280)
    group.base_url = "https://x.example"
    _run(remote._show_menu_button(group, bot))
    assert bot.menu == []


def _callback_update(data, chat_type="private"):
    edits = []

    class Query:
        def __init__(self):
            self.data = data
            self.message = types.SimpleNamespace(chat=types.SimpleNamespace(id=UID, type=chat_type))

        async def edit_message_reply_markup(self, reply_markup=None):
            edits.append(("markup", reply_markup))

        async def edit_message_text(self, text, reply_markup=None):
            edits.append((text, reply_markup))

    update = types.SimpleNamespace(callback_query=Query(), effective_user=types.SimpleNamespace(id=UID))
    return update, edits


def test_new_link_button_hands_out_a_fresh_one_time_link() -> None:
    session = _session(base_url="https://abc.trycloudflare.com")
    bot = _Bot()
    update, _ = _callback_update("rmt:new")
    assert _run(remote.handle_remote_callback(update, types.SimpleNamespace(bot=bot)))
    text, markup = bot.sent[0]
    token = remote._extract_link_token(text.split("\n")[1])
    assert session.is_unused_link_token(token) and markup is not None


def test_stop_button_ends_the_session(monkeypatch) -> None:
    session = _session(base_url="https://abc.trycloudflare.com")
    bot = _Bot()
    update, edits = _callback_update("rmt:stop")
    _run(remote.handle_remote_callback(update, types.SimpleNamespace(bot=bot)))
    assert session.torn_down and bot.sent[-1][0] == "Remote session ended."
    assert edits == [("markup", None)]


def test_buttons_after_the_session_ended_offer_a_start() -> None:
    bot = _Bot()
    update, _ = _callback_update("rmt:status")
    _run(remote.handle_remote_callback(update, types.SimpleNamespace(bot=bot)))
    text, markup = bot.sent[0]
    assert "No remote session" in text and markup.inline_keyboard[0][0].callback_data == "rmt:start"


def test_setup_buttons_save_the_link_choice(monkeypatch) -> None:
    saved = []
    monkeypatch.setattr(remote, "_save_remote_setting", lambda key, env, value: saved.append((key, env, value)))
    update, edits = _callback_update("rmt:mode:tailscale")
    _run(remote.handle_remote_callback(update, types.SimpleNamespace(bot=_Bot())))
    assert saved == [("tunnel", "REMOTE_TUNNEL", "tailscale")]
    update, _ = _callback_update("rmt:mode:../../etc")
    _run(remote.handle_remote_callback(update, types.SimpleNamespace(bot=_Bot())))
    assert len(saved) == 1


def test_pasted_token_is_saved_and_the_message_deleted(monkeypatch) -> None:
    saved = []
    monkeypatch.setattr(remote, "_save_tunnel_token", lambda token: saved.append(token))
    bot = _Bot()
    replies = []

    class Msg:
        message_id = 55

        async def reply_text(self, text, **kw):
            replies.append(text)

    token = "eyJhIjoiMTIzIiwidCI6IjQ1NiIsInMiOiI3ODkifQ" + "x" * 30
    update = types.SimpleNamespace(
        message=Msg(), effective_user=types.SimpleNamespace(id=UID), effective_chat=types.SimpleNamespace(id=UID, type="private")
    )
    context = types.SimpleNamespace(bot=bot, args=["setup", "token", "cloudflared.exe", "service", "install", token])
    _run(remote.remote_command(update, context))
    assert saved == [token] and ("deleted", 55) in bot.sent
    assert "Token saved" in replies[0] and token not in replies[0]

    saved.clear()
    context.args = ["setup", "token", "hello"]
    _run(remote.remote_command(update, context))
    assert saved == [] and "doesn't look like" in replies[-1]


def test_public_address_is_normalized() -> None:
    assert remote.normalize_public_url("remote.example.com") == "https://remote.example.com"
    assert remote.normalize_public_url("https://remote.example.com/") == "https://remote.example.com"
    for bad in ("http://remote.example.com", "localhost", "https://x.example.com/path", "https://u@x.example.com", ""):
        assert remote.normalize_public_url(bad) is None, bad


def test_start_message_points_to_remote_stop_not_stopremote(monkeypatch) -> None:
    source = Path(remote.__file__).read_text(encoding="utf-8")
    start = source[source.index("async def _start_remote_session"):source.index("async def stop_remote_session")]
    assert "/stopremote" not in start and "/remote stop" in start


def test_menu_offers_remote_link_setup() -> None:
    from pocket_desk_agent.handlers.menu import AREAS

    items = [(item.command, item.args) for area in AREAS for item in area.items]
    assert ("remote", ("setup",)) in items


def test_config_keeps_remote_settings_through_the_full_wizard() -> None:
    from pocket_desk_agent import configure

    assert "tunnel" in configure._KEPT_BY_FULL_WIZARD["remote"]
    assert "cloudflare_tunnel_token" in configure._KEPT_BY_FULL_WIZARD["credentials"]
    assert configure._INI_ENV_MAP[("credentials", "default", "cloudflare_tunnel_token")] == "PDAGENT_CLOUDFLARE_TUNNEL_TOKEN"


def test_tunnel_token_is_kept_from_programs_the_bot_starts(monkeypatch) -> None:
    from pocket_desk_agent.integrations.tools import child_env

    monkeypatch.setenv("PDAGENT_CLOUDFLARE_TUNNEL_TOKEN", "secret")
    assert "PDAGENT_CLOUDFLARE_TUNNEL_TOKEN" not in child_env()


# ── Viewer page ─────────────────────────────────────────────────────────
def test_viewer_has_the_new_keys_and_controls() -> None:
    html = web_server._VIEWER_HTML
    for n in range(1, 13):
        assert f'data-key="f{n}"' in html
    for combo in ("win+left", "win+right", "win+up", "win+down", "alt+f4", "ctrl+shift+esc", "ctrl+w", "ctrl+t"):
        assert f'data-combo="{combo}"' in html
    for element in ('id="appsBtn"', 'id="filesBtn"', 'id="soundBtn"', 'id="blocked"', 'id="appViewBtn"'):
        assert element in html
    assert "web_app_request_file_download" in html
    assert "<script src=" not in web_server._TG_BOOT_HTML


def test_a_left_over_remote_button_is_put_back_at_start() -> None:
    from telegram import MenuButtonCommands, MenuButtonDefault, MenuButtonWebApp, WebAppInfo

    class Bot(_Bot):
        def __init__(self, current):
            super().__init__()
            self.current = current

        async def get_chat_menu_button(self, chat_id):
            return self.current[chat_id]

    bot = Bot({
        1: MenuButtonWebApp(text="Remote", web_app=WebAppInfo(url="https://old.trycloudflare.com/?tg=1")),
        2: MenuButtonCommands(),
        3: MenuButtonWebApp(text="Shop", web_app=WebAppInfo(url="https://shop.example/")),
    })
    _run(remote.clear_stale_menu_buttons(bot, [1, 2, 3]))
    assert [(chat, type(button)) for chat, button in bot.menu] == [(1, MenuButtonDefault)]
