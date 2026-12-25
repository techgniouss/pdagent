"""Early stop: skip the remaining OCR passes once the exact text is found."""
import asyncio
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

from pocket_desk_agent import automation_utils
from pocket_desk_agent.handlers import automation, scheduling
from pocket_desk_agent.scheduler_registry import ScheduledTask


def _ocr_page(*words):
    """Tesseract-style output for (text, left, top) words, each on its own line."""
    page = {k: [] for k in ("text", "left", "top", "width", "height", "conf", "block_num", "par_num", "line_num")}
    for line, (text, left, top) in enumerate(words):
        for key, value in {
            "text": text, "left": left, "top": top, "width": 80, "height": 20,
            "conf": 90, "block_num": 1, "par_num": 1, "line_num": line,
        }.items():
            page[key].append(value)
    return page


@pytest.fixture
def run_ocr(monkeypatch):
    """Search with one fake page per OCR pass; returns (matches, passes used)."""
    pytesseract = pytest.importorskip("pytesseract")
    monkeypatch.setattr(automation_utils, "_configure_tesseract", lambda module: None)

    def run(pages, search, **kwargs):
        calls = []

        def fake_image_to_data(image, output_type=None, config=""):
            calls.append(config)
            return pages[len(calls) - 1]

        monkeypatch.setattr(pytesseract, "image_to_data", fake_image_to_data)
        matches = automation_utils.find_text_in_image(Image.new("RGB", (400, 200)), search, **kwargs)
        return matches, len(calls)

    return run


SAVE = _ocr_page(("Save", 20, 20))
TWO_SAVES = _ocr_page(("Save", 20, 20), ("Save", 400, 200))
EMPTY = _ocr_page()


def test_stops_after_the_pass_that_finds_exact_text(run_ocr) -> None:
    matches, passes = run_ocr([SAVE, TWO_SAVES, TWO_SAVES, TWO_SAVES], "save", stop_on_exact=True)
    assert passes == 1
    assert [(m.x, m.y) for m in matches] == [(30, 15)]


def test_keeps_every_match_from_the_pass_it_stops_on(run_ocr) -> None:
    matches, passes = run_ocr([EMPTY, TWO_SAVES, SAVE, SAVE], "Save", stop_on_exact=True)
    assert passes == 2
    assert len(matches) == 2


@pytest.mark.parametrize("near_miss", ["Alow", "Allowed"])
def test_fuzzy_or_partial_match_does_not_stop(run_ocr, near_miss) -> None:
    near, exact = _ocr_page((near_miss, 20, 20)), _ocr_page(("Allow", 400, 200))
    matches, passes = run_ocr([near, near, exact, near], "Allow", stop_on_exact=True)
    assert passes == 3
    assert matches[0].text == "Allow"


def test_not_found_still_runs_every_pass(run_ocr) -> None:
    assert run_ocr([EMPTY] * 4, "Save", stop_on_exact=True) == ([], 4)


def test_default_runs_every_pass_and_finds_later_matches(run_ocr) -> None:
    matches, passes = run_ocr([SAVE, TWO_SAVES, EMPTY, EMPTY], "Save")
    assert passes == 4
    assert len(matches) == 2


@pytest.fixture
def searches(monkeypatch):
    """Replace the OCR search and record whether each caller asked for early stop."""
    seen = []

    def fake_find(image, text, stop_on_exact=False):
        seen.append((text, stop_on_exact))
        return [automation_utils.OCRMatch(text, 50, 60, 40, 50, 20, 20, 95.0)]

    clicks = []
    monkeypatch.setattr(automation_utils, "find_text_in_image", fake_find)
    monkeypatch.setattr(
        automation_utils, "annotate_screenshot_with_markers", lambda image, matches: Image.new("RGB", (10, 10))
    )
    monkeypatch.setitem(sys.modules, "pyautogui", SimpleNamespace(
        screenshot=lambda region=None: Image.new("RGB", (100, 100)),
        click=lambda x, y: clicks.append((x, y)),
    ))
    monkeypatch.setitem(sys.modules, "pyperclip", SimpleNamespace(copy=lambda text: None))
    monkeypatch.setitem(sys.modules, "pytesseract", SimpleNamespace(
        pytesseract=SimpleNamespace(tesseract_cmd=""), get_tesseract_version=lambda: "5",
    ))
    monkeypatch.setattr(automation, "record_action_if_active", lambda *args: False)
    return SimpleNamespace(seen=seen, clicks=clicks)


class _Bot:
    def __init__(self):
        self.texts = []

    async def send_message(self, chat_id, text, **kwargs):
        self.texts.append(text)

    async def send_photo(self, **kwargs):
        pass


def _run_command(handler):
    async def reply_text(text, **kwargs):
        return None

    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=reply_text),
        effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1),
    )
    asyncio.run(handler(update, SimpleNamespace(args=["Save"], bot=_Bot())))


def test_smartclick_stops_early_and_clicks(searches) -> None:
    _run_command(automation.smartclick_command)
    assert searches.seen == [("Save", True)]
    assert searches.clicks == [(50, 60)]


def test_findtext_lists_matches_from_every_pass(searches) -> None:
    _run_command(automation.findtext_command)
    assert searches.seen == [("Save", False)]


def test_screen_watcher_stops_early_and_reports_no_partial_count(searches, monkeypatch) -> None:
    monkeypatch.setattr(scheduling.platform, "system", lambda: "Windows")
    bot = _Bot()
    task = ScheduledTask(
        id="t1", user_id=1, command="watchscreen", execute_at="2026-01-01T00:00:00",
        metadata={"search_text": "Build done", "scope": "screen", "action_mode": "notify"},
    )
    assert asyncio.run(scheduling._execute_screen_watch(task, bot))[0] is True
    assert searches.seen == [("Build done", True)]
    assert bot.texts == ["Screen watcher detected 'Build done' in screen."]


def test_saved_macro_click_uses_every_pass(searches) -> None:
    from pocket_desk_agent.command_registry import CommandAction

    asyncio.run(scheduling.run_custom_actions([CommandAction(type="smartclick", args=["Save"])]))
    assert searches.seen == [("Save", False)]
    assert searches.clicks == [(50, 60)]
