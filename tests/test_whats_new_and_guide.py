"""What's new in update messages, the changelog rule check, and the guide."""
import asyncio
import importlib.util
import json
import types
from pathlib import Path

import pytest

from pocket_desk_agent import updater, whats_new

ROOT = Path(__file__).resolve().parents[1]

SAMPLE = """# Changelog

## [Unreleased]

## [2.1.0] - 2026-01-02

### Added
- Remote desktop: show only the app in front.
- `/media`: volume and **lock** buttons, see [docs](docs/x.md).
  - a nested detail line
- Third thing.

### Fixed
- Fourth thing.
- Fifth thing.

## [2.0.0] - 2025-12-01
- Old thing.
"""


def test_section_lines_and_highlights() -> None:
    assert whats_new.section_lines(SAMPLE, "2.1.0") == [
        "Remote desktop: show only the app in front.",
        "`/media`: volume and **lock** buttons, see [docs](docs/x.md).",
        "Third thing.",
        "Fourth thing.",
        "Fifth thing.",
    ]
    top = whats_new.highlights("v2.1.0", limit=4, text=SAMPLE)
    assert top[1] == "/media: volume and lock buttons, see docs."
    assert len(top) == 4
    assert whats_new.highlights("9.9.9", text=SAMPLE) == []


def test_the_real_changelog_has_highlights_for_this_version() -> None:
    version = __import__("tomllib").loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert whats_new.highlights(version), f"CHANGELOG.md has no section for {version}"


def test_update_notice_lists_whats_new(monkeypatch) -> None:
    info = updater.UpdateInfo(
        up_to_date=False, local_sha="pypi-install", remote_sha="9.0.0", remote_message="v9.0.0 available on PyPI",
        remote_author="", remote_date="", commits_behind=1, changelog=["Use my_model now", "Faster [remote]"],
    )
    text = updater.format_update_notification(info)
    assert "What's new" in text and "• Use my\\_model now" in text and "Faster \\[remote]" in text
    info.changelog = []
    assert "v9.0.0 available on PyPI" in updater.format_update_notification(info)


