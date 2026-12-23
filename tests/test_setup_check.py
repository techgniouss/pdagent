"""The check at each start that brings a PC set up with an older version up to date."""

import asyncio
import configparser

import pytest

from pocket_desk_agent import config as config_module
from pocket_desk_agent import agent_desktop_install, configure, setup_check, startup_manager, update_install
from pocket_desk_agent.config import Config
from pocket_desk_agent.remote import install, tunnel


@pytest.fixture(autouse=True)
def _own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_check, "app_path", lambda name: tmp_path / name)
    monkeypatch.setattr(configure, "app_path", lambda name: tmp_path / name)
    monkeypatch.setattr(setup_check, "missing_requirements", lambda: [])
    monkeypatch.setattr(config_module, "REPLACED_MODELS", {})
    monkeypatch.setattr(Config, "APPROVED_DIRECTORIES", [tmp_path])
    # The PC running the tests must not decide the result; tests that need Windows say so.
    monkeypatch.setattr(setup_check.platform, "system", lambda: "Linux")
    monkeypatch.setattr(startup_manager.StartupManager, "is_supported", lambda self: False)
    monkeypatch.setattr(agent_desktop_install, "is_offered", lambda: False)
    return tmp_path


def _windows(monkeypatch, mode="quick"):
    monkeypatch.setattr(setup_check.platform, "system", lambda: "Windows")
    monkeypatch.setattr(startup_manager.StartupManager, "is_supported", lambda self: False)
    monkeypatch.setattr(Config, "REMOTE_ENABLED", True)
    monkeypatch.setattr(Config, "REMOTE_TUNNEL", mode)


def test_a_complete_setup_says_nothing_and_changes_nothing(_own_folder) -> None:
    assert setup_check.check_at_start("9.0") == ("", set())
    assert [p.name for p in _own_folder.iterdir()] == ["setup_check.json"]


def test_missing_packages_are_installed_once_for_each_version(monkeypatch) -> None:
    missing, installs = [["mss>=9.0.1"]], []
    monkeypatch.setattr(setup_check, "missing_requirements", lambda: list(missing[0]))
    monkeypatch.setattr(update_install, "install_requirements", lambda items: (installs.append(items), (False, "no network"))[1])

    text, _ = setup_check.check_at_start("9.0")
    assert "Needs you" in text and "mss" in text and "pip install -U pocket-desk-agent" in text
    assert setup_check.check_at_start("9.0") == ("", set())  # told once, and pip isn't run at every start
    assert len(installs) == 1

    def works(items):
        installs.append(items)
        missing[0] = []
        return True, ""

    monkeypatch.setattr(update_install, "install_requirements", works)
    text, _ = setup_check.check_at_start("9.1")
    assert "Fixed" in text and "mss" in text and "Needs you" not in text
    assert setup_check.check_at_start("9.1") == ("", set())


def test_missing_requirements_reads_this_versions_own_list(monkeypatch) -> None:
    from importlib import metadata

    monkeypatch.undo()
    wanted = [
        "requests>=1.0", "pillow>=999", "not-a-real-package-x>=2; python_version >= '3'",
        "also-not-real; sys_platform == 'nowhere'", "not-real-extra; extra == 'remote'",
    ]
    monkeypatch.setattr(metadata, "requires", lambda name: wanted)
    assert setup_check.missing_requirements() == ["pillow>=999", "not-a-real-package-x>=2"]


def test_a_model_its_provider_turned_off_is_replaced_in_the_saved_settings(_own_folder, monkeypatch) -> None:
    path = _own_folder / "config"
    path.write_text(
        "[bot]\nanthropic_model = claude-sonnet-4-5\nopenai_model = my-own-choice\nsystem_prompt = keep 100% of this\n"
        "[remote]\ntunnel = cloudflare\n", encoding="utf-8",
    )
    monkeypatch.setitem(config_module.REPLACED_MODELS, "ANTHROPIC_MODEL", ("claude-sonnet-4-5", "claude-sonnet-5-6"))
    monkeypatch.setitem(config_module.REPLACED_MODELS, "OPENAI_MODEL", ("from-the-shell", "gpt-6-luna"))

    text, _ = setup_check.check_at_start("9.0")

    saved = configparser.ConfigParser(interpolation=None)
    saved.read(path, encoding="utf-8")
    assert saved["bot"]["anthropic_model"] == "claude-sonnet-5-6"
    assert saved["bot"]["openai_model"] == "my-own-choice"
    assert saved["bot"]["system_prompt"] == "keep 100% of this" and saved["remote"]["tunnel"] == "cloudflare"
    assert "claude-sonnet-4-5" in text and "/aimodel claude" in text and "OpenAI" not in text
    assert setup_check.check_at_start("9.0")[0] == ""


def test_retired_models_are_swapped_only_from_their_last_day(monkeypatch) -> None:
    table = {"old": ("new", "2999-01-01"), "gone": ("new", "2020-01-01"), "plain": "new"}
    swap = config_module._migrate_retired_model
    assert swap("old", table, "X") == "old" and "X" not in config_module.REPLACED_MODELS
    assert swap("gone", table, "X") == "new" and config_module.REPLACED_MODELS["X"] == ("gone", "new")
    assert swap("plain", table, "X") == "new"
    assert swap("other", table, "X") == "other" and "X" not in config_module.REPLACED_MODELS


