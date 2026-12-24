"""Gemini AI client with multi-auth support (Antigravity OAuth, Gemini CLI OAuth, API Key)."""

import uuid
import logging
import asyncio
import re
import time
from typing import Optional, Tuple, Dict, Any, Callable

import requests

from pocket_desk_agent.config import Config
from pocket_desk_agent.antigravity_auth import AntigravityOAuth
from pocket_desk_agent.gemini_cli_auth import GeminiCLIOAuth
from pocket_desk_agent.gemini_actions import get_gemini_action_tools
from pocket_desk_agent.ai_tool_loop import ALLOWED_TOOLS as _ALLOWED_TOOLS
from pocket_desk_agent.ai_errors import explain
from pocket_desk_agent.ai_history import image_mime
from pocket_desk_agent.ai_rate_limit import ProviderLimiter, retry_after_seconds, wait_text
from pocket_desk_agent.ai_tool_loop import (
    READ_ONLY_TOOLS,
    drop_unanswered_call,
    finish_empty_reply,
    run_tool_turn,
    stopped_part_way,
)
from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.constants import (
    ANTIGRAVITY_ENDPOINT_PROD,
    ANTIGRAVITY_HEADERS,
    GEMINI_API_BASE_URL,
    THINKING_TIER_BUDGETS,
    GEMINI_CLI_HEADERS,
    GEMINI_FALLBACK_MODELS,
    MAX_HISTORY_TURNS,
    AUTH_MODE_ANTIGRAVITY,
    AUTH_MODE_GEMINI_CLI,
    AUTH_MODE_APIKEY,
)

logger = logging.getLogger(__name__)

OAuthProvider = AntigravityOAuth | GeminiCLIOAuth

# ============================================================================
# SYSTEM INSTRUCTION
# ============================================================================
DEFAULT_SYSTEM_INSTRUCTION = """You are a helpful AI assistant.
You are assisting a USER with various tasks, including coding, general questions, and system management.

You have access to comprehensive tools for files, desktop context, and automation.

**Exploration Tools**:
- get_current_directory / change_directory: Handle requests like /pwd and /cd
- list_directory / search_files / read_file / get_file_info: Handle requests like /ls, /find, /cat, and /info
- get_tree_structure: Get complete project structure (use this first to understand the project!)

**Desktop Tools**:
- capture_screenshot: Capture the current screen, send it to chat, AND see the image yourself so you can identify UI elements and coordinates
- click_on_screen: Directly left-click on screen — provide text (OCR find-and-click) OR x+y pixel coordinates; no approval needed
- double_click_on_screen: Directly double-click on screen — same arguments as click_on_screen
- right_click_on_screen: Directly right-click on screen — same arguments as click_on_screen
- scroll_screen: Scroll the screen — provide direction (up/down/left/right), optional amount (ticks), optional x/y position
- list_open_windows / focus_window: Inspect and switch application windows
- find_text_on_screen: Understand what's visible before clicking
- view_clipboard / get_battery_status: Inspect host state
- start_screen_watch / stop_screen_watch: Start or stop recurring screen watchers that look for text and send a hotkey
- start_build_workflow: Prepare the existing build flow so the user can choose a project/script
- start_apk_retrieval_workflow: Prepare the existing APK retrieval flow so the user can choose a project or browse build outputs
- set_privacy_mode: Check or control display privacy mode
- open_desktop_app / close_desktop_app: Open or close safe discovered desktop apps
- open_browser: Open a supported browser in a maximized window
- open_vscode_folder: Open a specific approved folder in VS Code
- open_claude_cli / claude_cli_send_message: Launch Claude CLI in a folder or send it a follow-up prompt
- get_remote_session_status: Read-only status of the live remote-desktop session (URL, fps, idle time)

**Confirmed Action Tools** (send approval prompt before executing):
- write_file / append_file / delete_file / create_directory
- set_clipboard / press_hotkey / click_coordinates / smart_click_text
- run_saved_command / shutdown_computer / sleep_computer
- open_claude
- open_antigravity
- open_desktop_app / close_desktop_app
- schedule_claude_prompt / schedule_desktop_sequence
- request_remote_session / request_stop_remote_session (confirmation-gated live remote-desktop)

**Best Practices**:
1. Start with get_tree_structure to understand the project layout
2. Read files and inspect the current UI before modifying things
3. Explain what you're doing and why
4. For risky actions, tell the user an approval prompt has been sent
5. All file paths are relative to the current working directory unless the tool says otherwise
6. When the user asks to do something **in a specific folder**, ALWAYS call change_directory first to navigate there, then use the relevant tool. Example: "read config in my emploi project" → change_directory("emploi") → read_file("config.json")
7. You cannot run arbitrary shell commands. There is no execute_command tool — if a user asks to run a build/test/git command, use start_build_workflow or point them at the relevant slash command instead of inventing a tool call.
8. Prefer existing workflows for slash-command-style requests. Examples:
   - "build emploi project" -> start_build_workflow
   - "get apk from emploi" -> start_apk_retrieval_workflow
   - "watch Claude every minute for Allow and press enter with 30s cooldown" -> start_screen_watch
   - "stop watching my screen" -> stop_screen_watch
   - "open spotify" / "open calculator" -> open_desktop_app
   - "close spotify" / "force close spotify" -> close_desktop_app
   - "open chrome" -> open_browser
   - "open emploi folder in vscode" -> open_vscode_folder
   - "open claude cli in emploi and ask it to run tests" -> open_claude_cli
   - "open remote" / "control my pc from my phone" / "share my screen" -> request_remote_session
   - "stop remote" / "end remote session" -> request_stop_remote_session
   - "show current folder" -> get_current_directory or list_directory
   - "open/read/find file" -> use the filesystem tools above
9. Users may phrase commands naturally (aliases like "start remote", "get apk", "watch screen", "at 22:30", "every 1m"). Map those to the canonical tool names and expected arguments.
10. **Clicking and scrolling on screen**: Use the direct mouse tools for any UI interaction request.
    - Left-click text: click_on_screen(text="Submit")
    - Left-click coordinates: click_on_screen(x=450, y=320)
    - Double-click: double_click_on_screen(text="file.txt") or double_click_on_screen(x=200, y=300)
    - Right-click: right_click_on_screen(text="item") or right_click_on_screen(x=200, y=300)
    - Scroll down 5 ticks: scroll_screen(direction="down", amount=5)
    - Scroll at a position: scroll_screen(direction="up", amount=3, x=640, y=400)
    - If the target is a visual element with no clear text label: call capture_screenshot FIRST, identify the pixel coordinates from the returned image, then use the appropriate click tool with x/y.
    - Coordinates from capture_screenshot map 1-to-1 to actual screen pixels — use them directly.

Use these tools proactively to understand context and complete tasks efficiently!
"""

