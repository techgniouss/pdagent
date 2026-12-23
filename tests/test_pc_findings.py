"""What a test on a real Windows PC found (Dec 23, 2026), so it can't come back."""

from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace

import pytest

from pocket_desk_agent import ai_providers, model_lookup, model_state, setup_check
from pocket_desk_agent import gemini_client as gc
from pocket_desk_agent.config import Config
from pocket_desk_agent.handlers import ai_models, remote
from pocket_desk_agent.handlers._shared import ai_router, gemini_client
from pocket_desk_agent.remote import capture, health, install, tunnel
from tests.test_remote_new_pc import _Bot, _Proc, _spawner
from tests.test_model_lookup import GONE, OK, _gemini_list, _names, _say, bot, gemini  # noqa: F401

# From that PC's list, with the default of the day missing from it.
NVIDIA_LIST = (
    "bigcode/starcoder2-15b", "fastino/gliner2-pii", "google/gemma-3-12b-it", "minimaxai/minimax-m3.1-flash",
    "nvidia/embed-qa-4", "nvidia/llama-3.1-nemotron-safety-guard-8b-v3", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "nvidia/nemotron-3-ultra-550b-a55b", "nvidia/nemotron-3.5-embed-8b",
)
END_OF_LIFE = {"error": (
    'HTTP 410: {"type":"about:blank","title":"Gone","status":410,"detail":"The model \'x\' has reached its end of life '
    'on 2026-10-03T09:00:00Z and is no longer available."}')}


# ── A default that was turned off ─────────────────────────────────────────
@pytest.fixture
def nvidia(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Config, "NVIDIA_API_KEY", "nvapi-test")
    for name in ("NVIDIA_MODEL", "NVIDIA_VISION_MODEL"):  # another test may have left one
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
        monkeypatch.setattr(Config, name, model_state.DEFAULTS[name])
    bot.lists["nvidia"] = _names(*NVIDIA_LIST)
    bot.answers = {model_state.DEFAULTS["NVIDIA_MODEL"]: END_OF_LIFE}
    return bot


def test_a_dead_default_with_none_of_its_kind_left_makes_way_for_the_closest_model(nvidia) -> None:
    nvidia.answers["nvidia/nemotron-3-ultra-550b-a55b"] = OK
    client = ai_router.clients["nvidia"]
    assert _say(client) == OK
    assert Config.NVIDIA_MODEL == "nvidia/nemotron-3-ultra-550b-a55b"
    assert not any(word in name for name in nvidia.asked for word in ("embed", "guard", "gliner", "starcoder"))
    assert "nemotron-3-ultra" in model_lookup.take_notices()[0]
    Config.load()
    assert Config.NVIDIA_MODEL == "nvidia/nemotron-3-ultra-550b-a55b"


def test_the_daily_look_replaces_a_dead_model_before_a_message_needs_it(nvidia) -> None:
    nvidia.answers["google/gemma-3-12b-it"] = OK
    model_lookup.look("nvidia")
    assert (Config.NVIDIA_MODEL, Config.NVIDIA_VISION_MODEL) == ("google/gemma-3-12b-it",) * 2


def test_a_model_that_is_only_missing_from_the_list_stays(nvidia) -> None:
    default = model_state.DEFAULTS["NVIDIA_MODEL"]
    nvidia.answers = {default: OK, "google/gemma-3-12b-it": OK}
    model_lookup.look("nvidia")
    assert Config.NVIDIA_MODEL == default and set(nvidia.asked) == {default}


def test_a_picture_that_meets_a_dead_model_replaces_the_picture_model(nvidia) -> None:
    nvidia.answers["google/gemma-3-12b-it"] = OK
    client = ai_router.clients["nvidia"]
    picture = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:x"}}]}]
    assert client._call_raw({"model": Config.NVIDIA_VISION_MODEL, "messages": picture}) == OK
    assert Config.NVIDIA_VISION_MODEL == "google/gemma-3-12b-it"


