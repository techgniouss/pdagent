"""Per-user Google logins, Telegram UX helpers, recipe buttons and remote link codes."""
import asyncio
import os
import time
from pathlib import Path

import pytest

from pocket_desk_agent import telegram_ux
from pocket_desk_agent.antigravity_auth import TokenStorage
from pocket_desk_agent.config import Config


# ── per-user Google logins ─────────────────────────────────────────────────

@pytest.fixture()
def users(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(Config, "AUTHORIZED_USER_IDS", [111, 222])
    return tmp_path


def test_each_user_has_their_own_token_file(users) -> None:
    a = TokenStorage(app_name="t", user_id=111)
    b = TokenStorage(app_name="t", user_id=222)
    a.save_tokens({"refresh_token": "owner"})
    assert b.load_tokens() is None
    b.save_tokens({"refresh_token": "second"})
    assert a.load_tokens()["refresh_token"] == "owner"
    assert b.load_tokens()["refresh_token"] == "second"
    b.clear_tokens()
    assert a.load_tokens()["refresh_token"] == "owner"  # logout is per user


def test_owner_still_reads_the_old_shared_sign_in(users) -> None:
    shared = TokenStorage(app_name="t")
    shared.save_tokens({"refresh_token": "from-before"})
    assert TokenStorage(app_name="t", user_id=111).load_tokens()["refresh_token"] == "from-before"
    # Another allowed user does not inherit the owner's Google account.
    assert TokenStorage(app_name="t", user_id=222).load_tokens() is None


def test_owner_logout_also_clears_the_shared_file(users) -> None:
    shared = TokenStorage(app_name="t")
    shared.save_tokens({"refresh_token": "from-before"})
    owner = TokenStorage(app_name="t", user_id=111)
    owner.clear_tokens()
    assert owner.load_tokens() is None


def test_newest_file_wins_for_the_owner(users) -> None:
    owner = TokenStorage(app_name="t", user_id=111)
    owner.save_tokens({"refresh_token": "old"})
    past = time.time() - 100
    os.utime(owner.tokens_file, (past, past))
    TokenStorage(app_name="t").save_tokens({"refresh_token": "new from pdagent auth"})
    assert owner.load_tokens()["refresh_token"] == "new from pdagent auth"


# ── Telegram helpers ───────────────────────────────────────────────────────

def test_deep_link_is_sanitised() -> None:
    assert telegram_ux.deep_link("@MyBot", "menu_screen") == "https://t.me/MyBot?start=menu_screen"
    assert telegram_ux.deep_link("MyBot", "a b&c") == "https://t.me/MyBot?start=abc"


def test_deep_link_payload_opens_a_menu_area() -> None:
    from pocket_desk_agent.handlers import menu

    assert menu.area_for_payload("menu_screen").key == "screen"
    assert menu.area_for_payload("files").key == "files"
    assert menu.area_for_payload("nope") is None


class _Bot:
    def __init__(self, fail_for=()):
        self.calls = []
        self.fail_for = set(fail_for)

    async def set_my_commands(self, commands, scope=None):
        chat = getattr(scope, "chat_id", None)
        if chat in self.fail_for:
            raise RuntimeError("chat not found")
        self.calls.append(("set", chat))

    async def delete_my_commands(self, scope=None):
        self.calls.append(("delete_default", None))

    async def set_message_reaction(self, **kwargs):
        self.calls.append(("react", kwargs["reaction"][0].emoji if kwargs["reaction"] else None))


def test_command_list_only_in_allowed_chats() -> None:
    bot = _Bot()
    asyncio.run(telegram_ux.sync_command_menu(bot, ["x"], [1, 2]))
    assert bot.calls == [("set", 1), ("set", 2), ("delete_default", None)]


def test_command_list_stays_public_when_no_chat_can_be_targeted() -> None:
    bot = _Bot(fail_for={1})
    asyncio.run(telegram_ux.sync_command_menu(bot, ["x"], [1]))
    assert bot.calls == [("set", None)]


def test_reactions_use_standard_emoji_and_can_be_turned_off(monkeypatch) -> None:
    bot = _Bot()
    asyncio.run(telegram_ux.react(bot, 1, 2, telegram_ux.REACTION_RECEIVED))
    assert bot.calls == [("react", "👀")]
    monkeypatch.setenv("REACTIONS_ENABLED", "false")
    asyncio.run(telegram_ux.react(bot, 1, 2, "👀"))
    assert len(bot.calls) == 1


def test_progress_message_edits_one_message() -> None:
    sent, edits = [], []

    class Msg:
        async def edit_text(self, text, **kwargs):
            edits.append(text)

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append(text)
            return Msg()

    progress = telegram_ux.ProgressMessage(Bot(), 1)
    asyncio.run(progress.update("step 1"))
    asyncio.run(progress.update("step 2"))
    assert sent == ["step 1"] and edits == ["step 2"]


# ── remote link codes ──────────────────────────────────────────────────────

def test_each_remote_link_code_works_once() -> None:
    from pocket_desk_agent.remote.session import ACTIVE_SESSIONS, RemoteSession

    session = RemoteSession.create(user_id=77, chat_id=1, port=0, fps=5, quality=60, max_width=1280)
    try:
        browser, qr = session.link_token, session.new_link_token()
        assert session.consume_link_token(browser)
        assert not session.consume_link_token(browser)
        assert session.consume_link_token(qr)
        for _ in range(10):
            session.new_link_token()
        assert len(session.unused_link_tokens) <= 12
    finally:
        ACTIVE_SESSIONS.pop(77, None)


# ── recipe buttons ─────────────────────────────────────────────────────────

def test_recipe_buttons_fit_and_map_to_commands() -> None:
    from pocket_desk_agent.command_map import find_handler
    from pocket_desk_agent.handlers import recipe_buttons

    for _label, command, _prompt in recipe_buttons.STEP_TYPES:
        assert find_handler(command) is not None
    markups = [
        recipe_buttons.recipe_list_markup(1, ["a" * 80, "b"]),
        recipe_buttons.recipe_actions_markup("39.abcdef"),
        recipe_buttons.step_types_markup("39.abcdef"),
    ]
    for markup in markups:
        for row in markup.inline_keyboard:
            for button in row:
                assert len(button.callback_data.encode()) <= 64
    index, list_id = markups[0].inline_keyboard[1][0].callback_data.rsplit(":", 1)[1].split(".")
    assert recipe_buttons._recipe_lists.item(1, list_id, index) == "b"
    assert recipe_buttons._recipe_lists.item(2, list_id, index) is None  # another user's list


def test_list_buttons_are_per_user_and_fit() -> None:
    from pocket_desk_agent.handlers import list_buttons

    markup = list_buttons.saved_commands_markup(5, ["deploy", "x" * 80])
    for row in markup.inline_keyboard:
        for button in row:
            assert len(button.callback_data.encode()) <= 64
    list_id = markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    assert list_buttons._lists.item(5, list_id, "0") == "deploy"
    assert list_buttons._lists.item(6, list_id, "0") is None
    # A newer list doesn't change what the older list's buttons mean.
    newer = list_buttons.saved_commands_markup(5, ["other"])
    assert newer.inline_keyboard[0][0].callback_data != markup.inline_keyboard[0][0].callback_data
    assert list_buttons._lists.item(5, list_id, "0") == "deploy"


def test_every_command_is_reachable_without_typing() -> None:
    from pocket_desk_agent.command_map import COMMAND_REGISTRY
    from pocket_desk_agent.handlers import menu

    in_menu = {item.command for area in menu.AREAS for item in area.items}
    # Reached through other buttons (recipe/list/login flows), the merged
    # commands, or needing a reply to a photo / a secret typed by hand.
    elsewhere = {
        "start", "menu", "authcode", "setnvidiakey", "pasteimage",
        # Offered in every reply prompt ("Send /cancel to stop").
        "cancel",
    }
    missing = {name for name, _h, _d in COMMAND_REGISTRY} - in_menu - elsewhere
    assert not missing, missing
