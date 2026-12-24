"""The AI providers the bot can use besides Gemini, and their settings.

One table describes each provider (the same shape as Stormcoder's provider
registry): where it lives, whether it needs a key, a sensible default model and
where to get a key. The setup wizard, /aimodel in Telegram and the AI clients
all read it, and settings are saved to the same files ``pdagent configure``
writes (keys in the private credentials file).

Only official, key-based APIs are used. Signing in with a ChatGPT or Claude
subscription goes through /codex and /claudecode instead, which run OpenAI's
and Anthropic's own tools.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from pocket_desk_agent.constants import DEFAULT_ANTHROPIC_MODEL, DEFAULT_OPENAI_MODEL, DEFAULT_OPENROUTER_MODEL

DEFAULT_BASE_URL = "http://localhost:11434/v1"


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    base_url: str
    default_model: str
    needs_key: bool
    key_url: str = ""
    # Config attribute prefix (e.g. OPENAI -> OPENAI_API_KEY, OPENAI_MODEL, OPENAI_BASE_URL).
    prefix: str = ""
    # Where the key lives in ~/.pdagent/credentials and the rest in ~/.pdagent/config.
    ini_prefix: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    # Environment variable prefix the settings are read from (defaults to ``prefix``).
    env_prefix: str = ""

    @property
    def env(self) -> str:
        return self.env_prefix or self.prefix


# Gemini is set up with /login and isn't in this table.
PROVIDERS: dict[str, ProviderSpec] = {
    "nvidia": ProviderSpec(
        "nvidia", "NVIDIA", "https://integrate.api.nvidia.com/v1", "", True,
        "https://build.nvidia.com", "NVIDIA", "nvidia",
    ),
    "local": ProviderSpec(
        "local", "Your own model", DEFAULT_BASE_URL, "", False,
        "", "LOCAL_AI", "local_ai",
    ),
    "openrouter": ProviderSpec(
        "openrouter", "OpenRouter", "https://openrouter.ai/api/v1", DEFAULT_OPENROUTER_MODEL, True,
        "https://openrouter.ai/settings/keys", "OPENROUTER", "openrouter",
        (("HTTP-Referer", "https://github.com/techgniouss/pdagent"), ("X-Title", "Pocket Desk Agent")),
        "PDAGENT_OPENROUTER",
    ),
    "openai": ProviderSpec(
        "openai", "OpenAI", "https://api.openai.com/v1", DEFAULT_OPENAI_MODEL, True,
        "https://platform.openai.com/api-keys", "OPENAI", "openai", (), "PDAGENT_OPENAI",
    ),
    "anthropic": ProviderSpec(
        "anthropic", "Claude (Anthropic)", "https://api.anthropic.com/v1", DEFAULT_ANTHROPIC_MODEL, True,
        "https://console.anthropic.com/settings/keys", "ANTHROPIC", "anthropic", (), "PDAGENT_ANTHROPIC",
    ),
}
ALIASES = {"claude": "anthropic", "ollama": "local", "lmstudio": "local", "chatgpt": "openai", "gpt": "openai"}
ALL_PROVIDER_IDS = ("gemini", *PROVIDERS)


def resolve(name: str) -> Optional[str]:
    key = (name or "").strip().lower()
    key = ALIASES.get(key, key)
    return key if key in ALL_PROVIDER_IDS else None

# Ready-made addresses for the common local servers.
KNOWN_SERVERS = {
    "ollama": ("Ollama", "http://localhost:11434/v1"),
    "lmstudio": ("LM Studio", "http://localhost:1234/v1"),
    "llamacpp": ("llama.cpp server", "http://localhost:8080/v1"),
    "vllm": ("vLLM", "http://localhost:8000/v1"),
}

# Open models that handle tool calls and screenshots, as suggestions only.
# Names are Ollama's; checked on ollama.com in December 2026.
SUGGESTED_MODELS = (
    ("qwen3.8:27b", "about 19 GB; best fit, needs a 24 GB graphics card or 32 GB+ memory"),
    ("gemma4:31b", "about 20 GB; Google's open model, similar hardware"),
    ("gemma4:12b", "about 8 GB; runs on a 12 GB card or 16 GB memory, weaker at long tasks"),
    ("qwen3:8b", "about 5 GB; for small PCs, text only and much weaker than Gemini"),
)


# ── What each model accepts in a chat request ──
_OPENAI_REASONING_MODEL = re.compile(r"^(gpt-(?:[5-9]|\d\d)|o\d)")


def _without(*names: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda payload: {key: value for key, value in payload.items() if key not in names}


def _new_token_limit(payload: dict[str, Any]) -> dict[str, Any]:
    changed = dict(payload)
    if "max_tokens" in changed:
        changed["max_completion_tokens"] = changed.pop("max_tokens")
    return changed


def _no_reasoning(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "reasoning_effort": "none"}


def chat_params(provider: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The request with the settings OpenAI's newer models want.

    From GPT-5 on they take ``max_completion_tokens`` in place of
    ``max_tokens`` and only their own temperature. Tools work in this API with
    reasoning off, which :func:`adapt_after_refusal` switches when asked to,
    because not every model has that setting.
    """
    if provider != "openai" or not _OPENAI_REASONING_MODEL.match(str(payload.get("model") or "").lower()):
        return payload
    return _without("temperature", "top_p")(_new_token_limit(payload))


