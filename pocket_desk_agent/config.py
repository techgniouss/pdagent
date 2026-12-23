"""Configuration management.

Config values are loaded via the ``load()`` classmethod so that:
  1. Tests can call ``Config.load()`` after patching os.environ.
  2. The configure wizard can reload after writing new files.
  3. Import-time side-effects are limited to the initial load.
"""

import logging
import os
from datetime import date
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values, load_dotenv

from pocket_desk_agent import model_state
from pocket_desk_agent.constants import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_NVIDIA_MODEL,
    DEFAULT_NVIDIA_VISION_MODEL,
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    RETIRED_ANTHROPIC_MODELS,
    RETIRED_GEMINI_MODELS,
    RETIRED_NVIDIA_MODELS,
    RETIRED_OPENAI_MODELS,
)

# Load INI-based config/credentials first (new format).
# Uses os.environ.setdefault — never overwrites shell env vars.
# Silent no-op for users who still use .env files.
from pocket_desk_agent.configure import dotenv_path_candidates, load_into_environ, note_env_from_file


def _load_config_files() -> None:
    """Load config values from canonical and legacy app directories."""
    load_into_environ()
    for dotenv_path in dotenv_path_candidates():
        load_dotenv(dotenv_path=dotenv_path, override=False)
        if dotenv_path.is_file():
            for name, value in dotenv_values(dotenv_path).items():
                note_env_from_file(name, value or "")


def _resolve_user_path(raw_path: str, *, default: Path | None = None) -> Path:
    """Resolve user-configured paths without relying on the process cwd."""
    value = raw_path.strip()
    if not value:
        if default is None:
            raise ValueError("Path value is required when no default is supplied.")
        return default

    expanded = Path(os.path.expandvars(value)).expanduser()
    if expanded.is_absolute():
        return expanded

    return (Path.home() / expanded).resolve()


logger = logging.getLogger(__name__)


# {setting: (saved model, the one used instead)} from the last Config.load(),
# so setup_check can tell the user what was swapped.
REPLACED_MODELS: dict[str, tuple[str, str]] = {}


def _migrate_retired_model(name: str, retired: Mapping[str, str | tuple[str, str]], setting: str) -> str:
    """Swap a retired model name (e.g. pinned by an old config file) for its replacement.

    A table entry is the replacement, or (replacement, the day the old model
    is turned off).
    """
    REPLACED_MODELS.pop(setting, None)
    entry = retired.get(name.strip().lower())
    if entry is None:
        return name
    if isinstance(entry, tuple):
        entry, last_day = entry
        if date.today() < date.fromisoformat(last_day):
            return name
    replacement = entry
    REPLACED_MODELS[setting] = (name, replacement)
    logger.warning(
        "%s '%s' has been retired by its provider; using '%s' instead. "
        "Update the setting to silence this warning.",
        setting, name, replacement,
    )
    return replacement


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    """Read an integer environment variable, falling back on invalid values."""
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    if minimum is not None:
        return max(value, minimum)
    return value


def _env_bool(name: str, default: bool, legacy: str = "") -> bool:
    """Read an on/off setting; anything that isn't a clear answer keeps the default."""
    value = (os.getenv(name) or (os.getenv(legacy) if legacy else "") or "").strip().lower()
    if value in ("true", "1", "yes", "y", "on"):
        return True
    if value in ("false", "0", "no", "n", "off", "none", "never", "disable", "disabled"):
        return False
    return default


def _parse_user_ids(raw_value: str) -> list[int]:
    """Parse comma-separated Telegram user IDs, skipping malformed entries."""
    user_ids: list[int] = []
    for item in raw_value.split(","):
        value = item.strip()
        if not value:
            continue
        try:
            user_ids.append(int(value))
        except ValueError:
            continue
    return user_ids


_VALID_AI_PROVIDERS = ("gemini", "nvidia", "local", "openrouter", "openai", "anthropic")
# Tried by default when set up; the paid cloud APIs join the order only when
# the user sets them up (so a key that happens to be in the environment for
# another tool never starts spending by surprise).
_DEFAULT_AI_PROVIDER_ORDER = ("gemini", "nvidia", "local")
_KEYED_CLOUD_PROVIDERS = (
    # (config prefix, default base URL, default model)
    ("OPENROUTER", "https://openrouter.ai/api/v1", DEFAULT_OPENROUTER_MODEL),
    ("OPENAI", "https://api.openai.com/v1", DEFAULT_OPENAI_MODEL),
    ("ANTHROPIC", "https://api.anthropic.com/v1", DEFAULT_ANTHROPIC_MODEL),
)
_RETIRED_CLOUD_MODELS: dict[str, Mapping[str, tuple[str, str]]] = {
    "OPENAI": RETIRED_OPENAI_MODELS,
    "ANTHROPIC": RETIRED_ANTHROPIC_MODELS,
}