def test_a_provider_that_is_busy_is_asked_again_soon(nvidia, monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(model_lookup.time, "monotonic", lambda: now[0])
    busy = {"error": "HTTP 503: content safety screening is temporarily unavailable"}
    for name in NVIDIA_LIST:
        nvidia.answers[name] = busy
    client = ai_router.clients["nvidia"]
    assert _say(client) == END_OF_LIFE
    nvidia.answers["nvidia/nemotron-3-ultra-550b-a55b"] = OK
    assert _say(client) == END_OF_LIFE  # not with every message
    now[0] += 301
    assert _say(client) == OK


@pytest.mark.parametrize("provider, setting, names, best", [
    # Paid for by the message: a stand-in comes from the cheaper ranges only.
    ("openai", "OPENAI_MODEL", ("gpt-7-pro", "gpt-7-sol", "gpt-7-mini", "gpt-7-audio-mini"), "gpt-7-mini"),
    ("anthropic", "ANTHROPIC_MODEL", ("claude-opus-7", "claude-fable-6", "claude-haiku-6"), "claude-haiku-6"),
])
def test_a_stand_in_never_comes_from_the_dear_models(bot, provider, setting, names, best) -> None:  # noqa: F811
    offers = [model_lookup.Offer(name) for name in names]
    found = model_lookup._stand_ins(provider, setting, offers, model_state.DEFAULTS[setting], model_state.read())
    assert found == [best]


def test_a_stand_in_on_openrouter_has_a_fair_price(bot) -> None:  # noqa: F811
    offers = [
        model_lookup.Offer("openrouter/auto", price=-4e-6), model_lookup.Offer("a/dear-flash", price=5e-5),
        model_lookup.Offer("a/unknown-flash"), model_lookup.Offer("a/no-tools-flash", tools=False, price=1e-6),
        model_lookup.Offer("b/cheap-flash", tools=True, pictures=True, price=2e-6),
    ]
    gone = model_state.DEFAULTS["OPENROUTER_MODEL"]
    assert model_lookup._stand_ins("openrouter", "OPENROUTER_MODEL", offers, gone, model_state.read()) == ["b/cheap-flash"]


def test_gemini_finds_a_model_when_even_its_fallbacks_are_gone(gemini, monkeypatch) -> None:  # noqa: F811
    gemini.bot.lists["v1beta/models"] = _gemini_list("gemini-9-flash-lite", "gemini-9-pro", "gemini-embedding-3")
    gemini.replies["gemini-9-flash-lite"] = gemini.good
    data = asyncio.run(_ask_gemini())
    assert data == gemini.good and Config.GEMINI_MODEL == "gemini-9-flash-lite"


async def _ask_gemini():
    return await gemini_client._request_with_model_fallbacks(
        asyncio.get_running_loop(), "apikey", "", "", lambda m: gc._build_wrapped_body("", m, [], "hi"))


# ── Gemini with a Google sign-in ──────────────────────────────────────────
def _answer(code, text):
    return SimpleNamespace(status_code=code, text=text, headers={}, json=lambda: {})


BARE = '{"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED"}}'
TOS = '{"error": {"code": 403, "message": "This service has been disabled", "details": [{"reason": "TOS_VIOLATION"}]}}'


@pytest.fixture
def google(monkeypatch):
    world = SimpleNamespace(asked=[], answer=_answer(429, BARE))
    monkeypatch.setattr(gc.requests, "post", lambda url, **kw: world.asked.append(url) or world.answer)
    monkeypatch.setattr(gc.time, "sleep", lambda secs: None)
    gc._closed_until.clear()
    yield world
    gc._closed_until.clear()


@pytest.mark.parametrize("mode, answer", [
    ("antigravity", _answer(429, BARE)), ("antigravity", _answer(403, TOS)),
    ("gemini-cli", _answer(403, '{"error": {"details": [{"reason": "UNSUPPORTED_CLIENT"}]}}')),
])
def test_a_sign_in_google_does_not_allow_is_named_and_left_alone(google, mode, answer) -> None:
    google.answer = answer
    for _ in range(3):
        data = gemini_client._call_code_assist_raw(mode, "token", {"model": "gemini-2.5-flash"})
        assert data["rate_limited"] and "/aimodel gemini" in data["error"] and "used up" not in data["error"]
    assert len(google.asked) == 1 and "sandbox" not in google.asked[0]
    gc.allow_one_try()  # the Test button
    gemini_client._call_code_assist_raw(mode, "token", {"model": "gemini-2.5-flash"})
    assert len(google.asked) == 2


def test_a_real_limit_is_still_a_limit(google) -> None:
    google.answer = _answer(429, '{"error": {"message": "Quota", "details": [{"retryDelay": "40s"}]}}')
    data = gemini_client._call_code_assist_raw("antigravity", "token-2", {"model": "gemini-2.5-flash"})
    assert "limit is used up" in data["error"]


def test_users_of_the_closed_sign_in_hear_what_to_do_once(monkeypatch) -> None:
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "antigravity")
    monkeypatch.setattr(model_lookup, "_google_sign_in", lambda: ("antigravity", None))
    report = setup_check.Report()
    setup_check._check_gemini(report)
    assert "API key" in report.todo["gemini"]
    assert setup_check.markup({"gemini"}).inline_keyboard[0][0].callback_data == "aim:gemini"
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "apikey")
    report = setup_check.Report()
    setup_check._check_gemini(report)
    assert report.todo == {}


