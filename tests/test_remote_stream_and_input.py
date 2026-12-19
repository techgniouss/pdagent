"""Remote desktop: exact change detection, monitors, auto quality, clipboard, ping."""
import asyncio
import sys
import types

import pytest

pytest.importorskip("PIL")
xxhash = pytest.importorskip("xxhash")

from pocket_desk_agent.remote import capture, input_bridge  # noqa: E402
from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession  # noqa: E402


def _session(user_id: int = 71) -> RemoteSession:
    return RemoteSession.create(user_id=user_id, chat_id=1, port=0, fps=10, quality=60, max_width=1280)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for uid in (71, 72, 73):
        ACTIVE_SESSIONS.pop(uid, None)


class _FakeScreen:
    """Stands in for the mss module: two monitors with editable pixels."""

    def __init__(self):
        self.monitors = [
            {"left": -1280, "top": 0, "width": 3200, "height": 1080},
            {"left": 0, "top": 0, "width": 64, "height": 36},
            {"left": -1280, "top": 100, "width": 32, "height": 18},
        ]
        self.pixels = {1: bytearray(64 * 36 * 4), 2: bytearray(32 * 18 * 4)}
        outer = self

        class _Ctx:
            monitors = outer.monitors

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def grab(self, monitor):
                index = outer.monitors.index(monitor)
                return types.SimpleNamespace(bgra=bytes(outer.pixels[index]), size=(monitor["width"], monitor["height"]))

        self.mss = lambda: _Ctx()


def test_a_one_pixel_change_is_sent_at_once() -> None:
    session, screen = _session(), _FakeScreen()
    first, h1 = capture.make_frame(session, screen, xxhash, None, force=True)
    assert first.startswith(b"\xff\xd8")

    same, h2 = capture.make_frame(session, screen, xxhash, h1, force=False)
    assert same == b"" and h2 == h1

    # One pixel, e.g. a text cursor blinking. The old 64x64 thumbnail hash
    # averaged changes this small away until the next keyframe.
    screen.pixels[1][4 * 500] = 255
    changed, h3 = capture.make_frame(session, screen, xxhash, h2, force=False)
    assert changed.startswith(b"\xff\xd8") and h3 != h2
    assert session.stats["frame_kb"] > 0 and "capture_ms" in session.stats


def test_capture_follows_the_chosen_monitor() -> None:
    session, screen = _session(), _FakeScreen()
    capture.make_frame(session, screen, xxhash, None, force=True)
    assert session.monitor_count == 2 and session.monitor_rect == (0, 0, 64, 36)

    session.update_config(monitor=2)
    capture.make_frame(session, screen, xxhash, None, force=True)
    assert session.monitor_rect == (-1280, 100, 32, 18)

    session.update_config(monitor=9)  # out of range: clamped
    assert session.monitor_index == 2


def test_frame_iter_sends_a_new_frame_when_settings_change() -> None:
    session, screen = _session(), _FakeScreen()

    async def scenario():
        frames = []
        async for jpeg in capture.frame_iter(session):
            frames.append(jpeg)
            if len(frames) == 2:
                session.update_config(quality=40)
            if len(frames) == 4:
                session.torn_down = True
        return frames

    original = capture._try_import_mss
    capture._try_import_mss = lambda: screen
    try:
        session.fps = 30
        frames = asyncio.run(scenario())
    finally:
        capture._try_import_mss = original
    # keyframe, unchanged (skipped), forced by the quality change, unchanged
    assert [bool(f) for f in frames] == [True, False, True, False]


def test_quality_drops_under_congestion_and_recovers() -> None:
    session = _session()
    session.update_config(quality=70)
    session.adapt_quality(congested=True)
    session.adapt_quality(congested=True)
    assert session.quality == 50
    for _ in range(10):
        session.adapt_quality(congested=True)
    assert session.quality == 35  # never below the floor
    for _ in range(20):
        session.adapt_quality(congested=False)
    assert session.quality == 70  # back to what the user chose, no higher


def test_frame_rate_allows_up_to_30() -> None:
    session = _session()
    session.update_config(fps=60)
    assert session.fps == 30