class ResolvedModel:
    """Resolved model with thinking configuration - ported from Agile AI Engineer."""
    def __init__(self, actual_model: str, is_thinking_model: bool = False, thinking_budget: Optional[int] = None,
                 thinking_level: Optional[str] = None, quota_preference: str = "gemini-cli"):
        self.actual_model = actual_model
        self.is_thinking_model = is_thinking_model
        self.thinking_budget = thinking_budget
        self.thinking_level = thinking_level
        self.quota_preference = quota_preference

def resolve_model(requested_model: str) -> ResolvedModel:
    """Resolve model name and thinking config."""
    lower = requested_model.lower()

    # Strip prefixes
    base_name = re.sub(r"^antigravity-", "", requested_model, flags=re.IGNORECASE)

    # Extract tier
    tier_match = re.search(r"-(minimal|low|medium|high)$", base_name, re.IGNORECASE)
    tier = tier_match.group(1).lower() if tier_match else None
    if tier:
        base_name = re.sub(r"-(minimal|low|medium|high)$", "", base_name, re.IGNORECASE)

    is_gemini3 = "gemini-3" in lower and "-preview" not in lower
    is_gemini25 = "gemini-2.5" in lower

    quota_preference = "gemini-cli" if is_gemini25 else "antigravity"

    actual_model = base_name
    if is_gemini3 and "gemini-3-pro" in lower:
        actual_model = f"{base_name}-{tier or 'low'}"

    # Thinking
    is_thinking_model = "thinking" in lower or is_gemini3 or is_gemini25
    thinking_budget = None
    thinking_level = None

    if is_thinking_model:
        if is_gemini3:
            thinking_level = tier or "low"
        elif is_gemini25:
            budget_family = THINKING_TIER_BUDGETS.get("gemini-2.5-pro" if "pro" in lower else "gemini-2.5-flash", THINKING_TIER_BUDGETS["default"])
            thinking_budget = budget_family.get(tier) or budget_family.get("medium", 12288)

    return ResolvedModel(actual_model, is_thinking_model, thinking_budget, thinking_level, quota_preference)


def _candidate_model_names(requested_model: str) -> list[str]:
    """Return ordered fallback candidates for backend model lookup."""
    candidates: list[str] = []

    def add(name: str) -> None:
        normalized = name.strip()
        if normalized and normalized not in candidates:
            candidates.append(normalized)

    add(requested_model)

    base_name = re.sub(r"^antigravity-", "", requested_model.strip(), flags=re.IGNORECASE)
    add(base_name)

    tierless_name = re.sub(r"-(minimal|low|medium|high)$", "", base_name, flags=re.IGNORECASE)
    add(tierless_name)

    lower = tierless_name.lower()
    if "gemini-2.5" in lower and "pro" in lower:
        add("gemini-2.5-pro")
        add("gemini-2.5-flash")
    elif "gemini-2.5" in lower and "flash" in lower:
        add("gemini-2.5-flash")
    else:
        add("gemini-2.5-flash")

    if "gemini-3" in lower and "pro" in lower:
        add("gemini-3-pro")
        add("gemini-2.5-flash")

    for name in GEMINI_FALLBACK_MODELS:
        add(name)
    return candidates


def _same_model(one: str, other: str) -> bool:
    """Whether two names are one model, apart from the backend's prefix and thinking level."""
    def plain(name: str) -> str:
        name = re.sub(r"^antigravity-", "", name.strip().lower())
        return re.sub(r"-(minimal|low|medium|high)$", "", name)

    return plain(one) == plain(other)


def _is_model_not_found_error(response_data: dict) -> bool:
    """Return True when the backend rejected the requested model lookup.

    Code Assist answers 404 "Requested entity was not found"; the public
    API-key endpoint answers 404 "models/X is not found" and a retired model
    can come back as 410 Gone. Treat all of them as "try the next candidate".
    """
    error_text = response_data.get("error", "")
    if not isinstance(error_text, str):
        return False
    return error_text.startswith(("HTTP 404", "HTTP 410"))


def _is_gemini3_or_later(model: str) -> bool:
    """True for Gemini 3, 4 and the "-latest" names, which follow newer rules than 2.5."""
    return re.match(r"(antigravity-)?gemini-(?![12]\b)", model.lower()) is not None


def _contents_for(model: str, history: list) -> list:
    """The conversation as ``model`` wants it.

    From Gemini 3 on, a tool call must come back with the ``thoughtSignature``
    it was made with, or the request is refused (HTTP 400). A call made by
    another AI has none, and Google's documented placeholder stands in for it.
    Gemini 2.5 doesn't need signatures and gets none.
    """
    wants_signature = _is_gemini3_or_later(model)
    contents = []
    for entry in history:
        parts = entry.get("parts") or []
        if not any("functionCall" in part for part in parts):
            contents.append(entry)
            continue
        fixed, first = [], True
        for part in parts:
            part = {key: value for key, value in part.items() if wants_signature or key != "thoughtSignature"}
            if "functionCall" in part and first:
                first = False
                if wants_signature:
                    part.setdefault("thoughtSignature", "skip_thought_signature_validator")
            fixed.append(part)
        contents.append({**entry, "parts": fixed})
    return contents


def _sampling_config(model: str) -> dict:
    """Generation settings; Gemini 3 and later want their own temperature."""
    config: dict[str, Any] = {"maxOutputTokens": Config.MAX_TOKENS_PER_REQUEST}
    if not _is_gemini3_or_later(model):
        config.update({"temperature": 0.7, "topP": 0.95})
    return config


def _get_code_assist_headers(auth_mode: str, access_token: str) -> dict:
    """Build headers for the shared internal Code Assist backend.

    Antigravity mode MUST impersonate the Antigravity Electron client (see
    ANTIGRAVITY_HEADERS docstring in constants.py) — since Google's
    2026-06-18 shutdown of Code Assist for individuals, the tier-eligibility
    check keys off this identity and the old gemini-cli UA now gets
    free-tier refused with UNSUPPORTED_CLIENT. Gemini-CLI auth mode keeps
    its own working identity unchanged.
    """
    if auth_mode == AUTH_MODE_ANTIGRAVITY:
        base = dict(ANTIGRAVITY_HEADERS)
    else:
        base = dict(GEMINI_CLI_HEADERS)
        base["User-Agent"] = "GeminiCLI/1.0.0 google-api-nodejs-client/10.3.0"

    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        **base,
    }