def test_pypi_check_fetches_highlights_once_per_version(monkeypatch) -> None:
    calls = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"info": {"version": "99.0.0"}}

    monkeypatch.setattr(updater.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(whats_new, "fetch_highlights", lambda v: calls.append(v) or ["New thing"])
    monkeypatch.setattr(updater, "_whats_new_cache", {})
    first = updater.check_pypi_version()
    second = updater.check_pypi_version()
    assert first.changelog == second.changelog == ["New thing"] and calls == ["99.0.0"]


def test_fetch_highlights_reads_the_release_changelog(monkeypatch) -> None:
    seen = []

    def fake_get(url, timeout):
        seen.append(url)
        if "/v2.1.0/" in url:
            return types.SimpleNamespace(status_code=200, text=SAMPLE)
        return types.SimpleNamespace(status_code=404, text="")

    import requests

    monkeypatch.setattr(requests, "get", fake_get)
    assert whats_new.fetch_highlights("2.1.0", limit=1) == ["Remote desktop: show only the app in front."]
    assert seen[0].endswith("/v2.1.0/CHANGELOG.md")

    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    assert whats_new.fetch_highlights("2.1.0") == []


def test_just_updated_message_once_and_not_on_first_install(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(whats_new, "local_changelog", lambda: SAMPLE)
    store = tmp_path / "last_version.txt"
    assert whats_new.just_updated_message("2.0.0", store=store) is None  # first run only records
    text = whats_new.just_updated_message("2.1.0", store=store)
    assert text.startswith("🎉 You're now on v2.1.0. What's new:") and "• Third thing." in text
    assert whats_new.just_updated_message("2.1.0", store=store) is None  # once
    assert whats_new.just_updated_message("2.0.0", store=store) is None  # going back says nothing
    assert store.read_text() == "2.0.0"


# ── Changelog rule ──────────────────────────────────────────────────────
def _checker():
    spec = importlib.util.spec_from_file_location("check_changelog", ROOT / "scripts" / "check_changelog.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_changelog_check() -> None:
    check = _checker().needs_entry
    assert check(["pocket_desk_agent/remote/capture.py"])[0] is True
    assert check(["pocket_desk_agent/remote/capture.py", "CHANGELOG.md"])[0] is False
    assert check(["tests/test_x.py", "docs/REMOTE.md", ".github/workflows/tests.yml"])[0] is False
    assert check(["pocket_desk_agent/x.py"], labels=["no-changelog"])[0] is False
    assert check(["pocket_desk_agent/x.py"], title="Refactor capture [No Changelog]")[0] is False
    assert check(["pocket_desk_agent\\x.py"])[0] is True


def test_every_ai_is_told_to_keep_the_changelog() -> None:
    for name in ("AGENTS.md", "CLAUDE.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "## Changelog (every change a user can notice)" in text and "plain, high-level user words" in text
    workflow = (ROOT / ".github" / "workflows" / "changelog.yml").read_text(encoding="utf-8")
    # The PR title reaches the script through the environment, never the shell line.
    assert "PR_TITLE: ${{ github.event.pull_request.title }}" in workflow
    assert "run: python scripts/check_changelog.py \"origin/$BASE_REF\"" in workflow


def test_changelog_ships_in_the_package() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"CHANGELOG.md" = "pocket_desk_agent/CHANGELOG.md"' in text and '"/CHANGELOG.md"' in text


# ── Guide ───────────────────────────────────────────────────────────────
@pytest.fixture()
def guide(tmp_path, monkeypatch):
    from pocket_desk_agent.handlers import guide as module

    monkeypatch.setattr(module, "_seen_path", lambda: tmp_path / "guide_seen.json")
    return module


def test_main_menu_has_a_guide_and_every_area_has_a_how_to(guide) -> None:
    from pocket_desk_agent.handlers import menu

    buttons = [b.callback_data for row in menu.main_menu_markup().inline_keyboard for b in row]
    assert "gd:g" in buttons
    assert set(guide.AREA_GUIDES) == {area.key for area in menu.AREAS}
    data = [b.callback_data for row in guide.guide_markup().inline_keyboard for b in row]
    assert "gd:t:0" in data and "mn:m" in data and all(len(d.encode()) <= 64 for d in data)


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))


def test_tour_is_offered_once(guide) -> None:
    bot = _Bot()
    assert asyncio.run(guide.offer_tour(bot, 5, 5)) is True
    assert asyncio.run(guide.offer_tour(bot, 5, 5)) is False
    assert len(bot.sent) == 1 and bot.sent[0][1] == guide.TOUR_STEPS[0]
    assert json.loads((Path(guide._seen_path())).read_text()) == [5]


def test_tour_not_marked_when_the_message_fails(guide) -> None:
    class Failing:
        async def send_message(self, **kwargs):
            raise RuntimeError("chat not found")

    assert asyncio.run(guide.offer_tour(Failing(), 6, 6)) is False
    assert not guide.has_seen_tour(6)


def _query(data):
    edits = []

    class Query:
        def __init__(self):
            self.data = data

        async def edit_message_text(self, text, reply_markup=None):
            edits.append((text, reply_markup))

    return types.SimpleNamespace(callback_query=Query(), effective_user=types.SimpleNamespace(id=7)), edits


def test_guide_buttons(guide) -> None:
    update, edits = _query("gd:a:screen")
    assert asyncio.run(guide.handle_guide_callback(update, None))
    assert edits[0][0] == guide.AREA_GUIDES["screen"]

    update, edits = _query("gd:t:1")
    asyncio.run(guide.handle_guide_callback(update, None))
    labels = [b.text for row in edits[0][1].inline_keyboard for b in row]
    assert edits[0][0] == guide.TOUR_STEPS[1] and labels == ["Next ▶️", "Skip"]

    last = len(guide.TOUR_STEPS) - 1
    update, edits = _query(f"gd:t:{last}")
    asyncio.run(guide.handle_guide_callback(update, None))
    assert [b.text for row in edits[0][1].inline_keyboard for b in row] == ["✅ Done"]

    update, edits = _query("gd:x")
    asyncio.run(guide.handle_guide_callback(update, None))
    assert guide.has_seen_tour(7) and "Guide" in edits[0][0]

    update, edits = _query("gd:t:99")
    asyncio.run(guide.handle_guide_callback(update, None))
    assert edits[0][0] == guide.GUIDE_TEXT

    update, _ = _query("mn:m")
    assert asyncio.run(guide.handle_guide_callback(update, None)) is False


def test_first_update_with_this_feature_still_says_whats_new(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(whats_new, "local_changelog", lambda: SAMPLE)
    store = tmp_path / "last_version.txt"
    text = whats_new.just_updated_message("2.1.0", store=store, updated=True)
    assert text and text.startswith("🎉 You're now on v2.1.0") and store.read_text() == "2.1.0"