@pytest.fixture()
def bridge(monkeypatch):
    calls: list[tuple] = []
    gui = types.SimpleNamespace(
        FailSafeException=RuntimeError,
        moveTo=lambda x, y, _pause=True: calls.append(("moveTo", x, y)),
        click=lambda *a, button="left", _pause=True: calls.append(("click", a, button)),
        mouseDown=lambda *a, button="left", _pause=True: calls.append(("mouseDown", a, button)),
        mouseUp=lambda *a, button="left", _pause=True: calls.append(("mouseUp", a, button)),
        hotkey=lambda *keys, _pause=True: calls.append(("hotkey", keys)),
        scroll=lambda amount, _pause=True: calls.append(("scroll", amount)),
        hscroll=lambda amount, _pause=True: calls.append(("hscroll", amount)),
        position=lambda: (-1280 + 15, 100 + 9),
        size=lambda: (1920, 1080),
    )
    clip = {"value": "on the pc"}
    monkeypatch.setitem(sys.modules, "pyautogui", gui)
    monkeypatch.setitem(
        sys.modules,
        "pyperclip",
        types.SimpleNamespace(paste=lambda: clip["value"], copy=lambda v: clip.__setitem__("value", v)),
    )
    session = _session(72)
    return input_bridge.InputDispatcher(session), calls, clip


def test_clicks_land_on_the_streamed_monitor(bridge) -> None:
    dispatch, calls, _ = bridge
    dispatch.session.monitor_rect = (-1280, 100, 32, 18)
    dispatch.apply({"type": "click", "x": 0.0, "y": 0.0})
    dispatch.apply({"type": "move", "x": 1.0, "y": 1.0})
    assert calls[0] == ("click", (-1280, 100), "left")
    assert calls[1] == ("moveTo", -1280 + 31, 100 + 17)
    cursor = dispatch.cursor_norm()
    assert cursor == {"x": 15 / 31, "y": 9 / 17}


def test_touchpad_drag_presses_where_the_pointer_is(bridge) -> None:
    dispatch, calls, _ = bridge
    dispatch.apply({"type": "down", "button": "left"})
    dispatch.apply({"type": "up", "button": "left"})
    assert calls == [("mouseDown", (), "left"), ("mouseUp", (), "left")]


def test_sideways_scroll_is_horizontal(bridge, monkeypatch) -> None:
    dispatch, calls, _ = bridge
    monkeypatch.setattr(sys, "platform", "linux")
    dispatch.apply({"type": "scroll", "dx": 120, "dy": 0})
    assert calls == [("hscroll", 120)]


def test_ping_reports_latency_stats_and_monitors(bridge) -> None:
    dispatch, _, _ = bridge
    dispatch.session.stats = {"frame_kb": 40.0}
    dispatch.session.monitor_count = 2
    dispatch.session.monitor_rect = (0, 0, 2560, 1440)
    reply = dispatch.apply({"type": "ping", "t": 123.5})
    assert reply["type"] == "pong" and reply["t"] == 123.5
    assert reply["monitors"] == 2 and reply["screen"] == [2560, 1440]
    assert reply["stats"] == {"frame_kb": 40.0}


def test_monitor_switch_answers_with_the_new_monitor(bridge) -> None:
    dispatch, _, _ = bridge
    dispatch.session.monitor_count = 2
    reply = dispatch.apply({"type": "config", "monitor": 2})
    assert reply["monitor"] == 2


def test_clipboard_both_ways(bridge) -> None:
    dispatch, calls, clip = bridge
    assert dispatch.apply({"type": "clipboard_get"}) == {
        "type": "clipboard", "ok": True, "text": "on the pc", "truncated": False,
    }
    reply = dispatch.apply({"type": "clipboard_set", "text": "from the phone", "paste": True})
    assert reply == {"type": "clipboard_set", "ok": True, "pasted": True}
    assert clip["value"] == "from the phone"
    assert calls[-1][0] == "hotkey" and calls[-1][1][-1] == "v"


def test_clipboard_text_is_capped(bridge) -> None:
    dispatch, _, clip = bridge
    dispatch.apply({"type": "clipboard_set", "text": "x" * 50000})
    assert len(clip["value"]) == input_bridge._MAX_CLIPBOARD_CHARS
    clip["value"] = "y" * 50000
    reply = dispatch.apply({"type": "clipboard_get"})
    assert len(reply["text"]) == input_bridge._MAX_CLIPBOARD_CHARS and reply["truncated"] is True
