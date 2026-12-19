"""Button menu: every button maps to a real command and fits Telegram's limits."""
import asyncio
from types import SimpleNamespace

from pocket_desk_agent.command_map import COMMAND_REGISTRY
from pocket_desk_agent.handlers import menu


def test_every_menu_button_points_at_a_registered_command() -> None:
    registered = {name for name, _handler, _desc in COMMAND_REGISTRY}
    for area in menu.AREAS:
        for item in area.items:
            assert item.command in registered, item.command


def test_callback_data_fits_telegrams_64_byte_limit() -> None:
    markups = [menu.main_menu_markup(), *(menu.area_markup(area) for area in menu.AREAS)]
    for markup in markups:
        for row in markup.inline_keyboard:
            for button in row:
                assert len(button.callback_data.encode()) <= 64


class _Msg:
    def __init__(self, text=""):
        self.text = text
        self.chat = SimpleNamespace(id=5)
        self.chat_id = 5
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


def test_menu_input_runs_the_command_with_the_typed_args(monkeypatch) -> None:
    seen = {}

    async def fake_handler(update, context):
        seen["args"] = list(context.args)
        seen["text"] = update.message.text

    monkeypatch.setattr(menu, "_handler_for", lambda command: fake_handler)
    monkeypatch.setattr("pocket_desk_agent.rate_limiter.rate_limiter.check", lambda *a: True)

    async def chat_action(**kwargs):
        return None

    context = SimpleNamespace(args=None, bot=SimpleNamespace(send_chat_action=chat_action))
    user = SimpleNamespace(id=1)
    menu.pending_menu_input[1] = ("hotkey", __import__("time").time())
    update = SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=5), message=_Msg("ctrl+c"))
    assert asyncio.run(menu.consume_menu_input(update, context)) is True
    assert seen == {"args": ["ctrl+c"], "text": "/hotkey ctrl+c"}
    assert context.args is None  # restored


def test_cancel_and_other_commands_drop_the_prompt() -> None:
    user = SimpleNamespace(id=2)
    context = SimpleNamespace(args=None)
    menu.pending_menu_input[2] = ("cd", __import__("time").time())
    update = SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=5), message=_Msg("/cancel"))
    assert asyncio.run(menu.consume_menu_input(update, context)) is True
    assert 2 not in menu.pending_menu_input