def adapt_after_refusal(payload: dict[str, Any], error: str) -> Optional[Callable[[dict[str, Any]], dict[str, Any]]]:
    """The change that makes a refused request acceptable, or None."""
    if not error.startswith(("HTTP 400", "HTTP 422")):
        return None
    lowered = error.lower()
    if "max_completion_tokens" in lowered and "max_tokens" in payload:
        return _new_token_limit
    if "reasoning_effort" in lowered or "reasoning effort" in lowered:
        if "reasoning_effort" in payload:
            return _without("reasoning_effort")
        if payload.get("tools"):
            return _no_reasoning
    for name in ("temperature", "top_p"):
        if name in lowered and name in payload:
            return _without("temperature", "top_p")
    return None


def normalize_base_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    key = url.lower().replace(" ", "")
    if key in KNOWN_SERVERS:
        return KNOWN_SERVERS[key][1]
    return url


def validate_base_url(url: str) -> Optional[str]:
    """None when ``url`` is a usable http(s) server address, else what's wrong."""
    url = normalize_base_url(url)
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "The address must start with http:// or https://, e.g. http://localhost:11434/v1"
    if parsed.username or parsed.password:
        return "Put the API key in its own field, not in the address."
    return None


def _headers(api_key: str = "") -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def list_models(base_url: str, api_key: str = "", timeout: float = 8) -> tuple[list[str], str]:
    """(model names the server offers, error). Uses the OpenAI ``GET /models`` call."""
    error = validate_base_url(base_url)
    if error:
        return [], error
    url = f"{normalize_base_url(base_url)}/models"
    try:
        resp = requests.get(url, headers=_headers(api_key), timeout=timeout)
    except requests.RequestException as exc:
        return [], f"couldn't reach {url}: {type(exc).__name__}"
    if resp.status_code != 200:
        return [], f"{url} answered HTTP {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return [], f"{url} didn't answer with JSON"
    names = [str(item.get("id")) for item in (data.get("data") or []) if isinstance(item, dict) and item.get("id")]
    return sorted(dict.fromkeys(names)), ""