# ── A Gemini key from Telegram ────────────────────────────────────────────
class Chat:
    message_id, chat_id = 42, 9

    def __init__(self):
        self.said, self.markups = [], []

    async def reply_text(self, text, reply_markup=None, **kwargs):
        self.said.append(text)
        self.markups.append(reply_markup)


def _aimodel(monkeypatch, *args):
    chat, deleted, later = Chat(), [], []

    async def delete_message(chat_id, message_id):
        deleted.append(message_id)

    def keep(message, work):
        later.append(work)

    monkeypatch.setattr(ai_models, "reply_later", keep)
    update = SimpleNamespace(message=chat, effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=9))
    context = SimpleNamespace(args=list(args), bot=SimpleNamespace(delete_message=delete_message))

    async def run():
        await ai_models.aimodel_command(update, context)
        return [await work for work in later]

    return chat, deleted, asyncio.run(run())


KEY = "AQ.Ab8RN6-test_key_1234567890"


@pytest.fixture
def signed_in(bot, monkeypatch, tmp_path):  # noqa: F811
    for name in ("GEMINI_AUTH_MODE", "GOOGLE_API_KEY", "GOOGLE_OAUTH_ENABLED"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(Config, "GEMINI_AUTH_MODE", "antigravity")
    monkeypatch.setattr(gemini_client, "_auth_mode", "antigravity")
    monkeypatch.setattr(gemini_client, "_oauth", object())
    monkeypatch.setattr(ai_providers.requests, "get", lambda url, headers, **kw: SimpleNamespace(
        status_code=200 if headers["x-goog-api-key"] == KEY else 400))
    monkeypatch.setattr(gemini_client, "_call_api_raw", lambda mode, *a: (
        {"candidates": [{"content": {"parts": [{"text": "ready"}]}}]} if mode == "apikey" else GONE))
    yield tmp_path
    Config.load()


def test_a_gemini_key_is_saved_tested_and_used_at_once(signed_in, monkeypatch) -> None:
    chat, deleted, tests = _aimodel(monkeypatch, "gemini", KEY)
    assert deleted == [42] and not any(KEY in text for text in chat.said)
    assert Config.GEMINI_AUTH_MODE == "apikey" and Config.GOOGLE_API_KEY == KEY
    assert gemini_client._auth_mode == "apikey"
    assert KEY in (signed_in / "credentials").read_text() and "gemini_auth_mode = apikey" in (signed_in / "config").read_text()
    assert tests[0].startswith("✅ Gemini answers")
    chat, _, _ = _aimodel(monkeypatch, "gemini", "signin")
    assert Config.GEMINI_AUTH_MODE == "antigravity" and "/login" in chat.said[0]
    assert KEY in (signed_in / "credentials").read_text()


@pytest.mark.parametrize("typed", [["AIzaSyWrongButLongEnoughToBeAKey0000000"], ["short"], ["two", "words"]])
def test_a_wrong_gemini_key_is_deleted_from_the_chat_and_not_saved(signed_in, monkeypatch, typed) -> None:
    chat, deleted, _ = _aimodel(monkeypatch, "gemini", *typed)
    assert deleted == [42] and "saved nothing" in chat.said[0]
    assert Config.GEMINI_AUTH_MODE == "antigravity" and not (signed_in / "credentials").exists()


def test_the_gemini_page_leads_to_a_key(signed_in, monkeypatch) -> None:
    chat, _, _ = _aimodel(monkeypatch, "gemini")
    buttons = [button for row in chat.markups[0].inline_keyboard for button in row]
    assert "Paste API key" in chat.said[0] and buttons[0].url == ai_models.GEMINI_KEY_URL
    assert "aim:gemini:key" in [button.callback_data for button in buttons]
    assert ai_models.looks_like_secret(KEY)


# ── A quick link whose address comes online late ──────────────────────────
LINK = "https://some-words-here.weur.trycloudflare.com"  # the longer form that newer cloudflared versions get
NOT_YET, OPEN = health.LinkCheck(health.NO_ADDRESS), health.LinkCheck(health.OK)


@pytest.fixture
def link(monkeypatch):
    """Cloudflare as the check sees it: ``online_at`` seconds is when the address starts."""
    world = SimpleNamespace(now=0.0, online_at=1e9, usual=[], exists=False)

    def sleep(secs):
        world.now += secs

    monkeypatch.setattr(health.time, "monotonic", lambda: world.now)
    monkeypatch.setattr(health, "address_exists", lambda host: world.exists)
    monkeypatch.setattr(health, "probe", lambda url, probe_id: world.usual.append(world.now) or OPEN)
    monkeypatch.setattr(health, "probe_at_cloudflare",
                        lambda host, probe_id: OPEN if world.now >= world.online_at else NOT_YET)
    world.check = lambda: health.check_link(LINK, "mine", sleep=sleep)
    return world


def test_a_link_is_waited_for_without_looking_its_name_up(link) -> None:
    """A look-up before the name exists makes the home router deny it for a minute."""
    link.online_at = 12
    assert link.check().ok and link.usual == [] and 12 <= link.now < 17


def test_remote_itself_waits_only_half_a_minute(link) -> None:
    assert link.check().status == health.NO_ADDRESS and link.now <= 26 and link.usual == []


def test_a_working_link_is_never_held_back(link) -> None:
    link.exists = True
    assert link.check().ok and len(link.usual) == 1


def test_a_pc_that_cannot_ask_cloudflare_directly_asks_its_name_server(link, monkeypatch) -> None:
    monkeypatch.setattr(health, "probe_at_cloudflare", lambda host, probe_id: None)
    assert link.check().status == health.NO_ADDRESS and link.usual == []
    link.exists = None  # not reachable either: the usual way is all there is
    assert link.check().ok and len(link.usual) == 1


@pytest.mark.parametrize("answer, exists", [
    ({"Status": 0, "Answer": [{"data": "104.16.1.1"}]}, True), ({"Status": 3}, False), ({"Status": 2}, None),
])
def test_the_name_server_answer_is_understood(monkeypatch, answer, exists) -> None:
    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: SimpleNamespace(ok=True, json=lambda: answer))
    assert health.address_exists("a.trycloudflare.com") is exists


