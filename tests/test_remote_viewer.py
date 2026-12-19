"""The phone viewer page: controls it offers and how gestures become input.

The string checks run everywhere. ``test_viewer_gestures_in_jsdom`` drives the
real page with simulated touches when node and jsdom are installed
(``npm install jsdom``); it is skipped otherwise.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pocket_desk_agent.remote.web_server import _VIEWER_HTML


def _section(start_marker: str, end_marker: str) -> str:
    start = _VIEWER_HTML.index(start_marker)
    end = _VIEWER_HTML.index(end_marker, start)
    return _VIEWER_HTML[start:end]


def test_viewer_offers_the_phone_controls() -> None:
    for element in (
        'id="dragBtn"', 'id="mouseBtn"', 'id="rcBtn"', 'id="kbBtn"', 'id="keyrow"',
        'id="pasteBtn"', 'id="copyBtn"', 'id="monBtn"', 'id="setBtn"', 'id="widthSel"',
        'id="endBtn"', 'id="meter"',
    ):
        assert element in _VIEWER_HTML, element
    for key in ('data-key="esc"', 'data-key="tab"', 'data-mod="ctrl"', 'data-mod="win"',
                'data-combo="ctrl+c"', 'data-combo="alt+tab"', 'data-combo="win+d"'):
        assert key in _VIEWER_HTML, key


def test_viewer_buttons_are_labelled_and_large_enough_to_tap() -> None:
    toolbar = _section('<div id="toolbar"', "</div>")
    for button in re.findall(r"<button[^>]*>", toolbar):
        assert "aria-label=" in button, button
    assert "min-height:44px" in _VIEWER_HTML
    assert 'role="status" aria-live="polite"' in _VIEWER_HTML


def test_plain_swipe_does_not_press_the_mouse_button() -> None:
    touchmove = _section("canvas.addEventListener('touchmove'", "canvas.addEventListener('touchend'")
    # A mouse-down only happens after a long-press or with Drag mode on.
    assert "if (touch.held || dragMode)" in touchmove
    before_guard = touchmove.split("if (touch.held || dragMode)", 1)[0]
    assert "type:'down'" not in before_guard


def test_long_press_right_click_happens_on_release() -> None:
    touchend = _section("canvas.addEventListener('touchend'", "canvas.addEventListener('touchcancel'")
    assert "touch.held" in touchend and "'right'" in touchend


def test_scroll_uses_accumulated_steps_of_one_wheel_notch() -> None:
    assert re.search(r"TOUCH_SCROLL_UNIT\s*=\s*120", _VIEWER_HTML)
    assert "function scrollSteps(delta, carry)" in _VIEWER_HTML


def test_end_button_stops_reconnecting_and_ends_the_session() -> None:
    end = _section("endBtn.addEventListener('click'", "updateZoomUi();\n})();")
    assert "stopped = true" in end and "type:'end'" in end
    assert "if (stopped) return;" in _section("function connectVideo()", "// ── Input WebSocket")


def test_telegram_mini_app_support_needs_no_external_script() -> None:
    assert "web_app_setup_swipe_behavior" in _VIEWER_HTML
    assert "<script src=" not in _VIEWER_HTML


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_viewer_gestures_in_jsdom(tmp_path: Path) -> None:
    script = Path(__file__).parent / "js" / "viewer_gestures.js"
    env = dict(os.environ)
    probe = subprocess.run(["node", "-e", "require('jsdom')"], capture_output=True, env=env)
    if probe.returncode != 0:
        pytest.skip("jsdom is not installed (npm install jsdom)")
    page = tmp_path / "viewer.html"
    page.write_text(_VIEWER_HTML, encoding="utf-8")
    result = subprocess.run(["node", str(script), str(page)], capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