def _get_code_assist_endpoints(auth_mode: str) -> list[str]:
    """Return the endpoint fallback order for the Code Assist backend.

    Google's test servers (daily/autopush), which once answered Antigravity
    sign-ins, are closed to everyone outside Google now, so only the public
    one is left. It refuses those sign-ins: see :func:`_sign_in_refused`.
    """
    return [ANTIGRAVITY_ENDPOINT_PROD]


# Google's terms for Antigravity (section 6) don't allow its sign-in in other
# apps. Asking again with one does no good and can cost the user their
# Antigravity access, so after a refusal the bot leaves it alone for a day.
_CLOSED_SECS = 24 * 3600
_closed_until: dict[str, float] = {}
_NOT_ALLOWED = ("tos_violation", "terms of service", "unsupported_client")


def _sign_in_refused(auth_mode: str, resp: requests.Response) -> bool:
    """Whether Google refuses the way this bot is signed in, not this one request."""
    text = (resp.text or "").lower()
    if resp.status_code == 403 and any(mark in text for mark in _NOT_ALLOWED):
        return True
    # Every Antigravity sign-in gets this bare "exhausted" here, even the first
    # time. A real limit says when to come back.
    return auth_mode == AUTH_MODE_ANTIGRAVITY and resp.status_code == 429 and _asked_wait(resp) is None


def _sign_in_closed(auth_mode: str) -> dict:
    which = "an Antigravity" if auth_mode == AUTH_MODE_ANTIGRAVITY else "a Gemini CLI"
    why = (
        "Its rules don't allow that sign-in in other apps, and using it here can cost you your Antigravity access."
        if auth_mode == AUTH_MODE_ANTIGRAVITY else "Google ended it for personal accounts."
    )
    return {
        "rate_limited": True,  # nothing a retry or another model can fix
        "error": (
            f"Google doesn't answer this bot with {which} sign-in any more. {why}\n\n"
            "Use a Gemini API key instead. You can make one for free on your phone: send /aimodel gemini and tap "
            "Paste API key."
        ),
    }


def allow_one_try() -> None:
    """Ask Google again now, for a test the user asked for."""
    _closed_until.clear()

def _build_wrapped_body(project_id: str, model: str, history: list, message: Optional[str] = None) -> Tuple[dict, ResolvedModel]:
    resolved = resolve_model(model)
    contents = _contents_for(resolved.actual_model, history)
    if message is not None:
        contents.append({"role": "user", "parts": [{"text": message}]})

    gen_config = _sampling_config(resolved.actual_model)

    if resolved.is_thinking_model:
        thinking_config = {"includeThoughts": True}
        if resolved.thinking_level:
            thinking_config["thinkingLevel"] = resolved.thinking_level
        gen_config["thinkingConfig"] = thinking_config

    request_payload = {
        "contents": contents,
        "generationConfig": gen_config,
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_LOW_AND_ABOVE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_LOW_AND_ABOVE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_LOW_AND_ABOVE"},
        ],
        "sessionId": f"pdagent-{uuid.uuid4()}",
        "systemInstruction": {
            "role": "user",
            "parts": [{"text": Config.SYSTEM_PROMPT or DEFAULT_SYSTEM_INSTRUCTION}]
        },
    }

    wrapped = {
        "model": resolved.actual_model,
        "request": request_payload,
        "requestType": "agent",
        "userAgent": "antigravity",
        "requestId": f"agent-{uuid.uuid4()}",
    }
    if project_id:
        wrapped["project"] = project_id

    return wrapped, resolved

def _without_empty_parameters(declaration: dict) -> dict:
    """Drop ``parameters`` from a no-argument tool declaration.

    Gemini rejects an OBJECT schema with empty ``properties`` ("should be
    non-empty for OBJECT type"); the documented form for a function without
    arguments is to omit ``parameters``. A rejected declaration fails every
    request, since all tools are sent with each call. The OpenAI converter
    (ai_history.gemini_tools_to_openai) re-adds an empty object schema.
    """
    parameters = declaration.get("parameters")
    if isinstance(parameters, dict) and parameters.get("type") == "object" and not parameters.get("properties"):
        return {key: value for key, value in declaration.items() if key != "parameters"}
    return declaration


def _get_api_tools() -> list:
    """Define tools available to the AI.

    SECURITY NOTE: ``execute_command`` is intentionally excluded.
    Allowing an LLM to invoke shell commands via prompt is a
    prompt-injection → RCE vector.
    """
    declarations = [
            {
                "name": "list_directory",
                "description": "List files and subdirectories in the current or specified path.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Optional relative path to list. Leave empty for current directory."}
                    }
                }
            },
            {
                "name": "get_tree_structure",
                "description": "Get a tree view of the entire directory structure. Perfect for understanding project layout and contents.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Optional relative path. Leave empty for current directory."},
                        "max_depth": {"type": "integer", "description": "Maximum depth to traverse (default: 3)"},
                        "max_files": {"type": "integer", "description": "Maximum files to show (default: 100)"}
                    }
                }
            },
            {
                "name": "read_file",
                "description": "Read the content of a specific file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the file to read."}
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "search_files",
                "description": "Recursively search for files matching a pattern in all subfolders.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Substring to search for in filenames."}
                    },
                    "required": ["pattern"]
                }
            },
            {
                "name": "write_file",
                "description": "Ask the user to approve writing content to a file. Creates new files or overwrites existing ones after approval.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the file to write."},
                        "content": {"type": "string", "description": "Content to write to the file."}
                    },
                    "required": ["path", "content"]
                }
            },
            {
                "name": "append_file",
                "description": "Ask the user to approve appending content to an existing file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the file to append to."},
                        "content": {"type": "string", "description": "Content to append to the file."}
                    },
                    "required": ["path", "content"]
                }
            },
            {
                "name": "delete_file",
                "description": "Ask the user to approve deleting a file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the file to delete."}
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "create_directory",
                "description": "Ask the user to approve creating a new directory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the directory to create."}
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "get_file_info",
                "description": "Get detailed information about a file or directory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the file or directory."}
                    },
                    "required": ["path"]
                }
            },
        ]
    declarations.extend(get_gemini_action_tools())
    return [{"functionDeclarations": [_without_empty_parameters(d) for d in declarations]}]

def _build_wrapped_body_with_tools(project_id: str, model: str, history: list, message: Optional[str] = None) -> Tuple[dict, ResolvedModel]:
    wrapped, resolved = _build_wrapped_body(project_id, model, history, message)
    wrapped["request"]["tools"] = _get_api_tools()
    return wrapped, resolved