@pytest.mark.parametrize("code, body, status", [
    (530, "error code: 1016", health.NO_ADDRESS), (530, "error code: 1033", health.NOT_CONNECTED), (502, "", health.NO_VIEWER),
])
def test_cloudflares_own_error_page_is_understood(code, body, status) -> None:
    assert health._judge(code, {}, body, "mine").status == status


@pytest.fixture
def late(monkeypatch):
    """A whole /remote on a PC whose link isn't online yet; ``look`` is what each later look finds."""
    world = SimpleNamespace(bot=_Bot(), procs=[], look=NOT_YET, looks=0)

    async def start_tunnel(port):
        world.procs.append(_Proc([]))
        return world.procs[-1], LINK

    def look(url, probe_id, second_opinion=False):
        world.looks += 1
        return world.look

    monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cf")
    monkeypatch.setattr(install, "pick_working_binary", lambda path: (path, ""))
    monkeypatch.setattr(tunnel, "start_tunnel", start_tunnel)
    monkeypatch.setattr(tunnel, "connection_confirmed", lambda proc: True)
    monkeypatch.setattr(health, "check_link", lambda url, probe_id: NOT_YET)
    monkeypatch.setattr(health, "look", look)
    monkeypatch.setattr(capture, "check_screen", lambda session: "")
    monkeypatch.setattr(remote, "_LINK_LOOK_SECS", 0.01)
    monkeypatch.setattr(remote, "_WATCHDOG_INTERVAL_SECS", 0.01)
    monkeypatch.setattr(Config, "REMOTE_TUNNEL", "quick")

    def run(scenario):
        async def whole():
            try:
                return await scenario(world)
            finally:
                await remote.teardown_all_sessions()

        return asyncio.run(whole())

    world.run = run
    return world


