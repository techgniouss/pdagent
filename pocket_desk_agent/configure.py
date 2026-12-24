"""
Interactive configuration wizard and INI-based config loader.

Stores configuration in two INI-format files under ~/.pdagent/:
  config       — non-sensitive settings (human-readable)
  credentials  — secrets only (chmod 600 on Unix)

Legacy ~/.pd-agent/ files are still read for backward compatibility, but all
new writes go to the canonical app directory.
"""

from __future__ import annotations

import configparser
import getpass
import io
import logging
import os
import re
import sys
import time
from pathlib import Path

from pocket_desk_agent.json_store import write_private_text
from pocket_desk_agent.constants import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_NVIDIA_MODEL,
    RETIRED_NVIDIA_MODELS,
)
from pocket_desk_agent.app_paths import (
    app_path,
    app_path_candidates,
    ensure_app_dir,
    existing_app_path,
)


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def pdagent_dir() -> Path:
    """Return the canonical Pocket Desk Agent configuration directory."""
    return ensure_app_dir()


def config_path() -> Path:
    """Return the path to the non-sensitive config file."""
    return app_path("config")


def credentials_path() -> Path:
    """Return the path to the credentials (secrets) file."""
    return app_path("credentials")


def dotenv_path() -> Path:
    """Return the canonical legacy dotenv path."""
    return app_path(".env")


def config_path_candidates() -> tuple[Path, ...]:
    """Return canonical and legacy candidate config paths."""
    return app_path_candidates("config")


def credentials_path_candidates() -> tuple[Path, ...]:
    """Return canonical and legacy candidate credentials paths."""
    return app_path_candidates("credentials")


def dotenv_path_candidates() -> tuple[Path, ...]:
    """Return canonical and legacy candidate dotenv paths."""
    return app_path_candidates(".env")


def has_config() -> bool:
    """Return True if both config and credentials exist in supported locations."""
    return existing_app_path("config").exists() and existing_app_path("credentials").exists()


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# INI -> os.environ loader
# ---------------------------------------------------------------------------

# Maps (file_type, section, ini_key) -> environment variable name
_INI_ENV_MAP: dict[tuple[str, str, str], str] = {
    # credentials file
    ("credentials", "default", "telegram_bot_token"):    "TELEGRAM_BOT_TOKEN",
    ("credentials", "default", "google_api_key"):        "GOOGLE_API_KEY",
    ("credentials", "default", "dropbox_access_token"):  "DROPBOX_ACCESS_TOKEN",
    ("credentials", "default", "google_oauth_client_id"):     "GOOGLE_OAUTH_CLIENT_ID",
    ("credentials", "default", "google_oauth_client_secret"):  "GOOGLE_OAUTH_CLIENT_SECRET",
    ("credentials", "default", "qubo_username"):        "QUBO_USERNAME",
    ("credentials", "default", "qubo_password"):        "QUBO_PASSWORD",
    ("credentials", "default", "nvidia_api_key"):       "NVIDIA_API_KEY",
    ("credentials", "default", "local_ai_api_key"):     "LOCAL_AI_API_KEY",
    ("credentials", "default", "openrouter_api_key"):   "PDAGENT_OPENROUTER_API_KEY",
    ("credentials", "default", "openai_api_key"):       "PDAGENT_OPENAI_API_KEY",
    ("credentials", "default", "anthropic_api_key"):    "PDAGENT_ANTHROPIC_API_KEY",
    ("credentials", "default", "cloudflare_tunnel_token"): "PDAGENT_CLOUDFLARE_TUNNEL_TOKEN",
    # config [bot] section
    ("config", "bot", "authorized_user_ids"):   "AUTHORIZED_USER_IDS",
    ("config", "bot", "telegram_bot_username"): "TELEGRAM_BOT_USERNAME",
    ("config", "bot", "approved_directories"):  "APPROVED_DIRECTORIES",
    ("config", "bot", "google_oauth_enabled"):  "GOOGLE_OAUTH_ENABLED",
    ("config", "bot", "gemini_auth_mode"):       "GEMINI_AUTH_MODE",
    ("config", "bot", "gemini_model"):          "GEMINI_MODEL",
    ("config", "bot", "ai_auto_models"):        "AI_AUTO_MODELS",
    ("config", "bot", "nvidia_model"):          "NVIDIA_MODEL",
    ("config", "bot", "nvidia_vision_model"):   "NVIDIA_VISION_MODEL",
    ("config", "bot", "nvidia_base_url"):       "NVIDIA_BASE_URL",
    ("config", "bot", "ai_provider_order"):     "AI_PROVIDER_ORDER",
    ("config", "bot", "local_ai_base_url"):     "LOCAL_AI_BASE_URL",
    ("config", "bot", "local_ai_model"):        "LOCAL_AI_MODEL",
    ("config", "bot", "local_ai_vision_model"): "LOCAL_AI_VISION_MODEL",
    ("config", "bot", "openrouter_model"):      "PDAGENT_OPENROUTER_MODEL",
    ("config", "bot", "openrouter_base_url"):   "PDAGENT_OPENROUTER_BASE_URL",
    ("config", "bot", "openai_model"):          "PDAGENT_OPENAI_MODEL",
    ("config", "bot", "openai_base_url"):       "PDAGENT_OPENAI_BASE_URL",
    ("config", "bot", "anthropic_model"):       "PDAGENT_ANTHROPIC_MODEL",
    ("config", "bot", "anthropic_base_url"):    "PDAGENT_ANTHROPIC_BASE_URL",
    ("config", "bot", "freefall_provider"):     "FREEFALL_PROVIDER",
    ("config", "bot", "max_tokens_per_request"): "MAX_TOKENS_PER_REQUEST",
    ("config", "bot", "system_prompt"):         "SYSTEM_PROMPT",
    ("config", "bot", "google_project_id"):     "GOOGLE_PROJECT_ID",
    # config [features] section
    ("config", "features", "upload_expiry_time"):         "UPLOAD_EXPIRY_TIME",
    ("config", "features", "claude_default_repo_path"):   "CLAUDE_DEFAULT_REPO_PATH",
    ("config", "features", "auto_update_enabled"):        "AUTO_UPDATE_ENABLED",
    ("config", "features", "auto_update_interval_minutes"): "AUTO_UPDATE_INTERVAL_MINUTES",
    ("config", "features", "log_level"):                  "LOG_LEVEL",
    ("config", "features", "approval_timeout_minutes"):   "APPROVAL_TIMEOUT_MINUTES",
    # config [remote] section
    ("config", "remote", "tunnel"):          "REMOTE_TUNNEL",
    ("config", "remote", "public_url"):      "REMOTE_PUBLIC_URL",
    ("config", "remote", "port"):            "REMOTE_PORT",
    ("config", "remote", "menu_button"):     "REMOTE_MENU_BUTTON",
    ("config", "remote", "capture"):         "REMOTE_CAPTURE",
    ("config", "remote", "upload_max_mb"):   "REMOTE_UPLOAD_MAX_MB",
    ("config", "remote", "tailscale_path"):  "TAILSCALE_PATH",
    ("config", "remote", "tailscale_backup"): "REMOTE_TAILSCALE_BACKUP",
    ("config", "remote", "cloudflared_path"): "CLOUDFLARED_PATH",
    ("config", "remote", "enabled"):          "REMOTE_ENABLED",
    ("config", "remote", "ai_tools_enabled"): "REMOTE_AI_TOOLS_ENABLED",
    ("config", "remote", "bind_host"):        "REMOTE_BIND_HOST",
    ("config", "remote", "idle_timeout_secs"): "REMOTE_IDLE_TIMEOUT_SECS",
    ("config", "remote", "max_session_secs"): "REMOTE_MAX_SESSION_SECS",
    ("config", "remote", "default_fps"):      "REMOTE_DEFAULT_FPS",
    ("config", "remote", "jpeg_quality"):     "REMOTE_JPEG_QUALITY",
    ("config", "remote", "max_width"):        "REMOTE_MAX_WIDTH",
    # config [smartplug] section
    ("config", "smartplug", "qubo_device_name"):          "QUBO_DEVICE_NAME",
    ("config", "smartplug", "battery_high_threshold"):    "BATTERY_HIGH_THRESHOLD",
    ("config", "smartplug", "battery_low_threshold"):     "BATTERY_LOW_THRESHOLD",
    ("config", "smartplug", "battery_poll_interval"):     "BATTERY_POLL_INTERVAL",
}