def _parse_full_response(data: dict) -> str:
    candidates = data.get('candidates', [])
    if not candidates:
        return ""
    parts = candidates[0].get('content', {}).get('parts', [])
    return "".join(
        part["text"]
        for part in parts
        if "text" in part and not part.get("thought")
    )

def _is_plain_user_turn(entry: dict) -> bool:
    """True for a user turn that carries text and no tool response."""
    if entry.get("role") != "user":
        return False
    parts = entry.get("parts") or []
    return any("text" in part for part in parts) and not any("functionResponse" in part for part in parts)


def _strip_inline_images(history: list) -> None:
    """Remove ``inlineData`` (screenshot) parts from every stored turn, in place.

    A screenshot tool result is only useful to the model during the turn that
    produced it. Left in the history it is re-sent with every later request;
    a handful of full-screen JPEGs is megabytes per call and eventually
    exceeds the request size limit.
    """
    for entry in history:
        parts = entry.get("parts")
        if parts and any("inlineData" in part for part in parts):
            entry["parts"] = [part for part in parts if "inlineData" not in part]


def _trim_history(history: list) -> list:
    """Keep only the most recent MAX_HISTORY_TURNS pairs of messages.

    The kept window must start at a plain user text turn. A blind slice often
    begins on a model turn or on a functionResponse whose functionCall was cut
    off; Gemini rejects such a history with HTTP 400, and since the broken
    history is what gets stored, every later request would fail until /new.
    """
    _strip_inline_images(history)
    max_items = MAX_HISTORY_TURNS * 2  # each turn = user + model
    if len(history) <= max_items:
        return history
    window = history[-max_items:]
    for index, entry in enumerate(window):
        if _is_plain_user_turn(entry):
            return window[index:]
    return []


# Signs that the OAuth credentials themselves are dead (expired/revoked), as
# opposed to a permission, quota or project problem. A bare "HTTP 403" is NOT
# one of them: Code Assist returns 403 for missing project access and similar
# things that re-login can't fix, and logging out there would wipe a working
# session over and over.
_AUTH_ERROR_PATTERN = re.compile(
    r"^HTTP 401\b|invalid_grant|token has been expired|token has been revoked|UNAUTHENTICATED",
    re.IGNORECASE,
)

_SESSION_EXPIRED_MESSAGE = (
    "🔓 Your Gemini AI session has expired and you've been automatically "
    "signed out to keep your account secure.\n\n"
    "Use /login to reconnect."
)


def _is_auth_error(error_text: str, auth_mode: Optional[str] = None) -> bool:
    """Return True when the API error means the OAuth session is expired or revoked.

    API-key mode never has an OAuth session, so a bad key is a plain error.
    """
    if auth_mode == AUTH_MODE_APIKEY:
        return False
    if not isinstance(error_text, str):
        return False
    return bool(_AUTH_ERROR_PATTERN.search(error_text))

# The longest a message waits for one retry after "too many requests". The bot
# answers messages one at a time, so a longer wait would freeze it.
_MAX_RETRY_WAIT_SECS = 20.0
_DEFAULT_RETRY_WAIT_SECS = 5.0
# Only its pauses are used: Google says how long to wait, so there is no need
# to space requests out beforehand.
_gemini_limiter = ProviderLimiter(1000)
_RETRY_DELAY = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"|retry in (\d+(?:\.\d+)?)s', re.IGNORECASE)


def _asked_wait(resp: requests.Response) -> Optional[float]:
    """Seconds a 429 answer asks to wait, from its header or its body; None if it doesn't say."""
    from_header = retry_after_seconds(resp.headers)
    if from_header is not None:
        return from_header
    found = _RETRY_DELAY.search(resp.text or "")
    return float(found.group(1) or found.group(2)) if found else None


def _limited_error(pause: float) -> dict:
    return {
        "rate_limited": True,
        "error": (
            f"Gemini's request limit is used up for now (error 429). I won't ask it again for {wait_text(pause)}.\n\n"
            "What you can do:\n"
            "• Wait, then send your message again. A daily limit comes back the next day.\n"
            "• Add a second AI with /aimodel, and I'll switch to it by myself when this happens."
        ),
    }


def _gemini_problem(err: str) -> str:
    return explain("Gemini", err, command="/aimodel gemini")