async def _until(condition) -> None:
    # By the clock: on Windows a very short sleep can end at once.
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end, "it never happened"
        await asyncio.sleep(0.02)


def _callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def test_a_late_link_stays_open_and_is_sent_when_it_works(late) -> None:
    async def scenario(world):
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert ok and "isn't online yet" in text and "trycloudflare" not in text
        session = remote.get_for_user(7)
        assert _callbacks(remote.session_markup(7)) == ["rmt:status", "rmt:stop", "rmt:ts", "rmt:setup"]
        assert remote.status_text(7).startswith("⏳") and remote.sanitized_status(7)["link_online"] is False
        # Long past every limit of a session: the wait doesn't use them up.
        session.started_at = session.last_input_at = 0
        session.waiting_since -= 600
        await _until(lambda: world.looks > 5)
        assert not session.torn_down and world.bot.sent == []
        # Asked again: the same tunnel goes on, because a new one starts the wait over.
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert ok and "10 minutes so far" in text and len(world.procs) == 1
        send, failed = world.bot.send_message, []

        async def offline_once(**kwargs):
            if not failed:
                failed.append(1)
                raise ConnectionError("no network")
            await send(**kwargs)

        world.bot.send_message = offline_once
        world.look = OPEN
        await _until(lambda: world.bot.sent)
        text, markup = world.bot.sent[0]
        assert text.startswith("✅ Your link is online") and f"{LINK}?t={session.unused_link_tokens[-3]}" in text
        assert "rmt:new" in _callbacks(markup) and session.base_url == LINK
        await asyncio.sleep(0.05)
        assert not session.torn_down and session.age_seconds() < 60  # its limits start now
        assert len(world.bot.sent) == 1 and session.link_task.done()

    late.run(scenario)


def test_a_late_link_can_be_stopped_or_swapped_for_tailscale(late, monkeypatch) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        task = remote.get_for_user(7).link_task
        await remote.stop_remote_session(7)
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()
        assert world.procs[0].returncode is not None and remote.get_for_user(7) is None

        await remote.start_remote_session(7, 7, world.bot)
        monkeypatch.setattr(Config, "REMOTE_TUNNEL", "tailscale")
        monkeypatch.setattr(tunnel, "resolve_tailscale", lambda: "ts")
        ok, text = await remote.start_remote_session(7, 7, world.bot)
        assert ok and "Remote desktop ready" in text and world.procs[1].returncode is not None
        assert world.bot.sent == []

    late.run(scenario)


def test_a_link_that_never_comes_ends_with_a_reason(late, monkeypatch) -> None:
    monkeypatch.setattr(remote, "_LINK_WAIT_SECS", 0.1)

    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        await _until(lambda: world.bot.sent)
        assert "never came online" in world.bot.sent[0][0] and _callbacks(world.bot.sent[0][1]) == ["rmt:ts"]
        assert remote.get_for_user(7) is None and world.procs[0].returncode is not None

    late.run(scenario)


def test_a_real_fault_while_waiting_is_named_and_a_short_one_is_not(late, monkeypatch) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        world.look = health.LinkCheck(health.NO_VIEWER)
        await _until(lambda: world.looks > 5)
        assert world.bot.sent == []
        monkeypatch.setattr(remote, "_LINK_FAULT_SECS", 0.05)
        await _until(lambda: world.bot.sent)
        assert "couldn't open the viewer" in world.bot.sent[0][0] and remote.get_for_user(7) is None

    late.run(scenario)