def test_chat(base_url: str, model: str, api_key: str = "", timeout: float = 120) -> tuple[bool, str]:
    """Send one tiny message. (ok, the reply or the error)."""
    url = f"{normalize_base_url(base_url)}/chat/completions"
    payload = {"model": model, "messages": [{"role": "user", "content": "Reply with the single word: ready"}], "max_tokens": 20}
    try:
        resp = requests.post(url, headers={**_headers(api_key), "Content-Type": "application/json"}, json=payload, timeout=timeout)
    except requests.RequestException as exc:
        return False, f"couldn't reach the server: {type(exc).__name__}"
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
    try:
        text = resp.json()["choices"][0]["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError):
        return False, "the server's answer wasn't in the OpenAI chat format"
    return True, text.strip()[:200] or "(empty reply)"


def save_provider(
    provider: str,
    *,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    add_to_order: bool = True,
) -> list[str]:
    """Save one provider's settings and reload Config. ``None`` keeps a value.

    A provider that becomes usable is added to the end of the provider order
    when it isn't there yet, so it only ever answers as a fallback until the
    user moves it up with /aiprovider. Returns the provider order.
    """
    from pocket_desk_agent import configure as configure_module
    from pocket_desk_agent.config import Config

    spec = PROVIDERS[provider]
    configure_module.ensure_app_dir()
    cfg_path = configure_module.config_path()
    cfg = configure_module.read_ini(cfg_path)
    if not cfg.has_section("bot"):
        cfg["bot"] = {}
    env: dict[str, str] = {}
    if model is not None:
        cfg["bot"][f"{spec.ini_prefix}_model"] = model.strip()
        env[f"{spec.env}_MODEL"] = model.strip()
    if base_url is not None:
        cfg["bot"][f"{spec.ini_prefix}_base_url"] = normalize_base_url(base_url)
        env[f"{spec.env}_BASE_URL"] = normalize_base_url(base_url)
    if api_key is not None:
        cred_path = configure_module.credentials_path()
        cred = configure_module.read_ini(cred_path)
        if not cred.has_section("default"):
            cred["default"] = {}
        cred["default"][f"{spec.ini_prefix}_api_key"] = api_key.strip()
        configure_module.write_credentials(cred_path, cred)
        env[f"{spec.env}_API_KEY"] = api_key.strip()
    if model is not None and provider != "local":
        from pocket_desk_agent import model_state

        # The user's own choice: no automatic look-up changes it.
        model_state.set_picked(f"{spec.prefix}_MODEL", model.strip() or None)
    configure_module.set_saved_env(**env)
    Config.load()

    order = list(Config.AI_PROVIDER_ORDER)
    if add_to_order and provider_configured(provider) and provider not in order:
        order.append(provider)
    cfg["bot"]["ai_provider_order"] = ",".join(order)
    configure_module.write_config_file(cfg_path, cfg)
    os.environ["AI_PROVIDER_ORDER"] = ",".join(order)
    Config.load()
    return list(Config.AI_PROVIDER_ORDER)


def save_settings(base_url: str, model: str, api_key: Optional[str] = None) -> list[str]:
    """Your own model's settings (kept for the setup wizard)."""
    return save_provider("local", api_key=api_key, model=model, base_url=base_url)


def settings(provider: str) -> dict[str, str]:
    """The provider's current base URL, model and key, as Config has them."""
    from pocket_desk_agent.config import Config

    spec = PROVIDERS[provider]
    return {
        "base_url": getattr(Config, f"{spec.prefix}_BASE_URL", "") or spec.base_url,
        "model": getattr(Config, f"{spec.prefix}_MODEL", "") or spec.default_model,
        "api_key": getattr(Config, f"{spec.prefix}_API_KEY", ""),
    }


def provider_configured(provider: str) -> bool:
    spec = PROVIDERS.get(provider)
    if spec is None:
        return False
    current = settings(provider)
    if spec.needs_key and not current["api_key"]:
        return False
    return bool(current["model"] and current["base_url"])


def provider_headers(provider: str, api_key: str) -> dict[str, str]:
    spec = PROVIDERS[provider]
    if provider == "anthropic":
        return {"x-api-key": api_key, "anthropic-version": "2023-06-01", "accept": "application/json"}
    headers = _headers(api_key)
    headers.update(dict(spec.extra_headers))
    return headers


_NVIDIA_NOT_CHAT = (
    "embed", "rerank", "guard", "safety", "reward", "retriev", "parse", "clip", "ocr", "asr", "tts",
    "translate", "detector", "topic-control", "bge-", "deplot", "calibration",
)


def list_provider_models(provider: str, timeout: float = 10) -> tuple[list[str], str]:
    """(models the provider offers this key, error)."""
    current = settings(provider)
    if PROVIDERS[provider].needs_key and not current["api_key"]:
        return [], "set the API key first"
    url = f"{normalize_base_url(current['base_url'])}/models"
    try:
        resp = requests.get(url, headers=provider_headers(provider, current["api_key"]), timeout=timeout)
    except requests.RequestException as exc:
        return [], f"couldn't reach {url}: {type(exc).__name__}"
    if resp.status_code != 200:
        return [], f"{url} answered HTTP {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return [], f"{url} didn't answer with JSON"
    names = [str(i.get("id")) for i in (data.get("data") or []) if isinstance(i, dict) and i.get("id")]
    if provider == "openai":
        # OpenAI also lists speech, image and embedding models; keep the chat ones.
        names = [n for n in names if n.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")) and not any(
            word in n for word in ("audio", "realtime", "transcribe", "tts", "image", "search", "embedding")
        )]
    names = sorted(dict.fromkeys(names))
    if provider == "nvidia":
        # NVIDIA lists over a hundred, many of them not for chat. The picker
        # shows the start of the list, so NVIDIA's own chat models go first.
        names = [n for n in names if not any(word in n.lower() for word in _NVIDIA_NOT_CHAT)]
        names.sort(key=lambda n: (0 if "nemotron" in n.lower() else 1, n))
    return names, ""