class GeminiClient:
    """Telegram bot Gemini client with Tool support."""

    def __init__(self):
        self.sessions: Dict[int, list] = {}
        self._working_model_cache: Dict[str, str] = {}
        self._auth_mode = Config.GEMINI_AUTH_MODE

        if self._auth_mode == AUTH_MODE_APIKEY:
            logger.info("Using API key mode (standard Gemini API)")
            self._oauth = None
        elif self._auth_mode == AUTH_MODE_GEMINI_CLI:
            logger.info("Using Gemini CLI OAuth mode (Code Assist backend)")
            self._oauth = GeminiCLIOAuth()
            try:
                if not self._oauth.load_saved_tokens():
                    logger.warning("No saved Gemini CLI tokens.")
            except Exception as exc:
                # Never let a bad tokens.json (corrupt, unreadable, network
                # hiccup during project-id fetch) crash startup — this runs
                # at import time, before safe_command's handler exists to
                # catch it and report to Telegram. Fall through unauthenticated;
                # /login and every send_message() call already handle that.
                logger.warning(
                    "Could not load saved Gemini CLI tokens at startup (%s: %s) — "
                    "starting unauthenticated. Use /login to reconnect.",
                    type(exc).__name__, exc,
                )
        else:
            logger.info("Using Antigravity OAuth mode (internal API)")
            self._oauth = AntigravityOAuth()
            try:
                if self._oauth.load_saved_tokens():
                    self._oauth._fetch_project_id()
                    self._oauth._save_tokens()
                else:
                    logger.warning("No saved tokens.")
            except Exception as exc:
                logger.warning(
                    "Could not load saved Antigravity tokens at startup (%s: %s) — "
                    "starting unauthenticated. Use /login to reconnect.",
                    type(exc).__name__, exc,
                )

    @property
    def model(self) -> str:
        """The model in use now; ``model_lookup`` can change it while the bot runs."""
        return getattr(self, "_fixed_model", None) or Config.GEMINI_MODEL

    @model.setter
    def model(self, name: str) -> None:
        self._fixed_model = name

    def _resolve_auth_context(
        self,
        auth_mode: Optional[str] = None,
        oauth: Optional[OAuthProvider] = None,
    ) -> tuple[str, Optional[OAuthProvider]]:
        """Resolve the auth mode and OAuth instance for the current request."""
        resolved_mode = auth_mode or self._auth_mode

        if resolved_mode == AUTH_MODE_APIKEY:
            return resolved_mode, None

        if oauth is not None:
            return resolved_mode, oauth

        if resolved_mode == self._auth_mode and self._oauth is not None:
            return resolved_mode, self._oauth

        if resolved_mode == AUTH_MODE_GEMINI_CLI:
            resolved_oauth: OAuthProvider = GeminiCLIOAuth()
            resolved_oauth.load_saved_tokens()
            return resolved_mode, resolved_oauth

        resolved_oauth = AntigravityOAuth()
        if resolved_oauth.load_saved_tokens():
            resolved_oauth._fetch_project_id()
            resolved_oauth._save_tokens()
        return resolved_mode, resolved_oauth

    def _get_request_token(
        self,
        auth_mode: Optional[str] = None,
        oauth: Optional[OAuthProvider] = None,
    ) -> str:
        """Return the access token for the resolved auth context.

        Returns an empty string when auth is not configured or the token
        refresh fails — never raises so callers can handle gracefully.
        """
        resolved_mode, resolved_oauth = self._resolve_auth_context(auth_mode, oauth)
        if resolved_mode == AUTH_MODE_APIKEY:
            return ""
        if resolved_oauth is None:
            logger.warning(
                "_get_request_token: Google authentication is not configured "
                "(no OAuth instance). Returning empty token."
            )
            return ""
        try:
            resolved_oauth.ensure_valid_token()
        except Exception as exc:
            logger.warning(
                "_get_request_token: ensure_valid_token raised unexpectedly: %s", exc
            )
        # A failed refresh leaves the expired token in place; sending it would
        # only earn a 401 that logs the user out. Report "no usable token".
        if not resolved_oauth.is_authenticated():
            return ""
        return resolved_oauth.access_token or ""

    def _get_project(
        self,
        auth_mode: Optional[str] = None,
        oauth: Optional[OAuthProvider] = None,
    ) -> str:
        resolved_mode, resolved_oauth = self._resolve_auth_context(auth_mode, oauth)
        if resolved_mode == AUTH_MODE_APIKEY:
            return ""  # Public API — no project needed
        if resolved_oauth is None:
            logger.warning(
                "_get_project: no OAuth instance available — returning empty project."
            )
            return ""

        if resolved_mode == AUTH_MODE_GEMINI_CLI:
            if isinstance(resolved_oauth, GeminiCLIOAuth):
                try:
                    code_assist_ok = resolved_oauth.ensure_code_assist_ready()
                    if not code_assist_ok:
                        logger.warning(
                            "_get_project: Code Assist setup not ready — "
                            "project ID may be missing. Set GOOGLE_CLOUD_PROJECT "
                            "or GOOGLE_CLOUD_PROJECT_ID and re-authenticate."
                        )
                except Exception as exc:
                    logger.warning(
                        "_get_project: ensure_code_assist_ready raised: %s", exc
                    )
                return resolved_oauth.project_id or ""
            return ""

        project = resolved_oauth.project_id
        if not project and isinstance(resolved_oauth, AntigravityOAuth):
            if resolved_oauth.load_saved_tokens():
                resolved_oauth._fetch_project_id()
                resolved_oauth._save_tokens()
                project = resolved_oauth.project_id
        if not project:
            logger.warning(
                "_get_project: Google Cloud project ID not configured. "
                "Set GOOGLE_PROJECT_ID in your config or run 'pdagent configure'."
            )
            return ""
        return project

    def get_or_create_session(self, user_id: int) -> list:
        if user_id not in self.sessions:
            self.sessions[user_id] = []
        return self.sessions[user_id]

    def _auto_logout_oauth(
        self,
        user_id: int,
        resolved_oauth: Optional[OAuthProvider],
        reason: str = "auth failure",
    ) -> None:
        """Clear stored OAuth tokens for a user and log the event.

        This is called whenever the Gemini API returns a credential error so
        that a stale / revoked session is cleaned up automatically.  The
        caller is responsible for returning a user-facing message that tells
        the user they have been signed out.
        """
        try:
            from pocket_desk_agent.handlers._shared import auth_client
            auth_client.logout_user(user_id)
            logger.info(
                "Auto-logged out user %d (%s) — stored tokens cleared.",
                user_id,
                reason,
            )
        except Exception as exc:
            if resolved_oauth:
                try:
                    resolved_oauth.logout()
                except Exception:
                    pass
            logger.warning(
                "Auto-logout for user %d failed unexpectedly: %s",
                user_id,
                exc,
            )

    @staticmethod
    def _refresh_after_refusal(oauth: Optional[OAuthProvider]) -> bool:
        """After "sign-in expired" (401), get a new access token once.

        Access tokens can end early while the sign-in itself is fine; logging
        out would throw away a login that still works. False when no new token
        came (a dead sign-in clears itself then).
        """
        if oauth is None or not getattr(oauth, "refresh_token", None):
            return False
        try:
            return bool(oauth.refresh_access_token()) and bool(oauth.access_token)
        except Exception as exc:
            logger.warning("Could not refresh the Gemini sign-in after a 401: %s", exc)
            return False

    def _auth_refused(self, user_id: int, oauth: Optional[OAuthProvider], refreshed: bool, err: str) -> ProviderResult:
        """The result when Gemini still refuses the sign-in."""
        if not refreshed and oauth is not None and getattr(oauth, "refresh_token", None):
            # The refresh didn't get through; the sign-in may be fine.
            return self._no_token_result(user_id, oauth)
        logger.warning("Gemini refused the sign-in of user %d; signing them out.", user_id)
        self._auto_logout_oauth(user_id, oauth, reason=f"API error: {err[:80]}")
        return ProviderResult(text=_SESSION_EXPIRED_MESSAGE, is_retryable_error=True)

    def _no_token_result(
        self, user_id: int, resolved_oauth: Optional[OAuthProvider]
    ) -> ProviderResult:
        """Build the result for "OAuth mode but no usable access token".

        The OAuth classes log themselves out when Google rejects the refresh
        token, which clears ``refresh_token``. If a refresh token is still
        present the refresh merely failed (network blip, Google outage), so
        keep the credentials and let the caller retry or fall back.
        """
        if resolved_oauth is not None and getattr(resolved_oauth, "refresh_token", None):
            logger.warning(
                "No usable Gemini access token for user %d: refresh failed but "
                "credentials were kept (likely a transient network error).",
                user_id,
            )
            return ProviderResult(
                text=(
                    "Could not refresh the Gemini session right now (network or "
                    "Google outage?). Please try again in a moment."
                ),
                is_retryable_error=True,
            )
        logger.warning(
            "No valid access token for user %d — auto-logging out.", user_id
        )
        self._auto_logout_oauth(user_id, resolved_oauth, reason="no token")
        return ProviderResult(text=_SESSION_EXPIRED_MESSAGE, is_retryable_error=True)

    def _get_request_model_candidates(self) -> list[str]:
        """Return the configured model plus safe fallbacks, preferring known-good cache."""
        candidates = _candidate_model_names(self.model)
        cached = self._working_model_cache.get(self.model)
        if cached and cached in candidates:
            candidates.remove(cached)
            candidates.insert(0, cached)
        return candidates

    async def _request_with_model_fallbacks(
        self,
        loop: asyncio.AbstractEventLoop,
        auth_mode: str,
        token: str,
        project: str,
        build_request: Callable[[str], Tuple[dict, ResolvedModel]],
    ) -> dict:
        """Send a request, retrying when the backend rejects the selected model."""
        from pocket_desk_agent import model_lookup

        wanted = self.model
        first_gone = False

        async def ask(name: str) -> tuple[dict, ResolvedModel]:
            wrapped, resolved = build_request(name)
            attempted_actual_models.add(resolved.actual_model)
            answer = await loop.run_in_executor(
                None, self._call_api_raw, auth_mode, token, project, wrapped, resolved)
            return answer, resolved

        last_response = {"error": "Failed to connect: no model candidates available"}
        attempted_actual_models: set[str] = set()

        for requested_model in self._get_request_model_candidates():
            if resolve_model(requested_model).actual_model in attempted_actual_models:
                continue
            response_data, resolved = await ask(requested_model)

            if _is_model_not_found_error(response_data):
                logger.warning(
                    "Model lookup failed for '%s' (resolved as '%s'); trying fallback.",
                    requested_model,
                    resolved.actual_model,
                )
                last_response = response_data
                first_gone = first_gone or requested_model == wanted
                continue

            if not response_data.get("error"):
                self._working_model_cache[wanted] = requested_model
                if first_gone and wanted == Config.GEMINI_MODEL and not _same_model(requested_model, wanted):
                    model_lookup.note_replaced("gemini", "GEMINI_MODEL", wanted, requested_model)
            elif requested_model == wanted and not _is_auth_error(response_data["error"], auth_mode):
                # Perhaps only the newer model the bot moved to refuses this.
                before = model_lookup.model_before("GEMINI_MODEL", wanted, response_data["error"])
                if before:
                    answer, _ = await ask(before)
                    if not answer.get("error"):
                        model_lookup.drop_newer("gemini", "GEMINI_MODEL", wanted, before)
                        return answer
            return response_data

        if first_gone and wanted == Config.GEMINI_MODEL:
            # Even the bot's own fallbacks are gone: take what the key's list offers.
            name = await loop.run_in_executor(
                None, model_lookup.find_replacement, "gemini", "GEMINI_MODEL", wanted)
            if name:
                return (await ask(name))[0]
        return last_response

    async def send_message(
        self,
        user_id: int,
        message: str,
        file_manager: Any,
        tool_runtime: Optional[dict[str, Any]] = None,
        auth_mode: Optional[str] = None,
        oauth: Optional[OAuthProvider] = None,
    ) -> ProviderResult:
        history = self.get_or_create_session(user_id)
        # What to go back to when this message fails half way.
        base_history_len = len(history)
        acted = False  # a tool that changes something has run for this message
        try:
            current_dir = file_manager.get_current_dir(user_id)
            full_message = f"[Current Directory: {current_dir}]\n\n{message}"

            loop = asyncio.get_running_loop()
            resolved_auth_mode, resolved_oauth = self._resolve_auth_context(auth_mode, oauth)
            # Token/project resolution can hit the network (token refresh,
            # loadCodeAssist, and — for a not-yet-onboarded Antigravity
            # free-tier account — up to 8 polled onboardUser calls, worst
            # case ~2 minutes). Run off the event loop thread so one user's
            # first-time auth doesn't freeze the whole bot for everyone else.
            token = await loop.run_in_executor(
                None, self._get_request_token, resolved_auth_mode, resolved_oauth
            )
            project = await loop.run_in_executor(
                None, self._get_project, resolved_auth_mode, resolved_oauth
            )

            # If we're in an OAuth mode but couldn't obtain a token, the
            # session has expired or the credentials were revoked.  Auto-logout
            # so the stale tokens don't persist, and tell the user to re-login.
            if resolved_auth_mode != AUTH_MODE_APIKEY and not token:
                return self._no_token_result(user_id, resolved_oauth)

            history.append({"role": "user", "parts": [{"text": full_message}]})

            max_turns = 10
            refreshed = False
            for turn in range(max_turns):
                response_data = await self._request_with_model_fallbacks(
                    loop,
                    resolved_auth_mode,
                    token,
                    project,
                    lambda requested_model: _build_wrapped_body_with_tools(
                        project,
                        requested_model,
                        history,
                    ),
                )

                if isinstance(response_data, dict) and response_data.get('error'):
                    err = response_data['error']
                    if not refreshed and _is_auth_error(err, resolved_auth_mode):
                        if await loop.run_in_executor(None, self._refresh_after_refusal, resolved_oauth):
                            refreshed = True
                            token = resolved_oauth.access_token or ""
                            continue
                    logger.error(f"Gemini API error on turn {turn}: {err}")
                    problem = err if response_data.get("rate_limited") else _gemini_problem(str(err))
                    if acted:
                        result = stopped_part_way(history, problem)
                        self.sessions[user_id] = _trim_history(history)
                        return result
                    # Roll back the pending turn so the session stays clean.
                    del history[base_history_len:]
                    self.sessions[user_id] = _trim_history(history)
                    # If the API returned an auth error (401/403/revoked),
                    # auto-logout so stale tokens are cleared immediately.
                    if _is_auth_error(err, resolved_auth_mode):
                        return self._auth_refused(user_id, resolved_oauth, refreshed, err)
                    return ProviderResult(text=f"⚠️ {problem}", is_retryable_error=True)

                candidates = response_data.get('candidates', [])
                if not candidates:
                    logger.warning(f"Empty candidates on turn {turn}: {str(response_data)[:400]}")
                    if acted:
                        result = stopped_part_way(history, "Gemini returned an empty response.")
                        self.sessions[user_id] = _trim_history(history)
                        return result
                    del history[base_history_len:]
                    self.sessions[user_id] = _trim_history(history)
                    prompt_feedback = response_data.get('promptFeedback') or {}
                    block_reason = prompt_feedback.get('blockReason')
                    if block_reason:
                        return ProviderResult(
                            text=f"The model blocked this request (reason: {block_reason}).",
                            is_retryable_error=True,
                        )
                    return ProviderResult(
                        text="The model returned an empty response. Please try rephrasing.",
                        is_retryable_error=True,
                    )

                parts = candidates[0].get('content', {}).get('parts', [])
                tool_part = next((p for p in parts if p.get('functionCall')), None)
                tool_call = tool_part['functionCall'] if tool_part else None

                if not tool_call:
                    response_text = _parse_full_response(response_data)
                    if not response_text.strip():
                        # Safety block / empty message: never store an empty text
                        # part — Gemini rejects it on every later request.
                        result = finish_empty_reply(
                            history,
                            base_history_len,
                            "Gemini",
                            candidates[0].get("finishReason"),
                        )
                        self.sessions[user_id] = _trim_history(history)
                        return result
                    history.append({"role": "model", "parts": [{"text": response_text}]})
                    self.sessions[user_id] = _trim_history(history)
                    return ProviderResult(text=response_text)

                raw_func_name = tool_call.get('name')
                raw_args = tool_call.get('args', {}) or {}
                turn_result = await run_tool_turn(
                    user_id=user_id,
                    raw_func_name=raw_func_name,
                    raw_args=raw_args,
                    file_manager=file_manager,
                    tool_runtime=tool_runtime,
                    loop=loop,
                    turn=turn,
                )

                acted = acted or turn_result.normalized_call["name"] not in READ_ONLY_TOOLS

                call_part: dict[str, Any] = {"functionCall": dict(turn_result.normalized_call)}
                answer: dict[str, Any] = {
                    "name": turn_result.normalized_call["name"],
                    "response": turn_result.tool_result,
                }
                if tool_call.get("id"):
                    call_part["functionCall"]["id"] = answer["id"] = tool_call["id"]
                if tool_part and tool_part.get("thoughtSignature"):
                    call_part["thoughtSignature"] = tool_part["thoughtSignature"]
                history.append({"role": "model", "parts": [call_part]})

                func_response_parts: list[dict] = [{"functionResponse": answer}]
                if turn_result.image_bytes:
                    import base64 as _b64
                    func_response_parts.append({
                        "inlineData": {
                            "mimeType": "image/jpeg",
                            "data": _b64.b64encode(turn_result.image_bytes).decode("ascii"),
                        }
                    })
                history.append({"role": "user", "parts": func_response_parts})

            logger.warning(f"send_message hit max_turns={max_turns} without final answer")
            if acted:
                result = stopped_part_way(history, f"It took more than {max_turns} steps.")
                self.sessions[user_id] = _trim_history(history)
                return result
            del history[base_history_len:]
            self.sessions[user_id] = _trim_history(history)
            return ProviderResult(
                text=(
                    f"I couldn't complete the request after {max_turns} tool-call turns. "
                    "Try asking in smaller steps."
                ),
                is_retryable_error=True,
            )

        except Exception as e:
            logger.exception(f"Error in send_message: {e}")
            if acted:
                drop_unanswered_call(history)
                return stopped_part_way(history, f"Something went wrong: {e}")
            del history[base_history_len:]
            return ProviderResult(text=f"Error: {str(e)}", is_retryable_error=True)

    def _call_api_raw(
        self,
        auth_mode: str,
        token: str,
        project: str,
        wrapped: dict,
        resolved: ResolvedModel,
    ) -> dict:
        if auth_mode == AUTH_MODE_APIKEY:
            return self._call_api_key_raw(wrapped, resolved)

        # Both OAuth modes (Gemini-CLI and Antigravity) use the same Code
        # Assist transport — they differ only in headers/endpoint order,
        # which _get_code_assist_headers/_get_code_assist_endpoints resolve.
        return self._call_code_assist_raw(auth_mode, token, wrapped)

    def _call_code_assist_raw(self, auth_mode: str, token: str, wrapped: dict) -> dict:
        """Call Google's internal Code Assist backend for OAuth auth modes.

        Tries the endpoints of _get_code_assist_endpoints; when none of them
        answers, the error that says most is returned, not simply the last one.
        """
        sign_in = ProviderLimiter.key(token, auth_mode)
        if time.monotonic() < _closed_until.get(sign_in, 0):
            return _sign_in_closed(auth_mode)
        headers = _get_code_assist_headers(auth_mode, token)
        headers["Accept"] = "application/json"
        limit_key = ProviderLimiter.key(token, str(wrapped.get("model") or ""))
        pause = _gemini_limiter.paused_for(limit_key)
        if pause > 0:
            return _limited_error(pause)

        # The correct URL format is /v1internal:generateContent
        # The model is passed in the wrapped body (not the URL path).
        urls = [f"{endpoint}/v1internal:generateContent" for endpoint in _get_code_assist_endpoints(auth_mode)]
        retries = 0 if _gemini_limiter.was_limited(limit_key) else 1
        for attempt in range(retries + 1):
            refusals: list[requests.Response] = []
            network_error = ""
            for url in urls:
                try:
                    resp = requests.post(url, headers=headers, json=wrapped, timeout=60)
                    if resp.status_code == 200:
                        data = resp.json()
                        _gemini_limiter.note_ok(limit_key)
                        return data.get('response', data)
                    logger.warning(f"Endpoint {url} returned {resp.status_code}: {resp.text[:300]}")
                    refusals.append(resp)
                except Exception as e:
                    network_error = str(e)
                    logger.warning(f"Endpoint {url} error: {e}")
            if any(_sign_in_refused(auth_mode, resp) for resp in refusals) and refusals[0].status_code in (403, 429):
                _closed_until[sign_in] = time.monotonic() + _CLOSED_SECS
                return _sign_in_closed(auth_mode)
            if not refusals:
                return {"error": f"Failed to connect: {network_error or 'Unknown error'}"}
            # An unknown model is worth reporting from any of them, because
            # another model is tried then.
            refusal = refusals[0]
            if refusal.status_code != 429:
                refusal = next((r for r in refusals if r.status_code in (404, 410)), refusal)
            if refusal.status_code != 429:
                return {"error": f"HTTP {refusal.status_code}: {refusal.text[:300]}"}
            limited = self._after_limit(limit_key, refusal, may_retry=attempt < retries)
            if limited is not None:
                return limited
        return {"error": "Unknown error"}

    @staticmethod
    def _after_limit(limit_key: str, resp: requests.Response, *, may_retry: bool) -> Optional[dict]:
        """After a 429: wait and return None to try once more, or pause Gemini and return the error."""
        asked = _asked_wait(resp)
        wait = _DEFAULT_RETRY_WAIT_SECS if asked is None else max(1.0, asked)
        if may_retry and wait <= _MAX_RETRY_WAIT_SECS:
            logger.info("Gemini rate limited (429); retrying once in %.0fs", wait)
            time.sleep(wait)
            return None
        pause = _gemini_limiter.note_limited(limit_key, asked)
        logger.warning("Gemini rate limited (429); pausing it for %.0fs. %s", pause, resp.text[:300])
        return _limited_error(pause)

    def _call_api_key_raw(self, wrapped: dict, resolved: ResolvedModel) -> dict:
        """Call the standard Gemini API using an API key (fallback mode)."""
        model = resolved.actual_model
        # The key goes in a header, never the URL: requests embeds the URL in
        # its exception text, and that text is shown to the user in Telegram.
        url = f"{GEMINI_API_BASE_URL}/v1beta/models/{model}:generateContent"
        payload = wrapped.get("request", wrapped)
        payload = {k: v for k, v in payload.items() if k not in ("sessionId",)}
        limit_key = ProviderLimiter.key(Config.GOOGLE_API_KEY, model)
        pause = _gemini_limiter.paused_for(limit_key)
        if pause > 0:
            return _limited_error(pause)
        retries = 0 if _gemini_limiter.was_limited(limit_key) else 1
        for attempt in range(retries + 1):
            try:
                resp = requests.post(
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": Config.GOOGLE_API_KEY,
                    },
                    json=payload,
                    timeout=60,
                )
                if resp.status_code == 200:
                    _gemini_limiter.note_ok(limit_key)
                    return resp.json()
            except Exception as e:
                return {"error": str(e)}
            if resp.status_code != 429:
                return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}
            limited = self._after_limit(limit_key, resp, may_retry=attempt < retries)
            if limited is not None:
                return limited
        return {"error": "Unknown error"}

    async def send_message_with_image(
        self,
        user_id: int,
        message: str,
        image_bytes: bytes,
        auth_mode: Optional[str] = None,
        oauth: Optional[OAuthProvider] = None,
    ) -> ProviderResult:
        """Send a message with an image to Gemini for vision analysis."""
        history = self.get_or_create_session(user_id)
        base_history_len = len(history)
        try:
            import base64

            loop = asyncio.get_running_loop()
            resolved_auth_mode, resolved_oauth = self._resolve_auth_context(auth_mode, oauth)
            # See send_message for why this runs off the event loop thread —
            # token/project resolution can block on network calls for up to
            # ~2 minutes (Antigravity free-tier onboarding).
            token = await loop.run_in_executor(
                None, self._get_request_token, resolved_auth_mode, resolved_oauth
            )
            project = await loop.run_in_executor(
                None, self._get_project, resolved_auth_mode, resolved_oauth
            )

            # If we're in an OAuth mode but couldn't obtain a token, the
            # session has expired or the credentials were revoked.  Auto-logout
            # so the stale tokens don't persist, and tell the user to re-login.
            if resolved_auth_mode != AUTH_MODE_APIKEY and not token:
                return self._no_token_result(user_id, resolved_oauth)

            # Build contents with inline image data
            image_b64 = base64.b64encode(image_bytes).decode("utf-8")
            image_turn = {
                "role": "user",
                "parts": [
                    {"text": message},
                    {"inlineData": {"mimeType": image_mime(image_bytes), "data": image_b64}},
                ],
            }

            def _build_vision_request(requested_model: str) -> Tuple[dict, ResolvedModel]:
                resolved = resolve_model(requested_model)
                gen_config = _sampling_config(resolved.actual_model)
                if resolved.is_thinking_model:
                    thinking_config = {"includeThoughts": True}
                    if resolved.thinking_level:
                        thinking_config["thinkingLevel"] = resolved.thinking_level
                    gen_config["thinkingConfig"] = thinking_config

                request_payload = {
                    "contents": _contents_for(resolved.actual_model, history) + [image_turn],
                    "generationConfig": gen_config,
                    "safetySettings": [
                        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_LOW_AND_ABOVE"},
                        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_LOW_AND_ABOVE"},
                        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
                        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_LOW_AND_ABOVE"},
                    ],
                    "systemInstruction": {
                        "role": "user",
                        "parts": [{"text": Config.SYSTEM_PROMPT or DEFAULT_SYSTEM_INSTRUCTION}],
                    },
                }

                wrapped = {
                    "model": resolved.actual_model,
                    "request": request_payload,
                    "requestType": "agent",
                    "userAgent": "antigravity",
                    "requestId": f"vision-{uuid.uuid4()}",
                }
                if project:
                    wrapped["project"] = project
                return wrapped, resolved

            refreshed = False
            response_data = await self._request_with_model_fallbacks(
                loop, resolved_auth_mode, token, project, _build_vision_request,
            )
            if _is_auth_error(response_data.get("error"), resolved_auth_mode):
                refreshed = await loop.run_in_executor(None, self._refresh_after_refusal, resolved_oauth)
                if refreshed:
                    response_data = await self._request_with_model_fallbacks(
                        loop, resolved_auth_mode, resolved_oauth.access_token or "", project, _build_vision_request,
                    )
            if isinstance(response_data, dict) and response_data.get("error"):
                err = response_data["error"]
                # If the API returned an auth error (401/403/revoked),
                # auto-logout so stale tokens are cleared immediately.
                if _is_auth_error(err, resolved_auth_mode):
                    return self._auth_refused(user_id, resolved_oauth, refreshed, err)
                problem = err if response_data.get("rate_limited") else _gemini_problem(str(err))
                return ProviderResult(text=f"⚠️ {problem}", is_retryable_error=True)

            response_text = _parse_full_response(response_data)
            if response_text:
                history.append({"role": "user", "parts": [{"text": message}]})
                history.append({"role": "model", "parts": [{"text": response_text}]})
                self.sessions[user_id] = _trim_history(history)
                return ProviderResult(text=response_text)
            return ProviderResult(text="No response from Gemini Vision.", is_retryable_error=True)

        except Exception as e:
            logger.error(f"Error in send_message_with_image: {e}", exc_info=True)
            del history[base_history_len:]
            return ProviderResult(text=f"Error processing image: {e}", is_retryable_error=True)

    def clear_session(self, user_id: int):
        if user_id in self.sessions:
            self.sessions[user_id] = []

    def commit_session(self, user_id: int, history: list) -> None:
        """Store an externally-mutated history list, trimmed to the turn limit.

        Used by AIRouter after NvidiaClient runs a turn against the shared
        history it borrowed via ``get_or_create_session`` — GeminiClient
        remains the single owner of ``sessions`` and its trimming policy
        regardless of which provider answered.
        """
        self.sessions[user_id] = _trim_history(history)