def test_the_user_hears_when_the_tunnel_stops_during_the_wait(late) -> None:
    async def scenario(world):
        await remote.start_remote_session(7, 7, world.bot)
        world.procs[0].returncode = 1
        await _until(lambda: world.bot.sent)
        assert "send /remote for a new link" in world.bot.sent[0][0] and remote.get_for_user(7) is None

    late.run(scenario)


@pytest.mark.parametrize("url", ["https://some-words-here.trycloudflare.com", LINK])
def test_both_forms_of_a_quick_link_are_read(monkeypatch, url) -> None:
    started = _spawner(monkeypatch, [([f"INF |  {url}   |", "INF Registered tunnel connection connIndex=0"],)])

    async def scenario():
        proc, found = await tunnel.start_quick_tunnel(1)
        assert found == url and tunnel.connection_confirmed(proc)
        await tunnel.stop_tunnel(proc)

    asyncio.run(scenario())
    assert len(started) == 1
    assert tunnel._extract_tunnel_url("Post https://api.trycloudflare.com/tunnel failed") is None


def test_too_many_links_is_not_asked_again_at_once_and_says_what_to_do(monkeypatch) -> None:
    started = _spawner(monkeypatch, [(["ERR failed to request quick Tunnel: status 429: [10000] error"], False)])
    with pytest.raises(RuntimeError) as told:
        asyncio.run(tunnel.start_quick_tunnel(1))
    assert len(started) == 1 and "an hour or more" in str(told.value) and "/remote setup" in str(told.value)


# ── The first setup on the PC ─────────────────────────────────────────────
def test_the_wizard_recommends_what_works() -> None:
    import inspect

    from pocket_desk_agent import configure

    for wizard in (configure._run_full_wizard, configure._update_gemini_auth):
        source = inspect.getsource(wizard)
        assert re.search(r"1\) Gemini API key +\(recommended", source)
        assert re.search(r'choice == "1":\n +gemini_auth_mode = "apikey"', source)


# ── Claude's window, and reading long chats ───────────────────────────────
@pytest.fixture
def windows(monkeypatch):
    """Open windows as {title: program}; returns the title find_claude_window picks."""
    from pocket_desk_agent.handlers import claude

    def pick(open_windows):
        shown = [SimpleNamespace(title=title, program=program, isMinimized=False, isActive=True)
                 for title, program in open_windows]
        monkeypatch.setattr(claude, "PYWINAUTO_AVAILABLE", True)
        monkeypatch.setattr(claude, "_load_win_deps", lambda: None)
        monkeypatch.setattr(claude, "gw", SimpleNamespace(
            getAllTitles=lambda: [w.title for w in shown],
            getWindowsWithTitle=lambda title: [w for w in shown if title in w.title]), raising=False)
        monkeypatch.setattr(claude, "window_program", lambda w: w.program)
        monkeypatch.setattr(claude, "window_is_from", lambda w, *names: not w.program or w.program in names)
        found = claude.find_claude_window()
        return found and found.title

    return pick


@pytest.mark.parametrize("title", [
    "As of now all browser provides the approval prompt... — Claude",  # as on that PC
    "Fix my PowerShell script - Claude", "Claude in Google Chrome – Claude",
])
def test_claude_is_found_with_a_chat_open(windows, title) -> None:
    assert windows([("Inbox", "outlook"), (title, "claude")]) == title


@pytest.mark.parametrize("title, program", [
    ("My chat — Claude", "firefox"), ("My chat - Claude", "chrome"), ("Letter to Claude", "claude"),
    ("Notes - Claude", "notepad"), ("My chat — Claude", ""), ("My chat - Claude - Google Chrome", "chrome"),
])
def test_a_page_or_a_file_that_only_mentions_claude_is_not_the_app(windows, title, program) -> None:
    assert windows([(title, program)]) is None


def test_the_app_is_found_behind_a_window_that_only_looks_like_it(windows) -> None:
    assert windows([("Claude notes", "notepad"), ("My chat — Claude", "firefox"), ("My chat — Claude", "claude")]) == (
        "My chat — Claude")