# Names in os.environ whose value is the one from the config files.
_env_from_files: set[str] = set()


def env_from_files() -> frozenset[str]:
    """The settings in this process's environment that came from the config files."""
    return frozenset(_env_from_files)


def note_env_from_file(name: str, value: str) -> None:
    if os.environ.get(name) == value:
        _env_from_files.add(name)


def set_saved_env(**settings: str) -> None:
    """Use settings right away that were just saved to the config files."""
    os.environ.update(settings)
    _env_from_files.update(settings)


def read_ini(path: Path) -> configparser.ConfigParser:
    """Read a config or credentials file someone may have edited by hand.

    Raises when the file can't be understood, so that no caller writes a new
    file over it.
    """
    def new_parser() -> configparser.ConfigParser:
        # interpolation=None: values are literal (passwords/prompts may contain '%').
        # strict=False: a line typed twice counts once instead of failing the file.
        return configparser.ConfigParser(interpolation=None, strict=False)

    parser = new_parser()
    if not path.exists():
        return parser
    # utf-8-sig: Notepad can put an invisible mark at the start of the file.
    text = path.read_text(encoding="utf-8-sig")
    try:
        parser.read_string(text)
    except configparser.MissingSectionHeaderError:
        # A setting typed above the first [section] must not switch off every
        # other setting in the file.
        parser = new_parser()
        parser.read_string("[top]\n" + text)
    return parser


def load_into_environ() -> None:
    """
    Read ~/.pdagent/config and ~/.pdagent/credentials and populate
    os.environ with their values using setdefault — never overwrites
    values already set by the shell or earlier in the process.

    Legacy ~/.pd-agent files are read as fallbacks. Missing files are ignored.
    """
    for path in credentials_path_candidates():
        _load_file("credentials", path)
    for path in config_path_candidates():
        _load_file("config", path)


def _load_file(file_type: str, path: Path) -> None:
    if not path.exists():
        return
    try:
        parser = read_ini(path)
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        # This runs at import time, before any error reporting exists: a bad
        # file must degrade to "not configured", not crash startup.
        logger.warning("Ignoring unreadable config file %s: %s", path, exc)
        return
    for (ftype, section, key), env_var in _INI_ENV_MAP.items():
        if ftype != file_type:
            continue
        if not parser.get(section, key, fallback=""):
            # Also found under its full name in any section: the docs call the
            # settings REMOTE_ENABLED, CLOUDFLARED_PATH and so on.
            key = env_var.lower()
            section = next((name for name in parser.sections() if parser.has_option(name, key)), "")
        if not parser.has_option(section, key):
            continue
        value = parser.get(section, key)
        if value:  # only inject non-empty values
            os.environ.setdefault(env_var, value)
            note_env_from_file(env_var, value)


# ---------------------------------------------------------------------------
# Private wizard helpers
# ---------------------------------------------------------------------------

def _prompt_required(label: str, hint: str | None = None, secret: bool = False) -> str:
    """Prompt until the user provides a non-empty value."""
    if hint:
        print(f"  Hint: {hint}")
    while True:
        prompt_text = f"  {label}: "
        value = (getpass.getpass(prompt_text) if secret else input(prompt_text)).strip()
        if value:
            return value
        print("  This field is required. Please enter a value.")


def _prompt_optional(
    label: str,
    hint: str | None = None,
    default: str = "",
    secret: bool = False,
) -> str:
    """Prompt for an optional value; returns default if user presses Enter."""
    display = f"  {label}"
    if default:
        # A secret default (e.g. an existing token/password) must never be
        # echoed to the terminal in plaintext — mask it, but still return
        # the real `default` unchanged below if the user presses Enter.
        display += f" [{_mask(default)}]" if secret else f" [{default}]"
    display += " (Enter to keep, - to clear): " if default else " (optional, Enter to skip): "
    if hint:
        print(f"  Hint: {hint}")
    raw = (getpass.getpass(display) if secret else input(display)).strip()
    if raw == "-" and default:
        return ""
    return raw if raw else default


