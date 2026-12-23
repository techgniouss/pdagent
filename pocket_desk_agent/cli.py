"""
Command-line entry point for Pocket Desk Agent.

Installed as the `pdagent` console script via pyproject.toml's
[project.scripts] table. Provides subcommands for running, managing,
and authenticating the bot.

Usage:
    pdagent                   # run in foreground (default)
    pdagent run               # run in foreground
    pdagent start             # run in background
    pdagent stop              # stop the background bot
    pdagent status            # check bot status
    pdagent restart           # restart the bot
    pdagent configure         # interactive configuration wizard
    pdagent setup             # check and install system dependencies (e.g. Tesseract)
    pdagent startup status    # show automatic startup status
    pdagent startup enable    # enable automatic startup after Windows login
    pdagent startup disable   # disable automatic startup after Windows login
    pdagent startup configure # interactive autorun setup
    pdagent auth              # manage Gemini authentication
    pdagent version           # print the installed version
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys

from pocket_desk_agent.app_paths import app_path, ensure_app_dir, existing_app_path


def _safe_print(message: str) -> None:
    """Print text without crashing on narrow Windows console encodings."""
    try:
        print(message)
    except UnicodeEncodeError:
        print(message.encode("ascii", errors="replace").decode("ascii"))


def _tesseract_available() -> bool:
    """Return True if the Tesseract binary is installed and reachable."""
    try:
        import pytesseract
        from pocket_desk_agent.automation_utils import _configure_tesseract

        # Its Windows installer doesn't put it on PATH; look where it goes.
        _configure_tesseract(pytesseract)
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def _winget_install(package: str) -> bool:
    """Install one package with winget. False when it failed or winget is missing."""
    try:
        return subprocess.run(
            ["winget", "install", package, "--silent", "--accept-package-agreements", "--accept-source-agreements"],
            check=False,
        ).returncode == 0
    except OSError:
        print("winget isn't on this PC (it comes with \"App Installer\" from the Microsoft Store).")
        return False


def _ensure_tesseract() -> None:
    """Check for Tesseract OCR and offer to install it via winget on Windows."""
    if _tesseract_available():
        return

    print("\nTesseract OCR is not installed.")
    print("It is required for OCR commands (/findtext, /smartclick, UI automation).")

    if sys.platform == "win32":
        answer = input("Install via winget now? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes"):
            print("Installing Tesseract OCR via winget...")
            if _winget_install("UB-Mannheim.TesseractOCR"):
                print("Tesseract OCR installed successfully.")
                print("You may need to restart your terminal for PATH changes to take effect.")
            else:
                print("winget install failed. Install manually:")
                print("  https://github.com/UB-Mannheim/tesseract/wiki")
        else:
            print("Skipping. OCR features will be unavailable until Tesseract is installed.")
            print("  Install manually: winget install UB-Mannheim.TesseractOCR")
    elif sys.platform == "darwin":
        print("Install via Homebrew:  brew install tesseract")
    else:
        print("Install via apt:  sudo apt-get install tesseract-ocr")


AGENT_DESKTOP_NPM_SPEC = "agent-desktop@1.4.1"  # pinned; bump after testing a newer release


def _ensure_agent_desktop(interactive: bool = True) -> None:
    """Offer to install agent-desktop (optional, Windows) for smoother app control.

    agent-desktop lets the bot press buttons in desktop apps through Windows
    accessibility instead of screen reading. It needs Node.js (npm). Without
    it every feature still works the old way, so a failure here never stops
    setup.
    """
    if sys.platform != "win32":
        return
    from pocket_desk_agent import agent_desktop

    agent_desktop.reset_cache()
    if agent_desktop.is_available():
        _print_agent_desktop_status()
        return

    print("\nOptional: agent-desktop is not installed.")
    print("With it, Pocket Desk Agent can press buttons in apps like Claude and Antigravity")
    print("through Windows accessibility, without stealing focus (used by /watchperm and /appbuttons).")
    if not interactive:
        print(f"  Install later with: pdagent setup   (runs: npm install -g {AGENT_DESKTOP_NPM_SPEC})")
        return

    npm = shutil.which("npm")
    if npm is None:
        print("It needs Node.js, which is not installed.")
        answer = input("Install Node.js LTS via winget now? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            print("Skipping. Install Node.js from https://nodejs.org, then run: pdagent setup")
            return
        if not _winget_install("OpenJS.NodeJS.LTS"):
            print("winget could not install Node.js. Install it from https://nodejs.org, then run: pdagent setup")
            return
        print("Node.js installed. Open a new terminal (so npm is on PATH) and run: pdagent setup")
        return

    answer = input(f"Install agent-desktop now (npm install -g {AGENT_DESKTOP_NPM_SPEC})? [Y/n]: ").strip().lower()
    if answer not in ("", "y", "yes"):
        print("Skipping. Everything still works without it; run pdagent setup to add it later.")
        return
    # npm is a .cmd on Windows; CreateProcess runs it from its full path, and
    # every argument here is fixed text, so there is nothing to inject.
    result = subprocess.run([npm, "install", "-g", AGENT_DESKTOP_NPM_SPEC], check=False)
    agent_desktop.reset_cache()
    if result.returncode != 0 or not agent_desktop.is_available():
        print("agent-desktop did not install. The bot keeps using screen reading (OCR) instead.")
        print(f"  Try manually: npm install -g {AGENT_DESKTOP_NPM_SPEC}")
        return
    print("agent-desktop installed.")
    _print_agent_desktop_status()


def _print_agent_desktop_status() -> None:
    from pocket_desk_agent import agent_desktop

    envelope = agent_desktop.run(["status"])
    data = (envelope or {}).get("data") or {}
    permissions = data.get("permissions") or {}
    access = permissions.get("accessibility", "unknown")
    print(f"agent-desktop: {agent_desktop.find_executable()} (UI Automation access: {access})")
    if access == "denied":
        print("  Run the bot in your normal signed-in Windows session (not as a service) so it can use UI Automation.")


def _run_foreground() -> int:
    """Run the bot attached to the current terminal."""
    _auto_configure()
    from pocket_desk_agent.main import main as bot_main
    bot_main()
    return 0


def _run_background() -> int:
    """Start the bot in the background, and wait to see that it came up."""
    from pocket_desk_agent.bot_launch import CONSOLE_LOG, start_and_check
    from pocket_desk_agent.process_utils import running_bot_pid

    ensure_app_dir()
    log_file = app_path("bot.log")
    pid = running_bot_pid(existing_app_path("bot.pid"))
    if pid is not None:
        _safe_print(f"The bot is already running (PID {pid}). To start it again: pdagent restart")
        return 0
    _auto_configure()
    _safe_print("Starting Pocket Desk Agent...")
    try:
        connected, reason = start_and_check()
    except OSError as exc:
        _safe_print(f"❌ The bot couldn't be started: {exc}")
        return 1
    if connected is False:
        _safe_print(f"❌ The bot stopped right after starting.\n{reason}")
        _safe_print(f"To fix the settings: pdagent configure. Full logs: {log_file} and {app_path(CONSOLE_LOG)}")
        return 1
    if connected is None:
        _safe_print(
            "The bot is running, but it hasn't reached Telegram yet. It keeps trying; "
            f"check this PC's internet connection. Logs: {log_file}"
        )
        return 0
    _safe_print(f"✅ Pocket Desk Agent is running in the background. Send /menu to your bot. Logs: {log_file}")
    return 0


def _auto_configure() -> None:
    """Auto-trigger the setup wizard and system dependency check on first run."""
    from pocket_desk_agent.configure import has_config, run_configure_wizard

    from pocket_desk_agent.config import Config

    # Settings given as environment variables are a complete setup too.
    if not has_config() and not existing_app_path(".env").exists() and Config.validate():
        run_configure_wizard(reconfigure=False)
        _ensure_tesseract()
        _ensure_agent_desktop()


def _configure() -> int:
    """Run the interactive configuration wizard."""
    from pocket_desk_agent.configure import run_configure_wizard
    run_configure_wizard(reconfigure=True)
    return 0


def _stop() -> int:
    """Stop the background bot via the PID file."""
    from pocket_desk_agent.process_utils import (
        read_pid,
        running_bot_pid,
        stop_process,
    )

    pid_file = existing_app_path("bot.pid")
    if not pid_file.exists():
        _safe_print("❌ No PID file found. Is the bot running?")
        return 1

    pid = running_bot_pid(pid_file)
    if pid is None:
        stale = read_pid(pid_file)
        pid_file.unlink(missing_ok=True)
        _safe_print(
            "ℹ️ The bot is not running"
            + (f" (removed stale PID file for PID {stale})." if stale else " (removed unreadable PID file).")
        )
        return 0

    if not stop_process(pid):
        _safe_print(f"❌ Could not stop the bot (PID {pid}).")
        return 1
    pid_file.unlink(missing_ok=True)
    _safe_print(f"✅ Bot stopped (PID {pid}).")
    return 0


def _status() -> int:
    """Print whether the bot is currently running."""
    from pocket_desk_agent.process_utils import read_pid, running_bot_pid

    pid_file = existing_app_path("bot.pid")
    if not pid_file.exists():
        _safe_print("Status: 🛑 NOT RUNNING")
        return 0
    pid = running_bot_pid(pid_file)
    if pid is not None:
        _safe_print(f"Status: 🚀 RUNNING (PID {pid})")
    elif read_pid(pid_file) is None:
        _safe_print("Status: ❓ UNKNOWN (could not read PID file)")
    else:
        _safe_print("Status: 🛑 NOT RUNNING (stale PID file)")
    return 0


def _restart() -> int:
    """Stop then start the bot in the background."""
    if _stop() != 0 and running_bot_is_alive():
        return 1
    return _run_background()


def running_bot_is_alive() -> bool:
    """True when the PID file points at a live bot process."""
    from pocket_desk_agent.process_utils import running_bot_pid

    return running_bot_pid(existing_app_path("bot.pid")) is not None


def _auth() -> int:
    """Run the interactive authentication manager."""
    try:
        from scripts.manage_auth import manage_auth  # type: ignore
        manage_auth()
        return 0
    except ImportError:
        pass

    # Fallback for PyPI installs — run the OAuth flow directly
    from pocket_desk_agent.config import Config
    from pocket_desk_agent.constants import AUTH_MODE_GEMINI_CLI, AUTH_MODE_APIKEY

    if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
        print("Bot is configured to use API Key. Authentication via OAuth is not needed.")
        return 0

    if Config.GEMINI_AUTH_MODE == AUTH_MODE_GEMINI_CLI:
        from pocket_desk_agent.gemini_cli_auth import GeminiCLIOAuth
        oauth = GeminiCLIOAuth()
        mode_name = "Gemini CLI OAuth"
    else:
        from pocket_desk_agent.antigravity_auth import AntigravityOAuth
        oauth = AntigravityOAuth()
        mode_name = "Antigravity OAuth"

    print("=" * 50)
    print(f"POCKET DESK AGENT — AUTHENTICATION ({mode_name})")
    print("=" * 50)
    print("\n1. Login (Authenticate)")
    print("2. Check Status")
    print("3. Logout")
    print("4. Exit")

    choice = input("\nEnter choice (1-4): ").strip()

    if choice == "1":
        print(f"\nThis will open your browser for {mode_name} authentication.")
        input("Press Enter to continue...")
        success = oauth.start_login_flow()
        if success and oauth.is_authenticated():
            _safe_print(f"\n✅ LOGIN SUCCESSFUL — {oauth.email}")
            if getattr(oauth, 'project_id', None):
                print(f"Project: {oauth.project_id}")
        else:
            _safe_print("\n❌ LOGIN FAILED — please try again.")
    elif choice == "2":
        if oauth.load_saved_tokens():
            _safe_print(f"\n✅ Authenticated as {oauth.email}")
            if getattr(oauth, 'project_id', None):
                print(f"Project: {oauth.project_id}")
        else:
            _safe_print("\n❌ Not authenticated. Run option 1 to login.")
    elif choice == "3":
        oauth.logout()
        _safe_print("\n✅ Logged out.")
    else:
        print("Goodbye!")
    return 0


def _startup_status() -> int:
    """Print automatic startup status."""
    from pocket_desk_agent.startup_manager import StartupManager

    manager = StartupManager()
    status = manager.get_status()
    print(status.message)
    if status.details:
        print()
        for detail in status.details:
            print(f"- {detail}")
    if status.supported:
        print()
        print(
            "Windows Service mode is not currently offered. Pocket Desk Agent's "
            "screenshot, OCR, Claude Desktop, and VS Code automation features "
            "require the logged-in desktop session."
        )
    return 1 if status.state == "broken" else 0


def _startup_enable() -> int:
    """Enable automatic startup after Windows login."""
    from pocket_desk_agent.startup_manager import StartupManager

    manager = StartupManager()
    success, message = manager.enable_startup()
    print(message)
    if success:
        print()
        print(
            "Pocket Desk Agent will start automatically in the background after "
            "you sign in to Windows. This is not a Windows Service."
        )
    return 0 if success else 1


def _startup_disable() -> int:
    """Disable automatic startup after Windows login."""
    from pocket_desk_agent.startup_manager import StartupManager

    manager = StartupManager()
    success, message = manager.disable_startup()
    print(message)
    return 0 if success else 1


def _startup_configure() -> int:
    """Interactively configure automatic startup."""
    from pocket_desk_agent.startup_manager import StartupManager

    manager = StartupManager()
    return manager.configure_interactive()


def _ask_yes(question: str, interactive: bool, default_yes: bool = False) -> bool:
    if not interactive:
        return False
    suffix = "[Y/n]" if default_yes else "[y/N]"
    answer = input(f"{question} {suffix}: ").strip().lower()
    return answer in (("", "y", "yes") if default_yes else ("y", "yes"))


def _ensure_coding_agents(interactive: bool = True) -> None:
    """Report what works with Claude, Codex and Antigravity; offer the optional installs.

    Nothing is installed without a yes typed here. The desktop apps alone are
    enough for /appsend, /appread and /watchperm (with agent-desktop); the
    command line tools add the routes where every approval names its exact
    command.
    """
    from pocket_desk_agent.integrations import tools

    tools.reset_cache()
    apps = tools.desktop_apps()
    print("\nCoding agents (all optional):")
    for key, title in (("claude", "Claude"), ("codex", "Codex"), ("antigravity", "Antigravity")):
        print(f"  {title} desktop app: {'found' if apps.get(key) else 'not found'}")

    codex = tools.find_codex()
    if codex:
        print(f"  Codex command line: {codex}")
    else:
        print("  Codex command line: not found (it comes with the Codex app, or: npm install -g @openai/codex)")
        npm = shutil.which("npm")
        if npm and _ask_yes("  Install the Codex command line now (npm install -g @openai/codex)?", interactive):
            subprocess.run([npm, "install", "-g", "@openai/codex"], check=False)
            tools.reset_cache()
            print("  Codex: " + (tools.find_codex() or "still not found; open a new terminal and run: pdagent setup"))
            print("  Sign in once with: codex")

    if tools.claude_sdk_available():
        print("  Claude Code (Agent SDK): installed")
    else:
        print("  Claude Code (Agent SDK): not installed; /claudecode needs it (approvals for every tool use)")
        if _ask_yes(f"  Install it into this Python now ({sys.executable} -m pip install claude-agent-sdk)?", interactive):
            subprocess.run([sys.executable, "-m", "pip", "install", "claude-agent-sdk"], check=False)
            print("  Sign in once with: claude   (or use the Claude desktop app's Claude Code sign-in)")

    claude_cli = tools.find_claude_cli()
    print(f"  Claude Code command line (for /claudecode remote): {claude_cli or 'not found'}")
    agy = tools.find_agy()
    print(f"  Antigravity command line (agy, for /agy): {agy or 'not found; install it from antigravity.google'}")
    if apps.get("antigravity"):
        print("  Antigravity's window is only readable when it starts with --force-renderer-accessibility;")
        print("  /openantigravity starts it that way when agent-desktop is installed.")

    print("\n  DeskDive (screen control, last resort): " + ("found" if tools.which("deskdive") else "not installed"))
    if not tools.which("deskdive"):
        print("  It's a separate project (github.com/lymvista/DeskDive, MIT/Apache-2.0) tested mainly on Linux;")
        print("  it needs your own model API key or a local model. To try it on Windows, download")
        print("  deskdive-x86_64-pc-windows-msvc.zip from its GitHub Releases, put deskdive.exe on PATH,")
        print("  then run: deskdive doctor. Pocket Desk Agent doesn't install it for you.")


def _setup() -> int:
    """Check and install system dependencies (Tesseract OCR, optional agent-desktop and agents)."""
    _ensure_tesseract()
    _ensure_agent_desktop()
    _ensure_coding_agents()
    return 0


def _version() -> int:
    """Print the installed version and check PyPI for a newer release."""
    from pocket_desk_agent import __version__
    print(f"pdagent {__version__}")
    try:
        from pocket_desk_agent.updater import check_for_updates
        info = check_for_updates()
        if not info.up_to_date and not info.error:
            if info.local_sha == "pypi-install":
                # PyPI install — remote_sha is a version string
                print(f"\nA newer version is available: v{info.remote_sha}")
                print("Upgrade with:  pip install --upgrade pocket-desk-agent")
                print("Then restart:  pdagent restart")
            else:
                # Git checkout — remote_sha is a commit hash
                print(f"\nA newer commit is available ({info.commits_behind} commit(s) behind).")
                print("Update with:   /update in Telegram, or git pull && pip install -e .")
    except Exception:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point dispatched by the `pdagent` console script."""
    parser = argparse.ArgumentParser(
        prog="pdagent",
        description="Pocket Desk Agent — secure Telegram remote control for your PC.",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("run", help="Run the bot attached to the current terminal (default)")
    sub.add_parser("start", help="Run the bot in the background")
    sub.add_parser("stop", help="Stop the background bot")
    sub.add_parser("status", help="Check whether the bot is running")
    sub.add_parser("restart", help="Restart the bot in the background")
    sub.add_parser("configure", help="Run the interactive configuration wizard")
    sub.add_parser("setup", help="Check and install dependencies (Tesseract OCR; optional agent-desktop and coding agents)")
    startup = sub.add_parser(
        "startup",
        help="Manage automatic startup after Windows login",
    )
    startup_sub = startup.add_subparsers(dest="startup_command")
    startup_sub.add_parser("enable", help="Enable automatic startup after Windows login")
    startup_sub.add_parser("disable", help="Disable automatic startup after Windows login")
    startup_sub.add_parser("status", help="Show automatic startup status")
    startup_sub.add_parser("configure", help="Interactively configure automatic startup")
    sub.add_parser("auth", help="Manage Gemini authentication tokens")
    sub.add_parser("version", help="Print the installed version")

    args = parser.parse_args(argv)

    if args.command == "startup":
        startup_dispatch = {
            "enable": _startup_enable,
            "disable": _startup_disable,
            "status": _startup_status,
            "configure": _startup_configure,
            None: lambda: startup.print_help() or 0,
        }
        return startup_dispatch[args.startup_command]()

    dispatch = {
        None: _run_foreground,
        "run": _run_foreground,
        "start": _run_background,
        "stop": _stop,
        "status": _status,
        "restart": _restart,
        "configure": _configure,
        "setup": _setup,
        "auth": _auth,
        "version": _version,
    }

    try:
        return dispatch[args.command]()
    except EOFError:
        _safe_print("This asks questions, so it needs a terminal window you can type in.")
        return 1
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