@pytest.mark.parametrize("other", [("Claude", "msedge"), ("Claude - Fix bug", "chrome"), ("Claude notes", "")])
def test_the_app_comes_before_the_website(windows, other) -> None:
    assert windows([other, ("My chat — Claude", "claude")]) == "My chat — Claude"
    assert windows([other]) == other[0]  # the website alone still works


def test_a_console_that_runs_claude_is_not_the_app(windows, monkeypatch) -> None:
    from pocket_desk_agent.handlers import claude

    monkeypatch.setattr(claude, "is_console_window", lambda w: w.title.startswith("Console"))
    assert windows([("Console — Claude", "claude")]) is None
    assert windows([("Console — Claude", "claude"), ("My chat — Claude", "claude")]) == "My chat — Claude"


def _answers(monkeypatch, *envelopes):
    from pocket_desk_agent import agent_desktop

    asked, left = [], list(envelopes)

    def run(args, *, timeout=20, headed=False):
        asked.append((args, timeout))
        return left.pop(0) if len(left) > 1 else left[0]

    monkeypatch.setattr(agent_desktop, "run", run)
    return asked


def test_a_search_gets_the_time_a_long_chat_needs(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop

    asked = _answers(monkeypatch, {"ok": True, "data": {"matches": []}})
    agent_desktop.find_elements("Claude", role="button")
    args, timeout = asked[0]
    given = int(args[args.index("--timeout-ms") + 1]) / 1000
    assert given == 15 and timeout > given  # the program ends its search first, and says so


def test_an_older_agent_desktop_without_the_time_limit_still_works(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop

    asked = _answers(monkeypatch, {"ok": False, "error": {"code": "INVALID_ARGS"}},
                     {"ok": True, "data": {"matches": [{"role": "statictext", "name": "Hi"}]}})
    assert agent_desktop.read_texts("Claude") == ["Hi"] and "--timeout-ms" not in asked[1][0]


def _typed(monkeypatch, code):
    from pocket_desk_agent import agent_desktop

    asked = _answers(monkeypatch, {"ok": False, "error": {"code": code}} if code else {"ok": True, "data": {}})
    monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
    return agent_desktop, asked


def test_clicking_and_typing_get_that_time_too(monkeypatch) -> None:
    """agent-desktop reads the window again before it acts."""
    agent_desktop, asked = _typed(monkeypatch, "")
    assert agent_desktop.click("@s:e1")[0] and agent_desktop.type_text("@s:e1", "x" * 1000)[0]
    allowed = [int(args[args.index("--timeout-ms") + 1]) for args, _ in asked]
    assert allowed == [15_000, 45_000] and all(limit * 1000 > ms for (_, limit), ms in zip(asked, allowed))


@pytest.mark.parametrize("code, said", [("TIMEOUT", "took too long to read"), ("APP_NOT_FOUND", "Check that it's open")])
def test_appread_says_why_there_is_no_text(monkeypatch, code, said) -> None:
    from pocket_desk_agent.handlers import desktop_apps

    _typed(monkeypatch, code)
    chat = Chat()
    asyncio.run(desktop_apps.appread_command(SimpleNamespace(message=chat), SimpleNamespace(args=["Claude"])))
    assert said in chat.said[0]


def test_the_message_box_is_found_in_one_look(monkeypatch) -> None:
    from pocket_desk_agent.integrations import app_chat

    spec = app_chat.resolve("codex")
    asked = _answers(monkeypatch, {"ok": True, "data": {"matches": [
        {"role": "textfield", "name": name, "ref": f"@s:e{i}"}
        for i, name in enumerate(["Search", spec.box_names[-1], "Other"])]}})
    assert app_chat.find_chat_box(spec).ref == "@s:e1" and len(asked) == 1


class _Watched:
    """A window with an Allow prompt; ``fail`` makes agent-desktop unable to read it."""

    def __init__(self, monkeypatch):
        from pocket_desk_agent import agent_desktop
        from pocket_desk_agent.handlers import scheduling

        self.fail, self.text, self.clicked, self.sent, self.edits = "", "Run npm test?", [], [], []
        self.after_find = lambda: None
        monkeypatch.setattr(agent_desktop, "is_available", lambda: True)
        monkeypatch.setattr(agent_desktop, "run", self.run)
        monkeypatch.setattr(scheduling, "_asked_permission_prompts", {})
        self.look = lambda: scheduling._permission_ask_via_telegram(
            SimpleNamespace(id="t", user_id=1), self, "claude", ["Allow"])

    def run(self, args, **kw):
        if self.fail:
            return {"ok": False, "error": {"code": self.fail}}
        if args[0] == "click":
            self.clicked.append(args[1])
            return {"ok": True}
        if "statictext" in args:
            return {"ok": True, "data": {"matches": [{"role": "statictext", "name": self.text}]}}
        self.after_find()
        return {"ok": True, "data": {"matches": [
            {"role": "button", "name": "Allow", "ref": "@s:e1"}, {"role": "button", "name": "Deny", "ref": "@s:e2"}]}}

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=len(self.sent))

    async def edit_message_text(self, **kw):
        self.edits.append(kw["text"])

    async def tap(self):
        from pocket_desk_agent import async_utils
        from pocket_desk_agent.integrations import approvals

        data = self.sent[-1]["reply_markup"].inline_keyboard[0][0].callback_data
        update = SimpleNamespace(callback_query=SimpleNamespace(data=data), effective_user=SimpleNamespace(id=1))
        await approvals.handle_approval_callback(update, SimpleNamespace(bot=self))
        await asyncio.gather(*async_utils._background_tasks)


def test_a_prompt_stays_open_while_the_window_cannot_be_read(monkeypatch) -> None:
    async def go():
        window = _Watched(monkeypatch)
        await window.look()
        window.fail = "TIMEOUT"
        await window.look()
        await asyncio.sleep(0)
        assert not window.edits, "not seen is not closed"
        window.fail = ""
        await window.look()
        assert len(window.sent) == 1, "the same prompt isn't asked twice"
        await window.tap()
        assert window.clicked == ["@s:e1"]

    asyncio.run(go())


def test_a_tap_that_could_not_be_carried_out_can_be_asked_again(monkeypatch) -> None:
    async def go():
        window = _Watched(monkeypatch)
        await window.look()
        window.fail = "TIMEOUT"
        await window.tap()
        assert not window.clicked and "nothing was clicked" in window.edits[-1]
        window.fail = ""
        await window.look()
        assert len(window.sent) == 2

    asyncio.run(go())


def test_a_prompt_that_changes_while_the_button_is_looked_up_is_not_clicked(monkeypatch) -> None:
    async def go():
        window = _Watched(monkeypatch)
        await window.look()
        window.after_find = lambda: setattr(window, "text", "Delete everything?")
        await window.tap()
        assert not window.clicked and "has changed" in window.edits[-1]

    asyncio.run(go())


def test_too_many_buttons_for_one_answer_are_looked_up_by_name(monkeypatch) -> None:
    from pocket_desk_agent.handlers import scheduling

    asked = _answers(monkeypatch, {"ok": False, "error": {"code": "TREE_TOO_LARGE"}},
                     {"ok": True, "data": {"matches": [{"role": "button", "name": "Allow", "ref": "@s:e1"}]}},
                     {"ok": True, "data": {"matches": []}})
    approve, decline = scheduling._find_permission_buttons("claude", ["Allow"])
    assert [b.ref for b in approve] == ["@s:e1"] and not decline and "--name" in asked[1][0]


def test_a_window_that_cannot_be_read_for_a_moment_keeps_the_reply(monkeypatch) -> None:
    from pocket_desk_agent import agent_desktop
    from pocket_desk_agent.integrations import app_chat

    reads, now, shown = ["q\nHalf", "", "", "q\nHalf an answer"], [0.0], []
    monkeypatch.setattr(agent_desktop, "last_text", lambda app, **kw: reads.pop(0) if len(reads) > 1 else reads[0])

    async def sleep(secs):
        now[0] += secs

    async def on_text(text):
        shown.append(text)

    async def no_prompts():
        return False

    reply = asyncio.run(app_chat.follow_reply(
        app_chat.any_app("Claude"), "q", on_text=on_text, check_prompts=no_prompts, sleep=sleep, clock=lambda: now[0],
        quiet_secs=app_chat.POLL_SECS * 1.5))
    assert reply == ("Half an answer", "completed") and shown == ["Half", "Half an answer"]
