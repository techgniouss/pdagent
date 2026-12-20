"""Freefall, localdive and numbered screen labels."""
import asyncio
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

from pocket_desk_agent import screen_labels
from pocket_desk_agent.ai_history import gemini_history_to_openai
from pocket_desk_agent.config import Config
from pocket_desk_agent.integrations import screen_agents as sa


# ── Numbered labels ─────────────────────────────────────────────────────
def test_controls_come_first_and_words_inside_them_are_not_labelled_twice() -> None:
    uia = [("Button", "Save", (100, 100, 80, 30))]
    ocr = [("Text", "Save", (110, 105, 40, 20)), ("Text", "Cancel", (300, 100, 50, 20))]
    targets = screen_labels.build_targets(uia, ocr)
    assert [(t.number, t.kind, t.name) for t in targets] == [(1, "Button", "Save"), (2, "Text", "Cancel")]
    assert targets[0].center == (140, 115)
    assert "1: Button 'Save'" in screen_labels.describe(targets)


def test_labels_are_drawn_on_the_screenshot() -> None:
    image = Image.new("RGB", (400, 300), "white")
    targets = screen_labels.build_targets([("Button", "OK", (50, 50, 60, 30))], [])
    labeled = screen_labels.draw(image, targets)
    assert labeled.size == (400, 300) and labeled.getpixel((50, 60)) != (255, 255, 255)


def test_click_label_uses_fresh_labels_only(monkeypatch) -> None:
    targets = screen_labels.build_targets([("Button", "OK", (10, 10, 20, 20))], [])
    screen_labels.remember(5, targets)
    target, problem = screen_labels.target_for(5, 1)
    assert target is not None and not problem
    assert screen_labels.target_for(5, 9)[0] is None
    monkeypatch.setattr(screen_labels.time, "time", lambda: 10 ** 12)
    assert "2 minutes old" in screen_labels.target_for(5, 1)[1]


def test_the_ai_can_click_by_number(monkeypatch) -> None:
    from pocket_desk_agent import gemini_actions
    from pocket_desk_agent.ai_tool_loop import ALLOWED_TOOLS, normalize_tool_call

    assert {"capture_labeled_screenshot", "click_label"} <= ALLOWED_TOOLS
    assert normalize_tool_call("click_number", {"number": "3"}) == ("click_label", {"label": 3, "action": "click"})
    screen_labels.remember(7, screen_labels.build_targets([("Button", "Send", (100, 200, 40, 20))], []))
    clicked = {}

    async def fake_mouse(action, text="", x=None, y=None, **kw):
        clicked.update(action=action, x=x, y=y)
        return gemini_actions.GeminiToolResult(True, "Left-clicked.")

    monkeypatch.setattr(gemini_actions, "_direct_mouse_action", fake_mouse)
    result = asyncio.run(gemini_actions.dispatch_gemini_tool(
        user_id=7, func_name="click_label", args={"label": 1, "action": "click"}, file_manager=None, tool_runtime={},
    ))
    assert result.success and clicked == {"action": "click", "x": 120, "y": 210}


def test_tool_screenshots_reach_openai_style_models_as_a_picture() -> None:
    history = [
        {"role": "user", "parts": [{"text": "click save"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "capture_labeled_screenshot", "args": {}}}]},
        {"role": "user", "parts": [
            {"functionResponse": {"name": "capture_labeled_screenshot", "response": {"result": "1: Button 'Save'"}}},
            {"inlineData": {"mimeType": "image/jpeg", "data": "QUJD"}},
        ]},
    ]
    with_images = gemini_history_to_openai(history, "sys", tool_images=True)
    assert with_images[-2]["role"] == "tool"
    assert with_images[-1]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"
    assert gemini_history_to_openai(history, "sys")[-1]["role"] == "tool"  # unchanged by default


def test_a_model_that_refuses_pictures_gets_text_only(monkeypatch) -> None:
    from pocket_desk_agent import nvidia_client

    calls = []

    def fake_call(self, payload):
        has_image = any(isinstance(m.get("content"), list) for m in payload["messages"])
        calls.append(has_image)
        if has_image:
            return {"error": "HTTP 400: image input not supported"}
        return {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(nvidia_client.LocalModelClient, "_call_raw", fake_call)
    monkeypatch.setattr(Config, "LOCAL_AI_MODEL", "qwen3:8b")
    history = [
        {"role": "user", "parts": [{"text": "x"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "capture_screenshot", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "capture_screenshot", "response": {}}},
                                   {"inlineData": {"mimeType": "image/jpeg", "data": "QQ=="}}]},
    ]
    fm = SimpleNamespace(get_current_dir=lambda uid: "/")
    client = nvidia_client.LocalModelClient()
    result = asyncio.run(client.send_message(1, "go on", fm, history=history))
    assert result.text == "done" and calls == [True, False]
    assert "qwen3:8b" in client._text_only_models