def _validate_allowed_users(raw: str) -> str | None:
    """Return an error message if raw is not a valid comma-separated int list."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return "At least one user ID is required."
    for part in parts:
        try:
            int(part)
        except ValueError:
            return f"'{part}' is not a valid integer. User IDs must be numeric."
    return None


_VALID_AI_PROVIDER_TOKENS = ("gemini", "nvidia", "local", "openrouter", "openai", "anthropic")


def _validate_provider_order(raw: str) -> str | None:
    """Return an error message if raw is not a valid comma-separated provider list."""
    parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
    if not parts:
        return "At least one provider is required."
    for part in parts:
        if part not in _VALID_AI_PROVIDER_TOKENS:
            return f"'{part}' is not a valid provider. Choose from: {', '.join(_VALID_AI_PROVIDER_TOKENS)}."
    return None


def _mask(value: str) -> str:
    """Return a masked version showing only the last 4 characters."""
    if not value or len(value) <= 4:
        return "****"
    return "\u2022" * (len(value) - 4) + value[-4:]


def _validate_directories(raw: str) -> tuple[list[Path], list[str]]:
    """
    Parse a comma-separated directory string.

    Returns (resolved_paths, warning_messages).
    Non-existent or non-directory paths produce warnings but are still
    included — the user may be configuring before a drive is mounted.
    An empty list produces an error warning without any paths.
    """
    warnings: list[str] = []
    paths: list[Path] = []
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        warnings.append("At least one directory is required.")
        return paths, warnings
    for part in parts:
        try:
            p = Path(os.path.expandvars(part)).expanduser().resolve()
            if not p.exists():
                warnings.append(
                    f"  \u26a0  Does not exist (will be ignored at runtime): {p}"
                )
            elif not p.is_dir():
                warnings.append(
                    f"  \u26a0  Not a directory (will be rejected at runtime): {p}"
                )
            paths.append(p)
        except Exception as exc:
            warnings.append(f"  \u26a0  Could not resolve '{part}': {exc}")
    return paths, warnings


def _prompt_smart_plug_fields(
    default_username: str = "",
    default_password: str = "",
    default_device: str = "Smart Plug 10A",
    default_high: str = "85",
    default_low: str = "15",
    default_interval: str = "300",
) -> dict[str, str]:
    """Prompt for Qubo smart plug credentials and auto-battery thresholds.

    Shared by the full wizard and the selective-update menu so both stay
    in sync. Returns string values ready to write into the INI parsers.
    """
    username = _prompt_optional(
        "Qubo Username",
        hint="Email you use to log into the Qubo app",
        default=default_username,
    )
    password = _prompt_optional(
        "Qubo Password",
        hint="Password for the same Qubo app account",
        default=default_password,
        secret=True,
    )
    device_name = _prompt_optional(
        "Qubo Device Name",
        hint="Must exactly match the device name shown in the Qubo app",
        default=default_device or "Smart Plug 10A",
    ) or "Smart Plug 10A"

    while True:
        high_raw = _prompt_optional(
            "Battery High Threshold (%)",
            hint="Plug turns OFF above this % while charging",
            default=default_high or "85",
        )
        low_raw = _prompt_optional(
            "Battery Low Threshold (%)",
            hint="Plug turns ON below this % while not charging",
            default=default_low or "15",
        )
        interval_raw = _prompt_optional(
            "Battery Poll Interval (seconds, min 30)",
            default=default_interval or "300",
        )
        try:
            high_val = int(high_raw)
            low_val = int(low_raw)
            interval_val = int(interval_raw)
        except ValueError:
            print("  Error: thresholds and interval must be whole numbers.")
            continue
        if not (1 <= high_val <= 100):
            print("  Error: high threshold must be between 1 and 100.")
            continue
        if not (0 <= low_val <= 99):
            print("  Error: low threshold must be between 0 and 99.")
            continue
        if low_val >= high_val:
            print("  Error: low threshold must be less than the high threshold.")
            continue
        if interval_val < 30:
            print("  Error: poll interval must be at least 30 seconds.")
            continue
        break

    return {
        "qubo_username": username,
        "qubo_password": password,
        "qubo_device_name": device_name,
        "battery_high_threshold": str(high_val),
        "battery_low_threshold": str(low_val),
        "battery_poll_interval": str(interval_val),
    }


def _note_implicit_repo_path(cfg_parser: configparser.ConfigParser) -> None:
    """
    Print a note when CLAUDE_DEFAULT_REPO_PATH implicitly expands the sandbox.

    FileManager.__init__ always appends CLAUDE_DEFAULT_REPO_PATH to
    approved_dirs at runtime.  Users who set a Projects Directory without
    including it in Approved Directories would otherwise be surprised to
    find the bot can access that path.
    """
    repo = cfg_parser.get("features", "claude_default_repo_path", fallback="")
    if repo:
        print(
            f"  \u2139  Note: 'Default Projects Directory' ({repo}) is also\n"
            "     automatically added to the approved sandbox at runtime,\n"
            "     even if not listed above."
        )


def _show_current_config() -> None:
    """Display current configuration values (secrets masked)."""
    parser_cred = read_ini(existing_app_path("credentials"))
    parser_cfg = read_ini(existing_app_path("config"))

    def cred(key: str) -> str:
        v = parser_cred.get("default", key, fallback="")
        return _mask(v) if v else "(not set)"

    def cfg(section: str, key: str, default: str = "(not set)") -> str:
        return parser_cfg.get(section, key, fallback=default)

    print("\nCurrent configuration:")
    print(f"  Telegram Bot Token   : {cred('telegram_bot_token')}")
    print(f"  Authorized User IDs  : {cfg('bot', 'authorized_user_ids')}")
    print(f"  Gemini Auth Mode     : {cfg('bot', 'gemini_auth_mode')}")
    print(f"  Google OAuth Enabled : {cfg('bot', 'google_oauth_enabled')}")
    print(f"  Google API Key       : {cred('google_api_key')}")
    print(f"  Gemini Model         : {cfg('bot', 'gemini_model')}")
    print(f"  Approved Directories : {cfg('bot', 'approved_directories')}")
    print(f"  Dropbox Token        : {cred('dropbox_access_token')}")
    qubo_user = parser_cred.get("default", "qubo_username", fallback="")
    print(f"  Qubo Username        : {qubo_user or '(not set)'}")
    print(f"  Qubo Password        : {cred('qubo_password')}")
    if qubo_user:
        # Only configured once credentials exist — show the effective
        # runtime defaults (matching Config.py) rather than "(not set)".
        print(f"  Qubo Device Name     : {cfg('smartplug', 'qubo_device_name', 'Smart Plug 10A')}")
        print(
            f"  Battery High/Low/Poll: "
            f"{cfg('smartplug', 'battery_high_threshold', '85')}% / "
            f"{cfg('smartplug', 'battery_low_threshold', '15')}% / "
            f"{cfg('smartplug', 'battery_poll_interval', '300')}s"
        )
    print()


# ---------------------------------------------------------------------------
# Auto OAuth login (triggered at end of wizard)
# ---------------------------------------------------------------------------

def _auto_oauth_login(auth_mode: str = "antigravity") -> None:
    """Trigger browser-based OAuth login after configuration."""
    if auth_mode == "gemini-cli":
        from pocket_desk_agent.gemini_cli_auth import GeminiCLIOAuth
        oauth = GeminiCLIOAuth()
    else:
        from pocket_desk_agent.antigravity_auth import AntigravityOAuth
        oauth = AntigravityOAuth()

    if oauth.load_saved_tokens():
        print(f"\n  Already authenticated as {oauth.email}")
        return

    print("\n  Opening browser for Google authentication...")
    print("  (If the browser doesn't open, copy the URL from the terminal.)\n")

    success = oauth.start_login_flow()
    if success and oauth.is_authenticated():
        print(f"\n  \u2705 Authenticated as {oauth.email}")
        if hasattr(oauth, 'project_id') and oauth.project_id:
            print(f"     Project: {oauth.project_id}")
    else:
        print("\n  \u26a0\ufe0f  Browser login didn't complete.")
        print("  You can authenticate later with: pdagent auth")
        print("  Or use /login in Telegram after starting the bot.")


def _configure_windows_startup(manager=None, input_func=input) -> None:
    """Offer interactive startup-at-logon setup on Windows."""
    if os.name != "nt":
        return

    if manager is None:
        from pocket_desk_agent.startup_manager import StartupManager

        manager = StartupManager()

    status = manager.get_status()
    if not status.supported:
        print("\nAutomatic background startup:")
        print(f"  {status.message}")
        return

    print("\n[Optional] Automatic Background Startup")
    print("-" * 40)
    print("Pocket Desk Agent can start automatically after you sign in to Windows.")
    print("This starts the bot in the background so you do not need to run `pdagent start` after reboot.")
    print("This is not a Windows Service.")
    print(
        "Startup-at-logon keeps screenshots, OCR, Claude Desktop control, and "
        "VS Code automation working because the bot runs in your logged-in desktop session."
    )

    if status.enabled:
        print("\n  Automatic startup is currently enabled.")
        answer = input_func("  Keep automatic startup enabled? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes"):
            print("  Automatic startup remains enabled.")
            return

        success, message = manager.disable_startup()
        print(f"  {message}")
        if not success:
            print("  You can try again later with: pdagent startup configure")
        return

    if status.details:
        print("\n  Existing startup task needs attention:")
        for detail in status.details:
            print(f"  - {detail}")

    answer = input_func("  Enable automatic startup after Windows login? [y/N]: ").strip().lower()
    if answer in ("y", "yes"):
        success, message = manager.enable_startup()
        print(f"  {message}")
        if not success:
            print("  You can try again later with: pdagent startup configure")
        return

    print("  Automatic startup left disabled.")
    print("  You can enable it later with: pdagent startup configure")


# ---------------------------------------------------------------------------
# Full first-time wizard
# ---------------------------------------------------------------------------

_KEPT_BY_FULL_WIZARD = {
    "credentials": ("openrouter_api_key", "openai_api_key", "anthropic_api_key", "cloudflare_tunnel_token"),
    "bot": (
        "openrouter_model", "openrouter_base_url", "openai_model", "openai_base_url",
        "anthropic_model", "anthropic_base_url", "local_ai_vision_model",
    ),
    "features": ("approval_timeout_minutes",),
    "remote": ("tunnel", "public_url", "port", "menu_button", "capture", "upload_max_mb", "tailscale_path", "tailscale_backup", "cloudflared_path"),
}


def _ask_telegram(token: str, method: str, timeout: float = 15, **params) -> tuple[object, str]:
    """(Telegram's answer, or None; "refused", "busy" or "offline" when there is none)."""
    import requests

    try:
        answer = requests.get(f"https://api.telegram.org/bot{token}/{method}", params=params, timeout=(10, timeout))
        data = answer.json()
    except (requests.RequestException, ValueError):
        # The error text holds the address, and with it the token: never show it.
        return None, "offline"
    if isinstance(data, dict) and data.get("ok"):
        return data.get("result"), ""
    return None, "refused" if answer.status_code in (401, 404) else "busy"


def _ask_bot_token(label: str = "Telegram Bot Token") -> tuple[str, str]:
    """(the bot's token, its username or ""), checked with Telegram while the user is still here."""
    while True:
        token = _prompt_required(label, secret=True)
        found, problem = _ask_telegram(token, "getMe")
        if isinstance(found, dict) and found.get("username"):
            username = str(found["username"])
            print(f"  That's your bot @{username}.")
            return token, username
        if problem == "refused":
            print("  Telegram doesn't know this token. Copy the whole line from @BotFather, like 1234567890:AAF...")
            print("  and paste it again.")
            continue
        print("  Telegram couldn't be reached to check the token, so I keep it as it is.")
        return token, ""


_FIND_ID_SECONDS = 90


def _find_user_id(token: str, username: str) -> str:
    """The user's Telegram ID, read from a message they send to their new bot; "" to type it instead."""
    print(f"  Open https://t.me/{username} in Telegram and press Start (or send it any message).")
    answer = input("  Press Enter once you've done that, or type your user ID here if you know it: ").strip()
    if answer:
        return answer
    print("  Looking for your message...")
    until = time.monotonic() + _FIND_ID_SECONDS
    refused: set[int] = set()
    # Nothing is marked as read, so the bot still answers these messages later.
    while time.monotonic() < until:
        updates, problem = _ask_telegram(token, "getUpdates")
        if problem:
            print("  Telegram didn't show me your message (another copy of the bot may be running).")
            break
        for update in reversed(updates if isinstance(updates, list) else []):
            sender = ((update.get("message") or {}).get("from") or {}) if isinstance(update, dict) else {}
            user_id = sender.get("id")
            if not isinstance(user_id, int) or sender.get("is_bot") or user_id in refused:
                continue
            name = " ".join(str(sender.get(part) or "") for part in ("first_name", "last_name")).strip()
            handle = f" (@{sender['username']})" if sender.get("username") else ""
            # Anyone can write to a new bot, so the user confirms that it's them.
            if input(f"  Is this you: {name}{handle}, ID {user_id}? [Y/n]: ").strip().lower() in ("", "y", "yes"):
                return str(user_id)
            refused.add(user_id)
        time.sleep(2)
    else:
        print("  I didn't see a message.")
    return ""


def _run_full_wizard() -> None:
    """Run the complete three-section configuration wizard from scratch."""
    ensure_app_dir()

    # ------------------------------------------------------------------
    # [1/3] Telegram Settings
    # ------------------------------------------------------------------
    print("\n[1/3] Telegram Settings")
    print("-" * 40)
    print("  First make your own bot, in Telegram on your phone or PC:")
    print("    1. Open @BotFather (https://t.me/BotFather) and send /newbot.")
    print("    2. Give it a name, then a username that ends in \"bot\".")
    print("    3. Copy the token it answers with, and paste it here (it stays hidden while you paste).")
    token, bot_username = _ask_bot_token()

    print("\n  Only the Telegram accounts you name here can use the bot.")
    found_id = _find_user_id(token, bot_username) if bot_username else ""
    while True:
        raw_ids = found_id or _prompt_required(
            "Authorized User IDs",
            hint="Your Telegram user ID(s), comma-separated. Find yours via @userinfobot",
        )
        found_id = ""
        error = _validate_allowed_users(raw_ids)
        if error:
            print(f"  Error: {error}")
        else:
            break

    # Normalize: strip whitespace around commas
    authorized_user_ids = ",".join(p.strip() for p in raw_ids.split(",") if p.strip())

    # ------------------------------------------------------------------
    # [2/3] Gemini AI Authentication
    # ------------------------------------------------------------------
    print("\n[2/3] Gemini AI Authentication")
    print("-" * 40)
    print("  How do you want to use Gemini AI?")
    print("    1) Gemini API key     (recommended: make one for free at aistudio.google.com/apikey)")
    print("    2) Antigravity OAuth  (Google no longer answers this for personal accounts, and doesn't allow it in other apps)")
    print("    3) Gemini CLI OAuth   (Google ended it for personal accounts; work accounts may still have it)")
    print("    4) Setup Later        (skip: add a key or another AI with /aimodel in Telegram)")

    gemini_auth_mode = "antigravity"
    google_oauth_enabled = "true"
    google_api_key = ""
    google_oauth_client_id = ""
    google_oauth_client_secret = ""
    do_oauth_later = False
    while True:
        choice = input("  Choice [1]: ").strip() or "1"
        if choice == "2":
            gemini_auth_mode = "antigravity"
            google_oauth_enabled = "true"
            google_api_key = ""
            google_oauth_client_id = ""
            google_oauth_client_secret = ""
            print("  Antigravity OAuth selected.")
            break
        elif choice == "3":
            gemini_auth_mode = "gemini-cli"
            google_oauth_enabled = "true"
            google_api_key = ""
            google_oauth_client_id = ""
            google_oauth_client_secret = ""
            print("  Gemini CLI OAuth selected.")
            break
        elif choice == "1":
            gemini_auth_mode = "apikey"
            google_oauth_enabled = "false"
            google_api_key = _prompt_optional(
                "Gemini API key",
                hint="Make one at aistudio.google.com/apikey, or press Enter to add it later with /aimodel in Telegram",
                default="",
                secret=True,
            )
            do_oauth_later = not google_api_key
            break
        elif choice == "4":
            do_oauth_later = True
            gemini_auth_mode = "antigravity"
            google_oauth_enabled = "true"
            google_api_key = ""
            google_oauth_client_id = ""
            google_oauth_client_secret = ""
            print("  Skipping authentication setup.")
            print("  Add a Gemini key or another AI later with /aimodel in Telegram.")
            break
        else:
            print("  Please enter 1, 2, 3, or 4.")

    print("\n  Optional: NVIDIA NIM AI Fallback")
    print("  Falls back to an NVIDIA-hosted model when Gemini's quota is exhausted.")
    nvidia_api_key = ""
    ai_provider_order = "gemini,nvidia"
    configure_nvidia = input("  Configure now? [y/N]: ").strip().lower()
    if configure_nvidia in ("y", "yes"):
        nvidia_api_key = _prompt_required(
            "NVIDIA API Key",
            hint="Get from build.nvidia.com (NIM). Keys start with nvapi-",
            secret=True,
        )
        if nvidia_api_key and not nvidia_api_key.startswith("nvapi-"):
            print(
                "  ⚠  This doesn't look like a typical NVIDIA key "
                "(expected to start with 'nvapi-') — saving it anyway."
            )
    else:
        print(
            "  Skipped. Configure later with 'pdagent configure', /setnvidiakey in "
            "Telegram, or the NVIDIA_API_KEY env var."
        )

    print("\n  Optional: your own AI model (Ollama, LM Studio or any OpenAI-compatible server)")
    print("  Lets the bot use a model you run yourself, with no Gemini or NVIDIA account.")
    local_ai_base_url = ""
    local_ai_model = ""
    local_ai_api_key = ""
    if input("  Configure now? [y/N]: ").strip().lower() in ("y", "yes"):
        from pocket_desk_agent import ai_providers as local_ai

        while True:
            local_ai_base_url = _prompt_optional(
                "Server address", hint="Ollama: http://localhost:11434/v1, LM Studio: http://localhost:1234/v1",
                default=local_ai.DEFAULT_BASE_URL,
            )
            error = local_ai.validate_base_url(local_ai_base_url)
            if not error:
                break
            print(f"  Error: {error}")
        local_ai_base_url = local_ai.normalize_base_url(local_ai_base_url)
        found, error = local_ai.list_models(local_ai_base_url)
        if found:
            print("  Models on that server: " + ", ".join(found[:15]))
        elif error:
            print(f"  Couldn't list models there ({error}). You can still type the name.")
        local_ai_model = _prompt_optional("Model name", hint="e.g. qwen3.8:27b", default=found[0] if found else "")
        local_ai_api_key = _prompt_optional("API key", hint="Only if the server needs one", default="", secret=True)
        if local_ai_model:
            ai_provider_order += ",local"
    else:
        print("  Skipped. Set it later with 'pdagent configure' or /aimodel local in Telegram.")
    print("  OpenAI, Claude and OpenRouter keys can be added later with 'pdagent configure' or /aimodel.")

    # ------------------------------------------------------------------
    # [3/3] Optional Settings
    # ------------------------------------------------------------------
    print("\n[3/3] Optional Settings")
    print("-" * 40)

    telegram_bot_username = bot_username or _prompt_optional(
        "Telegram Bot Username",
        hint="Your bot's @username (without the @ symbol)",
    )

    # Approved directories are the file-system security boundary.
    print("\n  Approved Directories — the bot's file-system SECURITY BOUNDARY.")
    print("  The bot can ONLY read, write, and browse inside these paths.")
    print("  Everything outside is blocked, regardless of the command used.")
    while True:
        approved_directories_raw = _prompt_optional(
            "Approved Directories",
            hint=(
                "Comma-separated absolute paths "
                "(e.g. C:\\Projects,C:\\Users\\you\\Downloads). "
                "Default: your entire home folder."
            ),
            default=str(Path.home()),
        )
        _, dir_warnings = _validate_directories(approved_directories_raw)
        for w in dir_warnings:
            print(w)
        # Only re-prompt if the list is completely empty
        if dir_warnings and dir_warnings[0].startswith("At least"):
            continue
        approved_directories = ",".join(
            p.strip() for p in approved_directories_raw.split(",") if p.strip()
        )
        break

    claude_default_repo_path = _prompt_optional(
        "Default Projects Directory",
        hint=(
            "Folder where your code repositories are located. "
            "This is also automatically added to the approved sandbox at runtime."
        ),
        default=str(Path.home() / "Documents"),
    )
    dropbox_access_token = _prompt_optional(
        "Dropbox Access Token",
        hint="Only needed for large file uploads via Dropbox",
        secret=True,
    )

    print("\n  Optional: Smart Plug / Auto Battery Management")
    print("  Auto-manages a Qubo Smart Plug 10A based on your laptop's battery %.")
    print("  Requires your Qubo app login (email + password).")
    smart_plug_fields = {
        "qubo_username": "",
        "qubo_password": "",
        "qubo_device_name": "Smart Plug 10A",
        "battery_high_threshold": "85",
        "battery_low_threshold": "15",
        "battery_poll_interval": "300",
    }
    configure_smart_plug = input("  Configure now? [y/N]: ").strip().lower()
    if configure_smart_plug in ("y", "yes"):
        smart_plug_fields = _prompt_smart_plug_fields()
    else:
        print(
            "  Skipped. Configure later with 'pdagent configure', or set "
            "QUBO_USERNAME / QUBO_PASSWORD / QUBO_DEVICE_NAME env vars."
        )

    # ------------------------------------------------------------------
    # Write credentials file
    # ------------------------------------------------------------------
    cred_parser = configparser.ConfigParser(interpolation=None)
    cred_parser["default"] = {
        "telegram_bot_token": token,
        "google_api_key": google_api_key,
        "google_oauth_client_id": google_oauth_client_id,
        "google_oauth_client_secret": google_oauth_client_secret,
        "dropbox_access_token": dropbox_access_token,
        "qubo_username": smart_plug_fields["qubo_username"],
        "qubo_password": smart_plug_fields["qubo_password"],
        "nvidia_api_key": nvidia_api_key,
        "local_ai_api_key": local_ai_api_key,
    }
    # Keys this wizard doesn't ask for (added later with /aimodel) are kept.
    old_cred, old_cfg = _read_existing_parsers()
    for key in _KEPT_BY_FULL_WIZARD["credentials"]:
        value = old_cred.get("default", key, fallback="")
        if value:
            cred_parser["default"][key] = value
    _write_credentials_file(cred_parser)

    # Restrict permissions on Unix (no-op on Windows)
    if os.name != "nt":
        os.chmod(credentials_path(), 0o600)

    # ------------------------------------------------------------------
    # Write config file
    # ------------------------------------------------------------------
    cfg_parser = configparser.ConfigParser(interpolation=None)
    cfg_parser["bot"] = {
        "authorized_user_ids": authorized_user_ids,
        "telegram_bot_username": telegram_bot_username,
        "approved_directories": approved_directories,
        "gemini_auth_mode": gemini_auth_mode,
        "google_oauth_enabled": google_oauth_enabled,
        "gemini_model": DEFAULT_GEMINI_MODEL,
        "nvidia_model": DEFAULT_NVIDIA_MODEL,
        "ai_provider_order": ai_provider_order,
        "local_ai_base_url": local_ai_base_url,
        "local_ai_model": local_ai_model,
        "max_tokens_per_request": "8000",
        "system_prompt": "",
        "google_project_id": "",
    }
    cfg_parser["features"] = {
        "upload_expiry_time": "1h",
        "claude_default_repo_path": claude_default_repo_path,
        "auto_update_enabled": "true",
        "auto_update_interval_minutes": "60",
        "log_level": "INFO",
    }
    cfg_parser["smartplug"] = {
        "qubo_device_name": smart_plug_fields["qubo_device_name"],
        "battery_high_threshold": smart_plug_fields["battery_high_threshold"],
        "battery_low_threshold": smart_plug_fields["battery_low_threshold"],
        "battery_poll_interval": smart_plug_fields["battery_poll_interval"],
    }
    for section in ("bot", "features", "remote"):
        for key in _KEPT_BY_FULL_WIZARD[section]:
            value = old_cfg.get(section, key, fallback="")
            if value:
                if not cfg_parser.has_section(section):
                    cfg_parser[section] = {}
                cfg_parser[section][key] = value
    # A provider whose key was kept stays in the order it was tried in.
    order = [p for p in cfg_parser["bot"]["ai_provider_order"].split(",") if p]
    for key in _KEPT_BY_FULL_WIZARD["credentials"]:
        if not key.endswith("_api_key"):
            continue
        provider = key.removesuffix("_api_key")
        if cred_parser["default"].get(key) and provider not in order:
            order.append(provider)
    cfg_parser["bot"]["ai_provider_order"] = ",".join(order)
    write_config_file(config_path(), cfg_parser)

    # ------------------------------------------------------------------
    # Success message
    # ------------------------------------------------------------------
    print("\nConfiguration saved:")
    print(f"  {config_path()}")
    cred_perm = "permissions: 600" if os.name != "nt" else "created"
    print(f"  {credentials_path()}  ({cred_perm})")
    _note_implicit_repo_path(cfg_parser)

    if google_oauth_enabled == "true" and not do_oauth_later:
        _auto_oauth_login(auth_mode=gemini_auth_mode)

    _configure_windows_startup()

    print("  Start the bot with: pdagent start\n")


# ---------------------------------------------------------------------------
# Selective update — patch individual fields in the existing config files
# ---------------------------------------------------------------------------

def _read_existing_parsers() -> tuple[configparser.ConfigParser, configparser.ConfigParser]:
    """Load the current credentials and config files into two ConfigParser objects."""
    cred_parser = read_ini(existing_app_path("credentials"))
    cfg_parser = read_ini(existing_app_path("config"))

    # Ensure expected sections exist so setters never KeyError
    if not cred_parser.has_section("default"):
        cred_parser["default"] = {}
    for section in ("bot", "features", "smartplug"):
        if not cfg_parser.has_section(section):
            cfg_parser[section] = {}

    return cred_parser, cfg_parser


def read_config(path: Path) -> configparser.ConfigParser:
    """The config file as it is, with a [bot] section to write to."""
    parser = read_ini(path)
    if not parser.has_section("bot"):
        parser.add_section("bot")
    return parser


def write_config_file(path: Path, parser: configparser.ConfigParser) -> None:
    """Write the INI config atomically (a crash must not truncate it)."""
    text = _with_kept_comments(path, parser)
    if text is None:
        buffer = io.StringIO()
        buffer.write("# Pocket Desk Agent — configuration\n")
        buffer.write("# Edit values here and restart the bot to apply changes.\n\n")
        parser.write(buffer)
        text = buffer.getvalue()
    write_private_text(path, text)


def _with_kept_comments(path: Path, parser: configparser.ConfigParser) -> str | None:
    """The file's own text with only the changed values replaced.

    People write notes in this file, and a plain write would drop them. None
    when the file is new, or when the result wouldn't say exactly what
    ``parser`` says.
    """
    try:
        old_text = path.read_text(encoding="utf-8-sig")
        old = read_ini(path)
    except (OSError, UnicodeDecodeError, configparser.Error):
        return None

    def line_for(key: str, value: str) -> str:
        return f"{key} = {value}".rstrip().replace("\n", "\n\t")

    lines: list[str] = []
    section = ""
    done: set[tuple[str, str]] = set()
    ends: dict[str, int] = {}  # where a section's last setting is
    skipping = False
    for line in old_text.splitlines():
        stripped = line.strip()
        if skipping and stripped and line[0].isspace():
            continue  # the rest of a value that was replaced
        skipping = False
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
        elif stripped and stripped[0] not in "#;" and not line[0].isspace():
            key = parser.optionxform(re.split(r"[=:]", stripped, maxsplit=1)[0].strip())
            value = parser.get(section, key, fallback=None)
            if value is None or (section, key) in done:
                skipping = True
                continue
            done.add((section, key))
            if value != old.get(section, key, fallback=None):
                skipping = True
                line = line_for(key, value)
        elif not stripped or stripped[0] in "#;":
            lines.append(line)
            continue
        lines.append(line)
        ends[section] = len(lines)
    for name in sorted(parser.sections(), key=lambda name: -ends.get(name, -1)):
        new = [line_for(key, value) for key, value in parser[name].items() if (name, key) not in done]
        if name in ends:
            lines[ends[name]:ends[name]] = new
        elif new:
            lines += ["", f"[{name}]", *new]
    text = "\n".join(lines).rstrip() + "\n"

    check = configparser.ConfigParser(interpolation=None)
    try:
        check.read_string(text)
    except configparser.Error:
        return None
    wanted = {name: dict(parser[name]) for name in parser.sections() if parser[name]}
    return text if {name: dict(check[name]) for name in check.sections() if check[name]} == wanted else None


def _write_credentials_file(cred_parser: configparser.ConfigParser) -> None:
    write_credentials(credentials_path(), cred_parser)


def write_credentials(path: Path, cred_parser: configparser.ConfigParser) -> None:
    """Write the credentials file atomically with owner-only permissions."""
    buffer = io.StringIO()
    buffer.write("# Pocket Desk Agent — credentials\n")
    buffer.write("# Keep this file private. Do not share or commit it.\n\n")
    cred_parser.write(buffer)
    write_private_text(path, buffer.getvalue())


def _write_parsers(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Write both parsers back to their canonical paths."""
    ensure_app_dir()

    _write_credentials_file(cred_parser)

    if os.name != "nt":
        os.chmod(credentials_path(), 0o600)

    write_config_file(config_path(), cfg_parser)

    print("\nConfiguration updated:")
    print(f"  {config_path()}")
    cred_perm = "permissions: 600" if os.name != "nt" else "updated"
    print(f"  {credentials_path()}  ({cred_perm})")
    print("  Restart the bot with: pdagent restart\n")


def _update_authorized_user_ids(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the authorized user IDs."""
    current = cfg_parser.get("bot", "authorized_user_ids", fallback="")
    print(f"\n  Current value: {current or '(not set)'}")
    while True:
        raw_ids = _prompt_required(
            "New Authorized User IDs",
            hint="Comma-separated Telegram user IDs. Find yours via @userinfobot",
        )
        error = _validate_allowed_users(raw_ids)
        if error:
            print(f"  Error: {error}")
        else:
            break
    cfg_parser["bot"]["authorized_user_ids"] = ",".join(
        p.strip() for p in raw_ids.split(",") if p.strip()
    )
    _write_parsers(cred_parser, cfg_parser)


def _update_approved_directories(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """
    Interactive sub-menu to add, remove, or replace approved directories.

    Approved directories are the bot's complete file-system security boundary.
    Every read/write/browse operation is confined to these paths at runtime.
    FileManager also silently appends CLAUDE_DEFAULT_REPO_PATH to this list,
    which is surfaced as a note after saving.
    """
    current_raw = cfg_parser.get("bot", "approved_directories", fallback=str(Path.home()))
    current_paths = [p.strip() for p in current_raw.split(",") if p.strip()]
    changed = False

    while True:
        print("\n  Approved directories — the bot's file-system SECURITY BOUNDARY:")
        print("  The bot can ONLY read/write/browse files within these paths.\n")
        for i, p in enumerate(current_paths, 1):
            mark = "\u2713 exists" if Path(p).exists() else "\u2717 not found"
            print(f"    {i}. {p}  [{mark}]")
        print()
        print("    A) Add a directory")
        print("    R) Remove a directory")
        print("    S) Set all  (replace entire list at once)")
        print("    D) Done     (save changes)")
        print("    Q) Cancel   (discard changes)")
        print()

        sub = input("  Choice: ").strip().lower()

        if sub == "q":
            if changed:
                undo = input("  Discard unsaved changes? [y/N]: ").strip().lower()
                if undo in ("y", "yes"):
                    print("  Changes discarded.")
                    return
                continue
            print("  No changes made.")
            return

        elif sub == "d":
            if not changed:
                print("  No changes to save.")
                return
            break  # proceed to write

        elif sub == "a":
            new_dir = _prompt_required(
                "Path to add",
                hint="Absolute directory path to add to the approved sandbox",
            )
            try:
                p = Path(os.path.expandvars(new_dir)).expanduser().resolve()
                if not p.exists():
                    print(
                        f"  \u26a0  Warning: {p} does not exist — "
                        "it will be ignored at runtime."
                    )
                elif not p.is_dir():
                    print(
                        f"  \u26a0  Warning: {p} is not a directory — "
                        "it will be rejected at runtime."
                    )
                str_p = str(p)
                if str_p not in current_paths:
                    current_paths.append(str_p)
                    changed = True
                    print(f"  \u2713 Added: {p}")
                else:
                    print(f"  Already in list: {p}")
            except Exception as exc:
                print(f"  Error resolving path: {exc}")

        elif sub == "r":
            if not current_paths:
                print("  No directories in the list.")
                continue
            if len(current_paths) == 1:
                print(
                    "  Cannot remove the only directory — "
                    "at least one approved path is required."
                )
                continue
            idx_raw = input(
                f"  Remove which? (1-{len(current_paths)}, or Enter to cancel): "
            ).strip()
            if not idx_raw:
                continue
            if idx_raw.isdigit():
                idx = int(idx_raw) - 1
                if 0 <= idx < len(current_paths):
                    removed = current_paths.pop(idx)
                    changed = True
                    print(f"  \u2713 Removed: {removed}")
                else:
                    print(f"  Invalid number. Enter 1-{len(current_paths)}.")
            else:
                print("  Please enter a number.")

        elif sub == "s":
            new_raw = _prompt_required(
                "New directory list",
                hint=(
                    "Comma-separated absolute paths — this REPLACES the current list. "
                    "Example: C:\\Projects,C:\\Users\\you\\Downloads"
                ),
            )
            _, dir_warnings = _validate_directories(new_raw)
            for w in dir_warnings:
                print(w)
            if dir_warnings and dir_warnings[0].startswith("At least"):
                continue  # empty list — re-prompt
            current_paths = [p.strip() for p in new_raw.split(",") if p.strip()]
            changed = True
            print("  \u2713 List replaced.")

        else:
            print("  Please enter A, R, S, D, or Q.")

    cfg_parser["bot"]["approved_directories"] = ",".join(current_paths)
    _write_parsers(cred_parser, cfg_parser)
    _note_implicit_repo_path(cfg_parser)


def _update_bot_token(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the Telegram bot token."""
    current = cred_parser.get("default", "telegram_bot_token", fallback="")
    print(f"\n  Current value: {_mask(current) if current else '(not set)'}")
    print("  Copy the new token from @BotFather on Telegram.")
    new_token, username = _ask_bot_token("New Telegram Bot Token")
    cred_parser["default"]["telegram_bot_token"] = new_token
    if username:
        cfg_parser["bot"]["telegram_bot_username"] = username
    _write_parsers(cred_parser, cfg_parser)


def _update_gemini_auth(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the Gemini authentication mode."""
    current_mode = cfg_parser.get("bot", "gemini_auth_mode", fallback="antigravity")
    print(f"\n  Current auth mode: {current_mode}")
    print("  How do you want to use Gemini AI?")
    print("    1) Gemini API key     (recommended: make one for free at aistudio.google.com/apikey)")
    print("    2) Antigravity OAuth  (Google no longer answers this for personal accounts, and doesn't allow it in other apps)")
    print("    3) Gemini CLI OAuth   (Google ended it for personal accounts; work accounts may still have it)")

    google_api_key = ""
    gemini_auth_mode = current_mode
    google_oauth_enabled = "true"

    while True:
        choice = input("  Choice (or Enter to cancel): ").strip()
        if not choice:
            print("  Auth mode unchanged.")
            return
        if choice == "2":
            gemini_auth_mode = "antigravity"
            google_oauth_enabled = "true"
            google_api_key = ""
            print("  Antigravity OAuth selected.")
            break
        elif choice == "3":
            gemini_auth_mode = "gemini-cli"
            google_oauth_enabled = "true"
            google_api_key = ""
            print("  Gemini CLI OAuth selected.")
            break
        elif choice == "1":
            gemini_auth_mode = "apikey"
            google_oauth_enabled = "false"
            google_api_key = _prompt_required(
                "Google API Key",
                hint="Make one at aistudio.google.com/apikey",
                secret=True,
            )
            break
        else:
            print("  Please enter 1, 2, or 3 (or press Enter to cancel).")

    cfg_parser["bot"]["gemini_auth_mode"] = gemini_auth_mode
    cfg_parser["bot"]["google_oauth_enabled"] = google_oauth_enabled
    cred_parser["default"]["google_api_key"] = google_api_key
    _write_parsers(cred_parser, cfg_parser)

    if google_oauth_enabled == "true":
        redo_login = input("  Re-run browser OAuth login now? [y/N]: ").strip().lower()
        if redo_login in ("y", "yes"):
            _auto_oauth_login(auth_mode=gemini_auth_mode)


def _update_bot_username(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the Telegram bot username."""
    current = cfg_parser.get("bot", "telegram_bot_username", fallback="")
    print(f"\n  Current value: {current or '(not set)'}")
    new_val = _prompt_optional(
        "New Telegram Bot Username",
        hint="Your bot's @username (without the @ symbol)",
        default=current,
    )
    cfg_parser["bot"]["telegram_bot_username"] = new_val
    _write_parsers(cred_parser, cfg_parser)


def _update_projects_directory(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the default projects directory."""
    current = cfg_parser.get(
        "features", "claude_default_repo_path", fallback=str(Path.home() / "Documents")
    )
    print(f"\n  Current value: {current}")
    print(
        "  This path is also automatically added to the approved sandbox at runtime,\n"
        "  even if not listed in Approved Directories."
    )
    new_val = _prompt_optional(
        "New Default Projects Directory",
        hint="Folder where your code repositories are located",
        default=current,
    )
    cfg_parser["features"]["claude_default_repo_path"] = new_val
    _write_parsers(cred_parser, cfg_parser)
    _note_implicit_repo_path(cfg_parser)


def _update_dropbox_token(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the Dropbox access token."""
    current = cred_parser.get("default", "dropbox_access_token", fallback="")
    print(f"\n  Current value: {_mask(current) if current else '(not set)'}")
    new_val = _prompt_optional(
        "New Dropbox Access Token",
        hint="Only needed for large file uploads via Dropbox",
        default=current,
        secret=True,
    )
    cred_parser["default"]["dropbox_access_token"] = new_val
    _write_parsers(cred_parser, cfg_parser)


def _update_smart_plug(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update Qubo smart plug credentials and battery thresholds."""
    current_username = cred_parser.get("default", "qubo_username", fallback="")
    current_password = cred_parser.get("default", "qubo_password", fallback="")
    current_device = cfg_parser.get("smartplug", "qubo_device_name", fallback="Smart Plug 10A")
    current_high = cfg_parser.get("smartplug", "battery_high_threshold", fallback="85")
    current_low = cfg_parser.get("smartplug", "battery_low_threshold", fallback="15")
    current_interval = cfg_parser.get("smartplug", "battery_poll_interval", fallback="300")

    print(f"\n  Current Qubo Username  : {current_username or '(not set)'}")
    print(f"  Current Qubo Password  : {_mask(current_password) if current_password else '(not set)'}")
    print(f"  Current Device Name    : {current_device}")
    print(f"  Current High Threshold : {current_high}%")
    print(f"  Current Low Threshold  : {current_low}%")
    print(f"  Current Poll Interval  : {current_interval}s")

    fields = _prompt_smart_plug_fields(
        default_username=current_username,
        default_password=current_password,
        default_device=current_device,
        default_high=current_high,
        default_low=current_low,
        default_interval=current_interval,
    )

    cred_parser["default"]["qubo_username"] = fields["qubo_username"]
    cred_parser["default"]["qubo_password"] = fields["qubo_password"]
    if not cfg_parser.has_section("smartplug"):
        cfg_parser.add_section("smartplug")
    cfg_parser["smartplug"]["qubo_device_name"] = fields["qubo_device_name"]
    cfg_parser["smartplug"]["battery_high_threshold"] = fields["battery_high_threshold"]
    cfg_parser["smartplug"]["battery_low_threshold"] = fields["battery_low_threshold"]
    cfg_parser["smartplug"]["battery_poll_interval"] = fields["battery_poll_interval"]
    _write_parsers(cred_parser, cfg_parser)
    print(
        "\n  ℹ  These can also be set via environment variables instead:\n"
        "     QUBO_USERNAME, QUBO_PASSWORD, QUBO_DEVICE_NAME,\n"
        "     BATTERY_HIGH_THRESHOLD, BATTERY_LOW_THRESHOLD, BATTERY_POLL_INTERVAL\n"
        "  Run /autobattery off then /autobattery on in Telegram to apply changes."
    )


def _update_nvidia_fallback(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Prompt for and update the NVIDIA fallback key, model, and provider order."""
    current_key = cred_parser.get("default", "nvidia_api_key", fallback="")
    current_model = cfg_parser.get("bot", "nvidia_model", fallback=DEFAULT_NVIDIA_MODEL)
    current_model = RETIRED_NVIDIA_MODELS.get(current_model.strip().lower(), current_model)
    current_order = cfg_parser.get("bot", "ai_provider_order", fallback="gemini,nvidia")

    print(f"\n  Current NVIDIA API Key : {_mask(current_key) if current_key else '(not set)'}")
    print(f"  Current NVIDIA Model   : {current_model}")
    print(f"  Current Provider Order : {current_order}")

    new_key = _prompt_optional(
        "New NVIDIA API Key",
        hint="Get from build.nvidia.com (NIM). Keys start with nvapi-. Enter to keep current.",
        default=current_key,
        secret=True,
    )
    if new_key and not new_key.startswith("nvapi-"):
        print(
            "  ⚠  This doesn't look like a typical NVIDIA key "
            "(expected to start with 'nvapi-') — saving it anyway."
        )
    new_model = _prompt_optional(
        "New NVIDIA Model",
        hint=f"e.g. {DEFAULT_NVIDIA_MODEL}",
        default=current_model,
    )
    while True:
        new_order_raw = _prompt_optional(
            "New Provider Order",
            hint="Comma-separated, e.g. gemini,nvidia,local or local,gemini",
            default=current_order,
        )
        error = _validate_provider_order(new_order_raw)
        if error:
            print(f"  Error: {error}")
            continue
        break
    new_order = ",".join(p.strip().lower() for p in new_order_raw.split(",") if p.strip())

    cred_parser["default"]["nvidia_api_key"] = new_key
    cfg_parser["bot"]["nvidia_model"] = new_model
    cfg_parser["bot"]["ai_provider_order"] = new_order
    _write_parsers(cred_parser, cfg_parser)


def _update_local_model(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Point the bot at your own model on any OpenAI-compatible server."""
    from pocket_desk_agent import ai_providers as local_ai

    current_url = cfg_parser.get("bot", "local_ai_base_url", fallback=local_ai.DEFAULT_BASE_URL)
    current_model = cfg_parser.get("bot", "local_ai_model", fallback="")
    current_key = cred_parser.get("default", "local_ai_api_key", fallback="")
    print("\n  Your own model: any server that speaks the OpenAI chat format, such as")
    print("  Ollama (http://localhost:11434/v1) or LM Studio (http://localhost:1234/v1).")
    print(f"  Current address : {current_url}")
    print(f"  Current model   : {current_model or '(not set)'}")
    print(f"  Current API key : {_mask(current_key) if current_key else '(none)'}")
    while True:
        url = _prompt_optional("Server address", hint="Enter to keep current", default=current_url)
        error = local_ai.validate_base_url(url)
        if error:
            print(f"  Error: {error}")
            continue
        break
    url = local_ai.normalize_base_url(url)
    found, error = local_ai.list_models(url, current_key)
    if found:
        print("  Models on that server: " + ", ".join(found[:15]))
    elif error:
        print(f"  Couldn't list models there ({error}). You can still type the name.")
    model = _prompt_optional("Model name", hint="e.g. qwen3.8:27b. A - turns it off.", default=current_model)
    key = _prompt_optional("API key", hint="Only if the server needs one. Enter to keep current.", default=current_key, secret=True)
    if not cred_parser.has_section("default"):
        cred_parser["default"] = {}
    if not cfg_parser.has_section("bot"):
        cfg_parser["bot"] = {}
    cfg_parser["bot"]["local_ai_base_url"] = url
    cfg_parser["bot"]["local_ai_model"] = model.strip()
    cred_parser["default"]["local_ai_api_key"] = key.strip()
    order = [p.strip() for p in cfg_parser.get("bot", "ai_provider_order", fallback="gemini,nvidia").split(",") if p.strip()]
    if model.strip() and "local" not in order:
        order.append("local")
        cfg_parser["bot"]["ai_provider_order"] = ",".join(order)
        print("  Added 'local' to the end of the provider order; change it with /aiprovider.")
    _write_parsers(cred_parser, cfg_parser)


def _update_cloud_providers(
    cred_parser: configparser.ConfigParser,
    cfg_parser: configparser.ConfigParser,
) -> None:
    """Set the API key and model for OpenAI, Claude or OpenRouter."""
    from pocket_desk_agent import ai_providers

    choices = ["openai", "anthropic", "openrouter"]
    for i, provider in enumerate(choices, start=1):
        spec = ai_providers.PROVIDERS[provider]
        has_key = bool(cred_parser.get("default", f"{spec.ini_prefix}_api_key", fallback=""))
        print(f"  {i}) {spec.label}{' (key saved)' if has_key else ''}")
    picked = input("  Which one? [1-3, Enter to cancel]: ").strip()
    if picked not in ("1", "2", "3"):
        return
    provider = choices[int(picked) - 1]
    spec = ai_providers.PROVIDERS[provider]
    current_key = cred_parser.get("default", f"{spec.ini_prefix}_api_key", fallback="")
    current_model = cfg_parser.get("bot", f"{spec.ini_prefix}_model", fallback=spec.default_model)
    key = _prompt_optional(
        f"{spec.label} API key", hint=f"Get one at {spec.key_url}. Enter to keep current.",
        default=current_key, secret=True,
    )
    key = "" if key.strip() == "-" else key.strip()
    model = _prompt_optional(f"{spec.label} model", hint=f"e.g. {spec.default_model}", default=current_model)
    if not cred_parser.has_section("default"):
        cred_parser["default"] = {}
    if not cfg_parser.has_section("bot"):
        cfg_parser["bot"] = {}
    cred_parser["default"][f"{spec.ini_prefix}_api_key"] = key
    cfg_parser["bot"][f"{spec.ini_prefix}_model"] = model.strip()
    order = [p.strip() for p in cfg_parser.get("bot", "ai_provider_order", fallback="gemini,nvidia,local").split(",") if p.strip()]
    if key and provider not in order:
        order.append(provider)
        print(f"  Added '{provider}' to the end of the provider order; change it with /aiprovider.")
    if not key:
        order = [p for p in order if p != provider]
    cfg_parser["bot"]["ai_provider_order"] = ",".join(order) or "gemini"
    _write_parsers(cred_parser, cfg_parser)


# Menu items: (label shown to user, handler function)
_SELECTIVE_MENU: list[tuple[str, object]] = [
    ("Authorized User IDs        — who can control this bot", _update_authorized_user_ids),
    ("Approved Directories       — file-system security sandbox", _update_approved_directories),
    ("Telegram Bot Token         — bot credential from @BotFather", _update_bot_token),
    ("Gemini Auth Mode           — OAuth vs API key", _update_gemini_auth),
    ("NVIDIA AI Fallback         — API key, model, and provider order", _update_nvidia_fallback),
    ("Your Own / Local AI Model  — Ollama, LM Studio or any OpenAI-compatible server", _update_local_model),
    ("OpenAI, Claude, OpenRouter — API key and model", _update_cloud_providers),
    ("Telegram Bot Username      — your bot's @username", _update_bot_username),
    ("Default Projects Directory — used by /build, /getapk, /claudecli and similar", _update_projects_directory),
    ("Dropbox Access Token       — for large file uploads", _update_dropbox_token),
    ("Smart Plug & Auto Battery  — Qubo plug credentials + thresholds", _update_smart_plug),
]


def _run_selective_update() -> None:
    """
    Show a numbered menu of individual settings.

    The user picks the number of the field they want to update,
    enters the new value, and the wizard patches only that field in the
    existing config/credentials files and exits.
    Choosing 'F' runs the full reconfigure wizard.
    Pressing Enter (empty input) or 'Q' exits without changes.
    """
    print("What would you like to update?")
    print("-" * 50)
    for i, (label, _) in enumerate(_SELECTIVE_MENU, start=1):
        print(f"  {i}) {label}")
    print(f"  F) Full reconfigure (re-enter all settings from scratch)")
    print(f"  Q) Quit — no changes")
    print()

    while True:
        choice = input("  Choice: ").strip().lower()
        if not choice or choice == "q":
            print("No changes made.")
            return

        if choice == "f":
            confirm = input(
                "  This will overwrite ALL current settings. Continue? [y/N]: "
            ).strip().lower()
            if confirm in ("y", "yes"):
                _run_full_wizard()
            else:
                print("  Full reconfigure cancelled.")
            return

        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(_SELECTIVE_MENU):
                _, handler = _SELECTIVE_MENU[idx]
                cred_parser, cfg_parser = _read_existing_parsers()
                handler(cred_parser, cfg_parser)  # type: ignore[operator]
                return

        print(f"  Please enter a number between 1 and {len(_SELECTIVE_MENU)}, F, or Q.")


# ---------------------------------------------------------------------------
# Public wizard entry point
# ---------------------------------------------------------------------------

def run_configure_wizard(reconfigure: bool = False) -> None:
    """
    Interactive setup wizard.

    Args:
        reconfigure: If False, exits silently when config already exists
                     (used for auto-detect on first run).
                     If True, shows current config and offers a selective
                     update menu or full reconfigure (used by 'pdagent configure').
    """
    if not reconfigure and has_config():
        return

    if sys.stdin is None:
        raise SystemExit(
            "Pocket Desk Agent isn't set up yet, and the setup asks questions, so it needs a terminal window. "
            f"Run: pdagent configure (or put the settings in {dotenv_path()})."
        )

    print("\n=== Pocket Desk Agent — Configuration Setup ===\n")

    if reconfigure and has_config():
        _show_current_config()
        _run_selective_update()
        return

    # Fresh install: run the full wizard
    _run_full_wizard()


def persist_approved_directories(dirs: list) -> None:
    """Write a new APPROVED_DIRECTORIES list to the INI config file.

    Updates [bot] approved_directories as a comma-separated string.
    Creates the config file with minimal content if it doesn't exist yet.
    """
    path = config_path()
    parser = read_config(path)
    parser.set("bot", "approved_directories", ",".join(str(d) for d in dirs))
    write_config_file(path, parser)