def remove_provider(provider: str) -> list[str]:
    """Turn a provider off: forget its key (or the local model) and drop it from the order."""
    from pocket_desk_agent.config import Config

    spec = PROVIDERS[provider]
    if spec.needs_key:
        save_provider(provider, api_key="", add_to_order=False)
    else:
        save_provider(provider, model="", add_to_order=False)
    order = [p for p in Config.AI_PROVIDER_ORDER if p != provider] or ["gemini"]
    return set_order(order)


def set_order(order: list[str]) -> list[str]:
    from pocket_desk_agent.config import Config

    _save_bot_setting("ai_provider_order", ",".join(order), "AI_PROVIDER_ORDER")
    return list(Config.AI_PROVIDER_ORDER)


def _save_bot_setting(key: str, value: str, *env: str) -> None:
    """Save one line of the config file's [bot] part and use it right away."""
    from pocket_desk_agent import configure as configure_module
    from pocket_desk_agent.config import Config

    configure_module.ensure_app_dir()
    cfg_path = configure_module.config_path()
    cfg = configure_module.read_ini(cfg_path)
    if not cfg.has_section("bot"):
        cfg["bot"] = {}
    cfg["bot"][key] = value
    configure_module.write_config_file(cfg_path, cfg)
    configure_module.set_saved_env(**{name: value for name in env})
    Config.load()


def set_auto_models(on: bool) -> None:
    """Whether the bot moves to a provider's newest suitable model by itself."""
    _save_bot_setting("ai_auto_models", "true" if on else "false", "AI_AUTO_MODELS")


def save_gemini_key(key: str) -> list[str]:
    """Use Gemini with an API key from now on. Returns the provider order."""
    from pocket_desk_agent import configure as configure_module
    from pocket_desk_agent.config import Config

    configure_module.ensure_app_dir()
    path = configure_module.credentials_path()
    saved = configure_module.read_ini(path)
    if not saved.has_section("default"):
        saved["default"] = {}
    saved["default"]["google_api_key"] = key.strip()
    configure_module.write_credentials(path, saved)
    configure_module.set_saved_env(GOOGLE_API_KEY=key.strip())
    _use_gemini_with("apikey")
    if "gemini" not in Config.AI_PROVIDER_ORDER:
        return set_order([*Config.AI_PROVIDER_ORDER, "gemini"])
    return list(Config.AI_PROVIDER_ORDER)


