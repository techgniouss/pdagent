"""Cancelling a menu question ends it and removes its reply bar."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from telegram import ForceReply, ReplyKeyboardRemove

from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import _shared, menu
from pocket_desk_agent.rate_limiter import rate_limiter


class _Bot:
    def __init__(self) -> None:
        self.sent = []
        self.deleted = []
        self._next_id = 100

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self._next_id += 1
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=self._next_id, chat_id=chat_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    async def set_message_reaction(self, **kwargs):
        return True


class _Msg:
    def __init__(self, text: str) -> None:
        self.text = text
        self.message_id = 1
        self.chat = SimpleNamespace(id=5)
        self.chat_id = 5
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs.get("reply_markup")))


@pytest.fixture(autouse=True)
def _clean():
    menu.pending_menu_input.clear()
    menu._menu_prompts.clear()
    for state in (_shared.build_state, _shared.apk_retrieval_state, _shared.getfile_retrieval_state):
        state.clear()
    yield
    menu.pending_menu_input.clear()
    menu._menu_prompts.clear()


def _update(user_id: int, text: str) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=5, type="private"),
        effective_message=None,
        message=_Msg(text),
        callback_query=None,
    )


def _ask(bot: _Bot, user_id: int = 1) -> None:
    context = SimpleNamespace(bot=bot)
    asyncio.run(menu.ask_for_input(context, 5, user_id, "typeenter", "✍️ Type + Enter: Send the text to type"))


def test_cancel_is_a_real_command() -> None:
    from pocket_desk_agent.command_map import COMMAND_REGISTRY

    assert "cancel" in {name for name, _h, _d in COMMAND_REGISTRY}


def test_slash_cancel_ends_the_question_and_deletes_its_prompt(monkeypatch) -> None:
    monkeypatch.setattr(Config, "AUTHORIZED_USER_IDS", [1])
    monkeypatch.setattr(Config, "ALLOW_GROUP_CHATS", False)
    rate_limiter._hits.clear()
    bot = _Bot()
    _ask(bot)
    assert isinstance(bot.sent[-1][2], ForceReply)
    prompt_id = bot._next_id

    update = _update(1, "/cancel")
    asyncio.run(_shared.safe_command(menu.cancel_command)(update, SimpleNamespace(bot=bot, args=[])))

    assert 1 not in menu.pending_menu_input
    assert (5, prompt_id) in bot.deleted  # the reply bar goes with it
    text, markup = update.message.replies[-1]
    assert text == "Cancelled."
    assert isinstance(markup, ReplyKeyboardRemove)


def test_cancel_with_nothing_waiting_still_clears_the_keyboard() -> None:
    bot = _Bot()
    update = _update(1, "/cancel")
    asyncio.run(menu.cancel_command(update, SimpleNamespace(bot=bot, args=[])))
    text, markup = update.message.replies[-1]
    assert text == "Nothing was waiting for your reply."
    assert isinstance(markup, ReplyKeyboardRemove)


def test_cancel_also_stops_step_by_step_pickers() -> None:
    _shared.getfile_retrieval_state[1] = {"timestamp": time.time(), "current_path": "C:/"}
    _shared.build_state[1] = {"timestamp": time.time(), "step": "repo"}
    update = _update(1, "/cancel")
    asyncio.run(menu.cancel_command(update, SimpleNamespace(bot=_Bot(), args=[])))
    assert 1 not in _shared.getfile_retrieval_state
    assert 1 not in _shared.build_state
    assert update.message.replies[-1][0] == "Cancelled."


def test_typed_cancel_deletes_the_prompt() -> None:
    bot = _Bot()
    _ask(bot)
    prompt_id = bot._next_id
    update = _update(1, "cancel")
    assert asyncio.run(menu.consume_menu_input(update, SimpleNamespace(bot=bot, args=None))) is True
    assert (5, prompt_id) in bot.deleted
    assert isinstance(update.message.replies[-1][1], ReplyKeyboardRemove)


def test_another_command_or_button_removes_the_prompt(monkeypatch) -> None:
    monkeypatch.setattr(Config, "AUTHORIZED_USER_IDS", [1])
    monkeypatch.setattr(Config, "ALLOW_GROUP_CHATS", False)
    rate_limiter._hits.clear()
    bot = _Bot()
    _ask(bot)
    prompt_id = bot._next_id

    async def button_callback(update, context):
        return None

    update = _update(1, "")
    update.message = None
    update.callback_query = SimpleNamespace(data="menu:r:screen:0")
    asyncio.run(_shared.safe_command(button_callback)(update, SimpleNamespace(bot=bot)))
    assert 1 not in menu.pending_menu_input
    assert (5, prompt_id) in bot.deleted


def test_a_new_question_replaces_the_old_prompt() -> None:
    bot = _Bot()
    _ask(bot)
    first = bot._next_id
    _ask(bot)
    assert (5, first) in bot.deleted
    assert menu._menu_prompts[1] == (5, bot._next_id)


def test_an_expired_question_removes_its_prompt() -> None:
    bot = _Bot()
    _ask(bot)
    prompt_id = bot._next_id
    command, _asked, prefix = menu.pending_menu_input[1]
    menu.pending_menu_input[1] = (command, time.time() - 3600, prefix)
    update = _update(1, "hello")
    assert asyncio.run(menu.consume_menu_input(update, SimpleNamespace(bot=bot, args=None))) is False
    assert (5, prompt_id) in bot.deleted


def test_an_answer_keeps_the_prompt_but_forgets_it(monkeypatch) -> None:
    async def fake_handler(update, context):
        return None

    monkeypatch.setattr(menu, "_handler_for", lambda command: fake_handler)
    monkeypatch.setattr("pocket_desk_agent.rate_limiter.rate_limiter.check", lambda *a: True)

    async def chat_action(**kwargs):
        return None

    bot = _Bot()
    _ask(bot)
    bot.send_chat_action = chat_action
    update = _update(1, "hello world")
    assert asyncio.run(menu.consume_menu_input(update, SimpleNamespace(bot=bot, args=None))) is True
    assert bot.deleted == []  # the user's reply already closed the bar
    assert 1 not in menu._menu_prompts


def test_a_failed_delete_is_not_fatal() -> None:
    class _StubbornBot(_Bot):
        async def delete_message(self, chat_id, message_id):
            raise RuntimeError("message can't be deleted")

    bot = _StubbornBot()
    _ask(bot)
    update = _update(1, "/cancel")
    asyncio.run(menu.cancel_command(update, SimpleNamespace(bot=bot, args=[])))
    assert update.message.replies[-1][0] == "Cancelled."
    assert 1 not in menu._menu_prompts