# ── Freefall's model from the bot's settings ────────────────────────────
def test_freefall_uses_the_first_ai_freefall_can_use(monkeypatch) -> None:
    monkeypatch.delenv("FREEFALL_PROVIDER", raising=False)
    monkeypatch.setattr(Config, "AI_PROVIDER_ORDER", ["gemini", "local", "anthropic"])
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "antigravity")  # a Google sign-in Freefall can't use
    monkeypatch.setattr(Config, "LOCAL_AI_MODEL", "qwen3.8:27b")
    monkeypatch.setattr(Config, "LOCAL_AI_BASE_URL", "http://localhost:11434/v1")
    assert sa.freefall_provider()[:2] == ("ollama:qwen3.8:27b", {})
    monkeypatch.setattr(Config, "LOCAL_AI_MODEL", "")
    monkeypatch.setattr(Config, "ANTHROPIC_API_KEY", "sk-ant-x")
    monkeypatch.setattr(Config, "ANTHROPIC_MODEL", "claude-sonnet-4-5")
    provider, env, _ = sa.freefall_provider()
    assert provider == "anthropic:claude-sonnet-4-5" and env == {"ANTHROPIC_API_KEY": "sk-ant-x"}
    monkeypatch.setenv("FREEFALL_PROVIDER", "chatgpt:")
    assert sa.freefall_provider()[:2] == ("chatgpt:", {})


def test_runs_never_skip_the_programs_own_questions(monkeypatch) -> None:
    monkeypatch.setattr(sa.FREEFALL, "executable", lambda: "/bin/freefall")
    monkeypatch.setattr(sa.LOCALDIVE, "executable", lambda: "/bin/localdive")
    monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:qwen")
    argv, _, _ = sa.build_argv(sa.FREEFALL, "--yolo open notepad", preview=True)
    assert argv == ["/bin/freefall", "run", "--dry-run", "--text=yolo open notepad", "--provider=ollama:qwen"]
    argv, _, _ = sa.build_argv(sa.LOCALDIVE, "open notepad", preview=False)
    assert argv == ["/bin/localdive", "do", "open notepad"]
    assert not ({"--yolo", "--allow-risky", "--yes"} & set(argv))


def test_questions_at_the_end_of_the_output_are_spotted() -> None:
    assert sa.waiting_question("Planning…\nSend the email to Sam? [y/N] ") == "Send the email to Sam? [y/N]"
    assert sa.waiting_question("Delete 3 files (yes/no):")
    assert sa.waiting_question("Clicked Save.\n") is None


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the stand-in program")
def test_a_question_comes_to_telegram_and_the_answer_is_typed_back(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "localdive"
    fake.write_text('#!/bin/sh\necho "About to delete report.txt"\nprintf "Continue? [y/N] "\nread a\n'
                    '[ "$a" = "n" ] && echo "Skipped." || echo "Deleted."\n')
    fake.chmod(0o755)
    monkeypatch.setattr(sa.LOCALDIVE, "executable", lambda: str(fake))
    asked = []

    async def ask(question):
        asked.append(question)
        return False  # Decline

    out = asyncio.run(sa.run(sa.LOCALDIVE, "tidy the desktop", False, ask))
    assert asked == ["Continue? [y/N]"] and "Skipped." in out


def test_localdive_profile_follows_the_pcs_hardware(tmp_path) -> None:
    assert sa.recommended_profile(24, 32) == "max"
    assert sa.recommended_profile(8, 32) == "balanced"
    assert sa.recommended_profile(0, 8) == "tiny"
    path = tmp_path / "config.toml"
    path.write_text('dry_run = false\n\n[brain]\nbase_url = "http://localhost:11434/v1"\n')
    sa.set_profile_in(str(path), "max")
    text = path.read_text()
    assert text.startswith('profile = "max"') and '[brain]' in text
    sa.set_profile_in(str(path), "balanced")
    assert path.read_text().count("profile =") == 1 and 'profile = "balanced"' in path.read_text()
    with pytest.raises(ValueError):
        sa.set_profile_in(str(path), "huge")


def test_both_are_in_the_agents_menu() -> None:
    from pocket_desk_agent.handlers import menu

    commands = {item.command for area in menu.AREAS for item in area.items}
    assert {"freefall", "localdive"} <= commands