def test_missing_cloudflared_is_offered_once_and_again_if_it_goes_away(monkeypatch) -> None:
    _windows(monkeypatch)
    there = [False]

    def resolve():
        if there[0]:
            return "cf.exe"
        raise tunnel.CloudflaredMissingError("missing")

    monkeypatch.setattr(tunnel, "resolve_binary", resolve)
    monkeypatch.setattr(install, "pick_working_binary", lambda path: (path, ""))
    text, remote = setup_check.check_at_start("9.0")
    assert remote and "cloudflared" in text
    assert setup_check.check_at_start("9.1") == ("", set())
    there[0] = True
    assert setup_check.check_at_start("9.1") == ("", set())
    there[0] = False
    assert setup_check.check_at_start("9.1")[1] == {"remote"}


def test_a_cloudflared_that_does_not_start_is_named_with_its_reason(monkeypatch) -> None:
    _windows(monkeypatch)
    monkeypatch.setattr(tunnel, "resolve_binary", lambda: "cf.exe")
    monkeypatch.setattr(install, "pick_working_binary", lambda path: (None, "Windows Security blocked it"))
    text, remote = setup_check.check_at_start("9.0")
    assert remote and "Windows Security blocked it" in text


@pytest.mark.parametrize("mode, words", [("cloudflare", "token or address"), ("tailscale", "Tailscale isn't installed")])
def test_the_users_own_tunnel_is_never_changed_only_explained(monkeypatch, mode, words) -> None:
    _windows(monkeypatch, mode)
    monkeypatch.setattr(Config, "CLOUDFLARE_TUNNEL_TOKEN", "")

    def missing():
        raise tunnel.TailscaleMissingError("Tailscale isn't installed on this PC.")

    monkeypatch.setattr(tunnel, "resolve_tailscale", missing)
    text, remote = setup_check.check_at_start("9.0")
    assert words in text and remote == {"remote_settings"} and Config.REMOTE_TUNNEL == mode


def test_folders_that_are_all_gone_are_reported(_own_folder, monkeypatch) -> None:
    monkeypatch.setattr(Config, "APPROVED_DIRECTORIES", [_own_folder / "gone"])
    assert "/approvedirs" in setup_check.check_at_start("9.0")[0]
    monkeypatch.setattr(Config, "APPROVED_DIRECTORIES", [_own_folder / "gone", _own_folder])
    assert setup_check.check("9.0").todo == {}


def test_one_failing_check_does_not_stop_the_others(_own_folder, monkeypatch) -> None:
    def broken(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(setup_check, "_check_packages", broken)
    monkeypatch.setattr(Config, "APPROVED_DIRECTORIES", [_own_folder / "gone"])
    assert "folders" in setup_check.check("9.0").todo


def test_the_user_is_told_in_telegram_with_a_button(monkeypatch) -> None:
    monkeypatch.setattr(setup_check, "check_at_start", lambda version: ("something", {"remote"}))
    sent = []

    class Bot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)

    asyncio.run(setup_check.check_and_tell(Bot(), [1, 2], "9.0"))
    assert [m["chat_id"] for m in sent] == [1, 2]
    assert sent[0]["reply_markup"].inline_keyboard[0][0].callback_data == "rmt:start"


# ── The startup task ────────────────────────────────────────────────────
class _Result:
    def __init__(self, code=0, out=""):
        self.returncode, self.stdout, self.stderr = code, out, ""


def _task(monkeypatch, tmp_path, *, command, enabled=True, delay="PT30S"):
    monkeypatch.setattr(startup_manager.shutil, "which", lambda name: name)
    monkeypatch.setattr(startup_manager.StartupManager, "_get_current_user", lambda self: "PC\\me")
    python = tmp_path / "python.exe"
    python.write_text("")
    created = []

    def run(args):
        if "/Query" in args:
            if created:
                return _Result(out=created[-1])
            text = startup_manager.StartupManager(
                platform_name="win32", python_executable=command, home_dir=tmp_path,
            )._build_task_xml().replace("PT30S", delay)
            if not enabled:
                text = text.replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>")
            return _Result(out=text.split("?>", 1)[1])
        created.append(open(args[args.index("/XML") + 1], encoding="utf-16").read().split("?>", 1)[1])
        return _Result()

    manager = startup_manager.StartupManager(
        runner=run, platform_name="win32", python_executable=str(python), home_dir=tmp_path,
    )
    return manager, created, python


def test_a_startup_task_whose_python_is_gone_is_written_again(monkeypatch, tmp_path) -> None:
    manager, created, python = _task(monkeypatch, tmp_path, command=str(tmp_path / "old" / "python.exe"))
    assert manager.repair()[0] is True
    assert str(python) in created[0]
    assert manager.repair() is None  # nothing left to do


def test_an_older_versions_task_for_this_python_is_brought_up_to_date(monkeypatch, tmp_path) -> None:
    manager, created, _ = _task(monkeypatch, tmp_path, command=str(tmp_path / "python.exe"), delay="PT5S")
    assert manager.repair()[0] is True and len(created) == 1


def test_a_task_that_is_off_or_starts_another_working_python_is_left_alone(monkeypatch, tmp_path) -> None:
    manager, created, _ = _task(monkeypatch, tmp_path, command=str(tmp_path / "gone.exe"), enabled=False)
    assert manager.repair() is None and not created
    other = tmp_path / "other.exe"
    other.write_text("")
    manager, created, _ = _task(monkeypatch, tmp_path, command=str(other))
    assert manager.repair() is None and not created