def _parse_provider_order(raw_value: str) -> list[str]:
    """Parse a comma-separated AI provider order, dropping unknown tokens
    and de-duplicating while preserving first-occurrence order."""
    order = [p.strip().lower() for p in raw_value.split(",") if p.strip()]
    order = [{"claude": "anthropic"}.get(p, p) for p in order]
    order = [p for p in order if p in _VALID_AI_PROVIDERS]
    order = list(dict.fromkeys(order))
    return order or list(_DEFAULT_AI_PROVIDER_ORDER)


_load_config_files()


REMOTE_TUNNEL_MODES = ("quick", "cloudflare", "tailscale", "tailscale-private")


class Config:
    """Bot configuration.

    All values are read from ``os.environ`` when ``load()`` is called.
    The class is pre-loaded at import time for backward compatibility,
    but callers can re-invoke ``load()`` to pick up changes.
    """

    # These are set by load() — declared here for static analysis.
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_BOT_USERNAME: str = ""
    AUTHORIZED_USER_IDS: list[int] = []
    ALLOW_GROUP_CHATS: bool = False
    GOOGLE_API_KEY: str = ""
    GEMINI_MODEL: str = DEFAULT_GEMINI_MODEL
    # Move to a provider's newest suitable model by itself (see model_lookup).
    AI_AUTO_MODELS: bool = True
    # {setting: model} as configured, before model_state's choices are applied.
    CONFIGURED_MODELS: dict[str, str] = {}
    GOOGLE_OAUTH_ENABLED: bool = True
    GEMINI_AUTH_MODE: str = "antigravity"
    MAX_TOKENS_PER_REQUEST: int = 8000
    SYSTEM_PROMPT: str = ""
    GOOGLE_PROJECT_ID: str | None = None
    APPROVED_DIRECTORIES: list[Path] = []
    CLAUDE_DEFAULT_REPO_PATH: str = ""
    UPLOAD_EXPIRY_TIME: str = "1h"
    AUTO_UPDATE_ENABLED: bool = True
    AUTO_UPDATE_INTERVAL_MINUTES: int = 60
    LOG_LEVEL: str = "INFO"

    # ── NVIDIA AI + provider order ──────────────────────────────────
    NVIDIA_API_KEY: str = ""
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_MODEL: str = DEFAULT_NVIDIA_MODEL
    NVIDIA_VISION_MODEL: str = DEFAULT_NVIDIA_VISION_MODEL
    # ── Your own model on any OpenAI-compatible server (Ollama, LM Studio…) ──
    LOCAL_AI_BASE_URL: str = "http://localhost:11434/v1"
    LOCAL_AI_MODEL: str = ""
    LOCAL_AI_VISION_MODEL: str = ""
    LOCAL_AI_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""
    OPENROUTER_MODEL: str = DEFAULT_OPENROUTER_MODEL
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = DEFAULT_OPENAI_MODEL
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = DEFAULT_ANTHROPIC_MODEL
    ANTHROPIC_BASE_URL: str = "https://api.anthropic.com/v1"
    AI_PROVIDER_ORDER: list[str] = ["gemini", "nvidia", "local"]

    # ── Remote desktop (/remote) ────────────────────────────────────
    REMOTE_ENABLED: bool = True
    REMOTE_AI_TOOLS_ENABLED: bool = True
    REMOTE_BIND_HOST: str = "127.0.0.1"
    REMOTE_IDLE_TIMEOUT_SECS: int = 900
    REMOTE_MAX_SESSION_SECS: int = 14400
    REMOTE_DEFAULT_FPS: int = 10
    REMOTE_JPEG_QUALITY: int = 60
    REMOTE_MAX_WIDTH: int = 1280
    CLOUDFLARED_PATH: str = ""
    # How the phone reaches the PC: "quick" (a new trycloudflare.com link each
    # time, the default), "cloudflare" (your own Cloudflare Tunnel and fixed
    # address), "tailscale" (Tailscale Funnel) or "tailscale-private" (only
    # devices on your tailnet).
    REMOTE_TUNNEL: str = "quick"
    REMOTE_PUBLIC_URL: str = ""
    CLOUDFLARE_TUNNEL_TOKEN: str = ""
    TAILSCALE_PATH: str = ""
    # When the quick link is late or fails, also give a private Tailscale link
    # (only if Tailscale is already set up on this PC).
    REMOTE_TAILSCALE_BACKUP: bool = True
    # Local port for the viewer; 0 picks a free one. A Cloudflare Tunnel needs
    # a fixed port (8765 when this is 0).
    REMOTE_PORT: int = 0
    # A "Remote" button by the chat box while a session runs.
    REMOTE_MENU_BUTTON: bool = True
    # "mss" (default) or "dxcam" (faster on Windows when installed).
    REMOTE_CAPTURE: str = "mss"
    REMOTE_UPLOAD_MAX_MB: int = 100

    # ── Qubo smart plug (/qubo, /autobattery) ───────────────────────
    QUBO_USERNAME: str = ""
    QUBO_PASSWORD: str = ""
    QUBO_DEVICE_NAME: str = "Smart Plug 10A"
    BATTERY_HIGH_THRESHOLD: int = 85   # plug OFF above this % while charging
    BATTERY_LOW_THRESHOLD: int = 15    # plug ON below this % while discharging
    BATTERY_POLL_INTERVAL: int = 300   # seconds between battery checks (5 min)

    @classmethod
    def load(cls) -> None:
        """(Re-)read every config value from ``os.environ``."""
        _load_config_files()
        cls.TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
        cls.TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "")

        cls.AUTHORIZED_USER_IDS = _parse_user_ids(
            os.getenv("AUTHORIZED_USER_IDS") or os.getenv("ALLOWED_USERS", "")
        )

        # Screenshots, clipboard text and remote-viewer links are sent to the
        # chat the command came from, so by default only private chats are served.
        cls.ALLOW_GROUP_CHATS = _env_bool("ALLOW_GROUP_CHATS", False)

        cls.GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")

        cls.GEMINI_MODEL = _migrate_retired_model(
            (
                os.getenv("ANTIGRAVITY_MODEL")
                or os.getenv("GEMINI_MODEL")
                or DEFAULT_GEMINI_MODEL
            ).strip(),
            RETIRED_GEMINI_MODELS,
            "GEMINI_MODEL",
        )

        cls.NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "")
        cls.NVIDIA_BASE_URL = (
            os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1").strip()
            or "https://integrate.api.nvidia.com/v1"
        )
        cls.NVIDIA_MODEL = _migrate_retired_model(
            os.getenv("NVIDIA_MODEL", DEFAULT_NVIDIA_MODEL).strip() or DEFAULT_NVIDIA_MODEL,
            RETIRED_NVIDIA_MODELS,
            "NVIDIA_MODEL",
        )
        cls.NVIDIA_VISION_MODEL = (
            os.getenv("NVIDIA_VISION_MODEL", DEFAULT_NVIDIA_VISION_MODEL).strip()
            or DEFAULT_NVIDIA_VISION_MODEL
        )
        cls.LOCAL_AI_BASE_URL = (
            os.getenv("LOCAL_AI_BASE_URL", "http://localhost:11434/v1").strip() or "http://localhost:11434/v1"
        )
        cls.LOCAL_AI_MODEL = os.getenv("LOCAL_AI_MODEL", "").strip()
        cls.LOCAL_AI_VISION_MODEL = os.getenv("LOCAL_AI_VISION_MODEL", "").strip()
        cls.LOCAL_AI_API_KEY = os.getenv("LOCAL_AI_API_KEY", "").strip()
        # The cloud providers read only Pocket Desk Agent's own settings
        # (PDAGENT_<NAME>_API_KEY in the environment, or ~/.pdagent files),
        # never a generic OPENAI_API_KEY another tool put in the environment.
        for prefix, default_url, default_model in _KEYED_CLOUD_PROVIDERS:
            setattr(cls, f"{prefix}_API_KEY", os.getenv(f"PDAGENT_{prefix}_API_KEY", "").strip())
            setattr(cls, f"{prefix}_MODEL", _migrate_retired_model(
                os.getenv(f"PDAGENT_{prefix}_MODEL", "").strip() or default_model,
                _RETIRED_CLOUD_MODELS.get(prefix, {}),
                f"{prefix}_MODEL",
            ))
            setattr(cls, f"{prefix}_BASE_URL", os.getenv(f"PDAGENT_{prefix}_BASE_URL", "").strip() or default_url)
        cls.AI_AUTO_MODELS = _env_bool("AI_AUTO_MODELS", True)
        cls.CONFIGURED_MODELS = {name: getattr(cls, name) for name in model_state.DEFAULTS}
        choices = model_state.read()
        for name, configured in cls.CONFIGURED_MODELS.items():
            setattr(cls, name, model_state.effective(name, configured, cls.AI_AUTO_MODELS, choices))
        cls.AI_PROVIDER_ORDER = _parse_provider_order(
            os.getenv("AI_PROVIDER_ORDER", ",".join(_DEFAULT_AI_PROVIDER_ORDER))
        )

        cls.GOOGLE_OAUTH_ENABLED = _env_bool("GOOGLE_OAUTH_ENABLED", True, "ANTIGRAVITY_ENABLED")

        # Resolve auth mode: explicit GEMINI_AUTH_MODE takes priority,
        # otherwise derive from legacy GOOGLE_OAUTH_ENABLED / GOOGLE_API_KEY.
        explicit_mode = os.getenv("GEMINI_AUTH_MODE", "").strip().lower()
        if explicit_mode in ("antigravity", "gemini-cli", "apikey"):
            cls.GEMINI_AUTH_MODE = explicit_mode
        elif not cls.GOOGLE_OAUTH_ENABLED and cls.GOOGLE_API_KEY:
            cls.GEMINI_AUTH_MODE = "apikey"
        else:
            cls.GEMINI_AUTH_MODE = "antigravity"

        # Keep GOOGLE_OAUTH_ENABLED in sync for backward compat
        cls.GOOGLE_OAUTH_ENABLED = cls.GEMINI_AUTH_MODE != "apikey"

        cls.MAX_TOKENS_PER_REQUEST = _env_int("MAX_TOKENS_PER_REQUEST", 8000, minimum=1)

        cls.SYSTEM_PROMPT = (
            os.getenv("SYSTEM_PROMPT") or os.getenv("SYSTEM_INSTRUCTION", "")
        )

        cls.GOOGLE_PROJECT_ID = (
            os.getenv("GOOGLE_PROJECT_ID")
            or os.getenv("ANTIGRAVITY_PROJECT_ID")
        )

        approved_dirs_raw = (
            os.getenv("APPROVED_DIRECTORIES")
            or os.getenv("APPROVED_DIRECTORY")
            or str(Path.home())
        )
        cls.APPROVED_DIRECTORIES = [
            _resolve_user_path(path_value, default=Path.home())
            for path_value in approved_dirs_raw.split(",")
            if path_value.strip()
        ]

        default_repo_path = Path.home() / "Documents"
        cls.CLAUDE_DEFAULT_REPO_PATH = str(
            _resolve_user_path(
                os.getenv("CLAUDE_DEFAULT_REPO_PATH")
                or os.getenv("DEFAULT_REPO_PATH", str(default_repo_path)),
                default=default_repo_path,
            )
        )

        cls.UPLOAD_EXPIRY_TIME = os.getenv("UPLOAD_EXPIRY_TIME", "1h")

        cls.AUTO_UPDATE_ENABLED = _env_bool("AUTO_UPDATE_ENABLED", True, "AUTO_UPDATE_CHECK")

        cls.AUTO_UPDATE_INTERVAL_MINUTES = _env_int(
            "AUTO_UPDATE_INTERVAL_MINUTES",
            60,
            minimum=1,
        )

        cls.LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

        # ── Remote desktop ──────────────────────────────────────────
        cls.REMOTE_ENABLED = _env_bool("REMOTE_ENABLED", True)
        cls.REMOTE_AI_TOOLS_ENABLED = _env_bool("REMOTE_AI_TOOLS_ENABLED", True)
        cls.REMOTE_BIND_HOST = os.getenv("REMOTE_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
        try:
            cls.REMOTE_IDLE_TIMEOUT_SECS = max(
                60, int(os.getenv("REMOTE_IDLE_TIMEOUT_SECS", "900"))
            )
        except ValueError:
            cls.REMOTE_IDLE_TIMEOUT_SECS = 900
        try:
            cls.REMOTE_MAX_SESSION_SECS = max(
                600, int(os.getenv("REMOTE_MAX_SESSION_SECS", "14400"))
            )
        except ValueError:
            cls.REMOTE_MAX_SESSION_SECS = 14400
        try:
            cls.REMOTE_DEFAULT_FPS = max(
                2, min(30, int(os.getenv("REMOTE_DEFAULT_FPS", "10")))
            )
        except ValueError:
            cls.REMOTE_DEFAULT_FPS = 10
        try:
            cls.REMOTE_JPEG_QUALITY = max(
                30, min(85, int(os.getenv("REMOTE_JPEG_QUALITY", "60")))
            )
        except ValueError:
            cls.REMOTE_JPEG_QUALITY = 60
        try:
            cls.REMOTE_MAX_WIDTH = max(
                640, min(1920, int(os.getenv("REMOTE_MAX_WIDTH", "1280")))
            )
        except ValueError:
            cls.REMOTE_MAX_WIDTH = 1280
        cls.CLOUDFLARED_PATH = os.getenv("CLOUDFLARED_PATH", "").strip()
        tunnel = os.getenv("REMOTE_TUNNEL", "quick").strip().lower()
        cls.REMOTE_TUNNEL = tunnel if tunnel in REMOTE_TUNNEL_MODES else "quick"
        cls.REMOTE_PUBLIC_URL = os.getenv("REMOTE_PUBLIC_URL", "").strip().rstrip("/")
        cls.CLOUDFLARE_TUNNEL_TOKEN = os.getenv("PDAGENT_CLOUDFLARE_TUNNEL_TOKEN", "").strip()
        cls.TAILSCALE_PATH = os.getenv("TAILSCALE_PATH", "").strip()
        cls.REMOTE_TAILSCALE_BACKUP = _env_bool("REMOTE_TAILSCALE_BACKUP", True)
        try:
            port = int(os.getenv("REMOTE_PORT", "0"))
            cls.REMOTE_PORT = port if 1024 <= port <= 65535 else 0
        except ValueError:
            cls.REMOTE_PORT = 0
        cls.REMOTE_MENU_BUTTON = _env_bool("REMOTE_MENU_BUTTON", True)
        capture_mode = os.getenv("REMOTE_CAPTURE", "mss").strip().lower()
        cls.REMOTE_CAPTURE = capture_mode if capture_mode in ("mss", "dxcam") else "mss"
        try:
            cls.REMOTE_UPLOAD_MAX_MB = max(1, min(2048, int(os.getenv("REMOTE_UPLOAD_MAX_MB", "100"))))
        except ValueError:
            cls.REMOTE_UPLOAD_MAX_MB = 100

        # ── Qubo smart plug (/qubo, /autobattery) ──────────────────
        cls.QUBO_USERNAME = os.getenv("QUBO_USERNAME", "").strip()
        cls.QUBO_PASSWORD = os.getenv("QUBO_PASSWORD", "").strip()
        cls.QUBO_DEVICE_NAME = (
            os.getenv("QUBO_DEVICE_NAME", "Smart Plug 10A").strip()
            or "Smart Plug 10A"
        )
        cls.BATTERY_HIGH_THRESHOLD = _env_int("BATTERY_HIGH_THRESHOLD", 85)
        cls.BATTERY_LOW_THRESHOLD = _env_int("BATTERY_LOW_THRESHOLD", 15)
        cls.BATTERY_POLL_INTERVAL = _env_int(
            "BATTERY_POLL_INTERVAL", 300, minimum=30
        )

    @classmethod
    def validate(cls) -> list[str]:
        """Validate required configuration."""
        errors = []
        if not cls.TELEGRAM_BOT_TOKEN:
            errors.append("TELEGRAM_BOT_TOKEN is required")
        if not cls.AUTHORIZED_USER_IDS:
            errors.append(
                "AUTHORIZED_USER_IDS is required — run 'pdagent configure' to set up"
            )
        if not (1 <= cls.BATTERY_HIGH_THRESHOLD <= 100):
            errors.append("BATTERY_HIGH_THRESHOLD must be between 1 and 100")
        if not (0 <= cls.BATTERY_LOW_THRESHOLD <= 99):
            errors.append("BATTERY_LOW_THRESHOLD must be between 0 and 99")
        if cls.BATTERY_LOW_THRESHOLD >= cls.BATTERY_HIGH_THRESHOLD:
            errors.append(
                "BATTERY_LOW_THRESHOLD must be below BATTERY_HIGH_THRESHOLD"
            )
        return errors


# Auto-load at import time so existing code keeps working.
Config.load()
