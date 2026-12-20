"""Settings and bot log, PC health, file actions, uploads, media and lock."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from pocket_desk_agent.handlers import pc_tools


@pytest.fixture
def approved(tmp_path, monkeypatch):
    from pocket_desk_agent.handlers import _shared

    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setattr(_shared.file_manager, "approved_dirs", [root])
    monkeypatch.setattr(_shared.file_manager, "current_dirs", {1: root})
    return root


def test_log_hides_keys_and_tokens(tmp_path, monkeypatch) -> None:
    log = tmp_path / "bot.log"
    log.write_text(
        "ok line\n"
        "POST https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawZ/getUpdates\n"
        "saved key sk-proj-abcdefghijklmnopqrstu and nvapi-ABCDEFGHIJKLMNOPQ\n"
        'payload {"api_key": "plainsecret123"}\n'
    )
    monkeypatch.setattr(pc_tools, "log_path", lambda: log)
    text = pc_tools.log_text()
    assert "ok line" in text
    for secret in ("AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawZ", "sk-proj-abc", "nvapi-ABC", "plainsecret123"):
        assert secret not in text
    assert "[hidden]" in text


def test_rename_move_and_delete_stay_inside_approved_folders(approved) -> None:
    (approved / "a.txt").write_text("x")
    (approved / "dest").mkdir()
    assert "Renamed" in pc_tools.rename_or_move(1, "a.txt", "b.txt", move=False)
    assert (approved / "b.txt").exists()
    assert "can't contain a folder" in pc_tools.rename_or_move(1, "b.txt", "../b.txt", move=False)
    assert "outside" in pc_tools.rename_or_move(1, "b.txt", "..", move=True)
    assert "Moved" in pc_tools.rename_or_move(1, "b.txt", "dest", move=True)
    assert (approved / "dest" / "b.txt").exists()
    assert "isn't empty" in pc_tools.delete_path(approved / "dest")
    assert "Deleted" in pc_tools.delete_path(approved / "dest" / "b.txt")
    assert "Deleted" in pc_tools.delete_path(approved / "dest")
    assert "isn't there" in pc_tools.delete_path(approved.parent)


def test_delete_asks_first_and_the_button_works_once(approved) -> None:
    (approved / "old.log").write_text("x")
    replies = []

    async def reply_text(text, **kw):
        replies.append((text, kw))

    update = SimpleNamespace(
        message=SimpleNamespace(text="/file delete old.log", reply_text=reply_text),
        effective_user=SimpleNamespace(id=1),
    )
    asyncio.run(pc_tools.file_command(update, SimpleNamespace(args=["delete", "old.log"])))
    assert "can't be undone" in replies[0][0] and (approved / "old.log").exists()
    data = replies[0][1]["reply_markup"].inline_keyboard[0][0].callback_data

    edits = []

    async def edit(text, **kw):
        edits.append(text)

    def press(user_id):
        query = SimpleNamespace(data=data, edit_message_text=edit, message=SimpleNamespace(reply_text=reply_text))
        asyncio.run(pc_tools.handle_pc_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=user_id)), None))

    press(2)  # someone else's tap does nothing
    assert (approved / "old.log").exists()
    press(1)
    assert not (approved / "old.log").exists() and "Deleted" in edits[-1]
    press(1)
    assert "out of date" in edits[-1]


def test_upload_names_are_made_safe_and_never_overwrite(approved) -> None:
    assert pc_tools.safe_upload_name("..\\..\\evil.bat") == "evil.bat"
    assert pc_tools.safe_upload_name('a<b>:c?.txt') == "a_b__c_.txt"
    (approved / "report.pdf").write_text("x")
    assert pc_tools._free_name(approved, "report.pdf").name == "report (1).pdf"


def test_a_sent_file_is_saved_in_the_current_folder(approved) -> None:
    saved = {}
    replies = []

    class _File:
        async def download_to_drive(self, custom_path):
            Path(custom_path).write_text("data")
            saved["path"] = custom_path

    async def get_file():
        return _File()

    async def reply_text(text, **kw):
        replies.append(text)

    document = SimpleNamespace(mime_type="application/pdf", file_size=1000, file_name="notes.pdf", get_file=get_file)
    update = SimpleNamespace(message=SimpleNamespace(document=document, reply_text=reply_text), effective_user=SimpleNamespace(id=1))
    asyncio.run(pc_tools.handle_document_upload(update, None))
    assert Path(saved["path"]) == approved / "notes.pdf" and "Saved" in replies[0]


def test_settings_save_to_the_config_file(tmp_path, monkeypatch) -> None:
    from pocket_desk_agent import configure
    from pocket_desk_agent.config import Config

    monkeypatch.setattr(configure, "config_path", lambda: tmp_path / "config")
    monkeypatch.setattr(configure, "ensure_app_dir", lambda: tmp_path)
    monkeypatch.delenv("APPROVAL_TIMEOUT_MINUTES", raising=False)
    pc_tools._save_feature("approval_timeout_minutes", "APPROVAL_TIMEOUT_MINUTES", "30")
    pc_tools._save_feature("auto_update_enabled", "AUTO_UPDATE_ENABLED", "false")
    text = (tmp_path / "config").read_text()
    assert "approval_timeout_minutes = 30" in text and "auto_update_enabled = false" in text
    assert pc_tools._approval_minutes() == 30 and Config.AUTO_UPDATE_ENABLED is False
    monkeypatch.delenv("APPROVAL_TIMEOUT_MINUTES", raising=False)
    monkeypatch.setenv("AUTO_UPDATE_ENABLED", "true")
    Config.load()


def test_pc_health_lists_programs_with_close_buttons() -> None:
    text, busiest = pc_tools.health_snapshot()
    assert "Processor" in text and "Memory" in text
    markup = pc_tools.health_markup(1, busiest)
    assert markup.inline_keyboard[-1][0].text == "🔄 Refresh"
    assert all(len(b.callback_data) <= 64 for row in markup.inline_keyboard for b in row)


def test_closing_a_program_checks_it_is_still_the_same_one() -> None:
    import os

    assert "already closed" in pc_tools.close_program(os.getpid(), "not-the-same-name", 0)


def test_media_buttons_cover_volume_playback_and_lock() -> None:
    labels = [b.text for row in pc_tools.media_markup().inline_keyboard for b in row]
    assert "🔊" in labels and "⏯" in labels and "🔒 Lock the PC" in labels