def use_google_sign_in() -> None:
    """Use Gemini with a Google sign-in (/login) again. The saved key stays."""
    _use_gemini_with("antigravity")


def _use_gemini_with(mode: str) -> None:
    from pocket_desk_agent.config import Config
    from pocket_desk_agent.handlers._shared import gemini_client

    _save_bot_setting("google_oauth_enabled", "false" if mode == "apikey" else "true", "GOOGLE_OAUTH_ENABLED")
    _save_bot_setting("gemini_auth_mode", mode, "GEMINI_AUTH_MODE")
    gemini_client._auth_mode, gemini_client._oauth = Config.GEMINI_AUTH_MODE, None


def check_gemini_key(key: str) -> str:
    """Why Google doesn't take this key, or "" when it does or can't be asked now. Blocking."""
    from pocket_desk_agent.constants import GEMINI_API_BASE_URL

    try:
        answer = requests.get(
            f"{GEMINI_API_BASE_URL}/v1beta/models", headers={"x-goog-api-key": key}, params={"pageSize": 1}, timeout=15)
    except requests.RequestException:
        return ""
    return f"Google didn't accept that key (error {answer.status_code})." if answer.status_code in (400, 401, 403) else ""


def model_setting(provider: str) -> str:
    return "GEMINI_MODEL" if provider == "gemini" else f"{PROVIDERS[provider].prefix}_MODEL"


def set_model(provider: str, model: Optional[str]) -> str:
    """Use ``model`` for a provider, or with None the one the bot picks. Returns the model in use."""
    from pocket_desk_agent import model_state
    from pocket_desk_agent.config import Config

    setting = model_setting(provider)
    name = model.strip() if model else model_state.DEFAULTS[setting]
    if provider == "gemini":
        # An older name for the same setting wins when it's there.
        env = ["GEMINI_MODEL"] + (["ANTIGRAVITY_MODEL"] if os.getenv("ANTIGRAVITY_MODEL") else [])
        model_state.set_picked(setting, name)
        _save_bot_setting("gemini_model", name, *env)
    else:
        save_provider(provider, model=name, add_to_order=False)
    if not model:
        model_state.set_picked(setting, None)
        Config.load()
    return str(getattr(Config, setting))



# ── OpenRouter sign-in (its official PKCE flow, no app registration) ──
OPENROUTER_AUTH_URL = "https://openrouter.ai/auth"
OPENROUTER_KEYS_URL = "https://openrouter.ai/api/v1/auth/keys"


def openrouter_signin() -> tuple[str, str]:
    """(link to open on the phone, verifier to keep). With no callback, the page shows a code to paste back."""
    import base64
    import hashlib
    import secrets
    from urllib.parse import urlencode

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode({"code_challenge": challenge, "code_challenge_method": "S256", "key_label": "Pocket Desk Agent"})
    return f"{OPENROUTER_AUTH_URL}?{query}", verifier


def openrouter_exchange(code: str, verifier: str, timeout: int = 20) -> tuple[str, str]:
    """(API key, error) for the code the OpenRouter page showed."""
    code = code.strip()
    if "code=" in code:
        from urllib.parse import parse_qs, urlparse

        code = (parse_qs(urlparse(code).query).get("code") or [""])[0]
    if not code:
        return "", "No code found"
    try:
        response = requests.post(
            OPENROUTER_KEYS_URL,
            json={"code": code, "code_verifier": verifier, "code_challenge_method": "S256"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return "", f"OpenRouter couldn't be reached ({exc.__class__.__name__})"
    if response.status_code != 200:
        return "", f"OpenRouter said HTTP {response.status_code}; the code may have expired (10 minutes)"
    try:
        key = (response.json() or {}).get("key") or ""
    except ValueError:
        key = ""
    return (key, "") if key else ("", "OpenRouter sent no key back")
