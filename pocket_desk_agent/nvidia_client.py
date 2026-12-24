"""NVIDIA NIM (build.nvidia.com) AI client — OpenAI-compatible fallback backend.

Mirrors GeminiClient's external send_message/send_message_with_image shape
so AIRouter can treat both providers uniformly. This client does NOT own
conversation history — the canonical history lives in GeminiClient.sessions
(Gemini's shape); AIRouter passes that shared list in via ``history`` on
every call, this client converts it to OpenAI ``messages`` via ai_history,
and converts its own response back into Gemini parts before appending —
so a fallback mid-conversation stays consistent regardless of which
provider answers next.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, Callable, Optional

import requests

from pocket_desk_agent.ai_errors import explain
from pocket_desk_agent.ai_history import (
    as_arguments,
    gemini_history_to_openai,
    gemini_tools_to_openai,
    image_mime,
    message_text,
    openai_message_to_gemini_parts,
)
from pocket_desk_agent.ai_providers import adapt_after_refusal, chat_params
from pocket_desk_agent.ai_rate_limit import ProviderLimiter, retry_after_seconds, wait_text
from pocket_desk_agent.ai_tool_loop import (
    READ_ONLY_TOOLS,
    drop_unanswered_call,
    finish_empty_reply,
    run_tool_turn,
    stopped_part_way,
)
from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.config import Config
from pocket_desk_agent.gemini_client import DEFAULT_SYSTEM_INSTRUCTION, _get_api_tools

logger = logging.getLogger(__name__)

_MAX_RETRIES = 1
# The longest a message waits for one retry. The bot answers messages one at a
# time, so a longer wait would freeze everything else in it.
_MAX_RETRY_WAIT_SECS = 20.0

# Requests a minute we allow ourselves on NVIDIA's hosted models. NVIDIA
# publishes no fixed number (it varies by model and load); users report 40 for
# new keys and errors after about 20 in a burst, so stay at the lower one.
NVIDIA_REQUESTS_PER_MINUTE = 20
_nvidia_limiter = ProviderLimiter(NVIDIA_REQUESTS_PER_MINUTE)


def _retry_wait(resp: requests.Response, attempt: int) -> float:
    """Seconds to wait before retrying a 429 response. Respects Retry-After."""
    retry_after = retry_after_seconds(resp.headers)
    return min(5 * (2 ** attempt), 60) if retry_after is None else max(1.0, retry_after)


def _may_refuse_pictures(error: str) -> bool:
    """Whether a refused request is worth sending again without its picture."""
    if error.startswith(("HTTP 400", "HTTP 413", "HTTP 415", "HTTP 422")):
        return True
    # OpenRouter: "No endpoints found that support image input".
    return error.startswith("HTTP 404") and "image" in error.lower()


def _picture_too_big(error: str) -> bool:
    lowered = error.lower()
    return error.startswith("HTTP 413") or any(
        word in lowered for word in ("too large", "too big", "too long", "exceed", "maximum", "context length")
    )


class NvidiaClient:
    """NVIDIA NIM chat-completions client with tool-calling support.

    Any OpenAI-compatible endpoint works the same way; ``LocalModelClient``
    below reuses this class for Ollama, LM Studio and the like by overriding
    where the settings come from.
    """

    # Models that refused a picture: later turns to them are sent as text only.
    _text_only_models: frozenset = frozenset()
    label = "NVIDIA"
    request_timeout = 60
    # Set for a provider whose limit is worth staying under (see
    # ai_rate_limit); None keeps the plain retry for the others.
    limiter: Optional[ProviderLimiter] = _nvidia_limiter
    max_retries = 1
    # The id in ai_providers.PROVIDERS and AI_PROVIDER_ORDER.
    provider = "nvidia"

    def __init__(self) -> None:
        # Settings a model refused, as the changes that made it answer.
        self._refused: dict[str, list[Callable[[dict[str, Any]], dict[str, Any]]]] = {}

    def _api_key(self) -> str:
        return Config.NVIDIA_API_KEY

    def _base_url(self) -> str:
        return Config.NVIDIA_BASE_URL

    def _model(self) -> str:
        return Config.NVIDIA_MODEL

    def _vision_model(self) -> str:
        return Config.NVIDIA_VISION_MODEL

    def not_configured_text(self) -> str:
        return "NVIDIA is not configured (no API key)."

    def is_configured(self) -> bool:
        return bool(Config.NVIDIA_API_KEY)

    def _extra_headers(self) -> dict[str, str]:
        return {}

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key():
            headers["Authorization"] = f"Bearer {self._api_key()}"
        headers.update(self._extra_headers())
        return headers

    def _limit_key(self, model: Any = None) -> str:
        return ProviderLimiter.key(self._api_key(), str(model or self._model()))

    def allow_one_try(self) -> None:
        """End a pause early, for a test the user asked for."""
        if self.limiter is not None:
            self.limiter.clear_pause(self._limit_key())

    def _error_text(self, error: str) -> str:
        """A failed request in plain words, with where to fix it."""
        return explain(self.label, error, command=f"/aimodel {self.provider}", local=self.provider == "local")

    def _limited_text(self, pause: float) -> str:
        return (
            f"{self.label} answered \"too many requests\" (error 429). That limit is {self.label}'s, not a fault "
            f"on your PC, and it can come after only a few messages. I won't ask it again for {wait_text(pause)}.\n\n"
            "What you can do:\n"
            "• Wait, then send your message again.\n"
            "• Pick another NVIDIA model: /aimodel nvidia, then Pick a model. Limits differ by model.\n"
            "• Add a second AI with /aimodel, and I'll switch to it by myself when this happens.\n\n"
            "Your own limits are on build.nvidia.com, in the account menu at the top right."
        )

    def _call_raw(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One chat request; when its model stopped working, the answer of another one."""
        data = self._request(payload)
        if data.get("error") and not data.get("rate_limited"):
            from pocket_desk_agent import model_lookup

            other = model_lookup.step_back(
                self.provider, str(payload.get("model") or ""), data["error"],
                lambda name: self._request({**payload, "model": name}),
                pictures="'image_url'" in str(payload.get("messages")),
            )
            if other is not None:
                return other
        return data

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One chat request to the model it names. ``rate_limited`` is set when the provider's limit stopped it.

        Models differ in the settings they take (newer OpenAI ones refuse
        ``max_tokens`` and ``temperature``). When a model refuses a setting,
        the request is sent again without it, and that is remembered.
        """
        model = str(payload.get("model") or "")
        payload = chat_params(self.provider, payload)
        for learned in self._refused.get(model, ()):
            payload = learned(payload)
        data = self._post_chat(payload)
        tried = [payload]
        changes: list[Callable[[dict[str, Any]], dict[str, Any]]] = []
        while data.get("error") and len(tried) < 5:
            change = adapt_after_refusal(payload, str(data["error"]))
            if change is None or change(payload) in tried:
                break
            logger.info("%s refused a setting for %s; sending without it", self.label, model)
            payload = change(payload)
            tried.append(payload)
            changes.append(change)
            data = self._post_chat(payload)
        if changes and not data.get("error"):
            self._refused.setdefault(model, []).extend(changes)
        return data

    def _post_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url().rstrip('/')}/chat/completions"
        limiter = self.limiter
        limit_key = self._limit_key(payload.get("model")) if limiter is not None else ""
        # Right after a pause one request finds out whether the limit is still
        # on; a retry then would only use up more of the same allowance.
        retries = 0 if limiter is not None and limiter.was_limited(limit_key) else self.max_retries
        last_error = "Unknown error"
        for attempt in range(retries + 1):
            if limiter is not None:
                # Another message may have hit the limit while this one waited.
                pause = limiter.paused_for(limit_key)
                if pause > 0:
                    return {"error": self._limited_text(pause), "rate_limited": True}
                wait = limiter.reserve(limit_key)
                if wait > 0:
                    logger.info("%s: waiting %.0fs to stay under its request limit", self.label, wait)
                    time.sleep(wait)
            try:
                # A short connect timeout: a server that isn't running fails
                # fast and the next provider answers instead.
                resp = requests.post(url, headers=self._headers(), json=payload, timeout=(10, self.request_timeout))
                if resp.status_code == 200:
                    if limiter is not None:
                        limiter.note_ok(limit_key)
                    return resp.json()
                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code == 429:
                    wait = _retry_wait(resp, attempt)
                    if attempt < retries and wait <= _MAX_RETRY_WAIT_SECS:
                        logger.info(
                            "%s rate limited (429); retrying in %.0fs (attempt %d/%d)",
                            self.label, wait, attempt + 1, retries,
                        )
                        time.sleep(wait)
                        continue
                    if limiter is not None:
                        pause = limiter.note_limited(limit_key, retry_after_seconds(resp.headers))
                        logger.warning("%s rate limited (429); pausing it for %.0fs. %s", self.label, pause, last_error)
                        return {"error": self._limited_text(pause), "rate_limited": True}
                return {"error": last_error}
            except Exception as exc:
                last_error = str(exc)
                break
        return {"error": last_error}

    async def send_message(
        self,
        user_id: int,
        message: str,
        file_manager: Any,
        history: list,
        tool_runtime: Optional[dict[str, Any]] = None,
    ) -> ProviderResult:
        """Run a tool-calling turn loop against NVIDIA, mutating ``history`` in place."""
        if not self.is_configured():
            return ProviderResult(text=self.not_configured_text(), is_retryable_error=True)

        # What to go back to when this message fails half way.
        base_history_len = len(history)
        acted = False  # a tool that changes something has run for this message
        try:
            loop = asyncio.get_running_loop()
            current_dir = file_manager.get_current_dir(user_id)
            full_message = f"[Current Directory: {current_dir}]\n\n{message}"
            history.append({"role": "user", "parts": [{"text": full_message}]})

            tools = gemini_tools_to_openai(_get_api_tools()[0]["functionDeclarations"])
            system_prompt = Config.SYSTEM_PROMPT or DEFAULT_SYSTEM_INSTRUCTION

            max_turns = 10
            for turn in range(max_turns):
                def build(with_images: bool) -> dict:
                    return {
                        "model": self._model(),
                        "messages": gemini_history_to_openai(history, system_prompt, tool_images=with_images),
                        "tools": tools,
                        "tool_choice": "auto",
                        "temperature": 0.7,
                        "top_p": 0.95,
                        "max_tokens": Config.MAX_TOKENS_PER_REQUEST,
                    }

                # Screenshots taken by tools go to the model too, so a vision
                # model can see them. A model that can't take pictures answers
                # with an HTTP 4xx; then the same turn is sent without them.
                with_images = self._model() not in self._text_only_models
                payload = build(with_images)
                data = await loop.run_in_executor(None, self._call_raw, payload)
                refusal = str(data.get("error", ""))
                if with_images and _may_refuse_pictures(refusal) and payload != build(False):
                    logger.info("%s may have refused a picture in the conversation; sending without it", self.label)
                    again = await loop.run_in_executor(None, self._call_raw, build(False))
                    if not again.get("error"):
                        data = again
                        if not _picture_too_big(refusal):
                            self._text_only_models = self._text_only_models | {self._model()}

                if data.get("error"):
                    logger.error("%s API error on turn %d: %s", self.label, turn, data["error"])
                    limited = bool(data.get("rate_limited"))
                    problem = data["error"] if limited else self._error_text(str(data["error"]))
                    if acted:
                        return stopped_part_way(history, problem)
                    del history[base_history_len:]
                    return ProviderResult(text=f"⚠️ {problem}", is_retryable_error=True)

                choices = data.get("choices", [])
                if not choices:
                    logger.warning("%s returned no choices on turn %d: %s", self.label, turn, str(data)[:400])
                    if acted:
                        return stopped_part_way(history, f"{self.label} returned an empty response.")
                    del history[base_history_len:]
                    return ProviderResult(text=f"{self.label} returned an empty response.", is_retryable_error=True)

                assistant_message = choices[0].get("message", {}) or {}
                parts = openai_message_to_gemini_parts(assistant_message)
                tool_calls = assistant_message.get("tool_calls") or []

                if not tool_calls:
                    response_text = "".join(p.get("text", "") for p in parts if "text" in p)
                    if not response_text.strip():
                        # An empty text part in the shared history breaks Gemini
                        # on every later request; never store one.
                        return finish_empty_reply(
                            history,
                            base_history_len,
                            self.label,
                            choices[0].get("finish_reason"),
                        )
                    history.append({"role": "model", "parts": parts})
                    return ProviderResult(text=response_text)

                history.append({"role": "model", "parts": parts})

                # NVIDIA can request several tool calls in one turn; run them
                # in order and collect all responses into ONE user-role
                # history entry so roles keep strictly alternating (Gemini's
                # own history shape assumes exactly that).
                response_parts: list[dict] = []
                for tool_call in tool_calls:
                    function = tool_call.get("function", {}) or {}
                    call_args = as_arguments(function.get("arguments"))

                    turn_result = await run_tool_turn(
                        user_id=user_id,
                        raw_func_name=function.get("name"),
                        raw_args=call_args,
                        file_manager=file_manager,
                        tool_runtime=tool_runtime,
                        loop=loop,
                        turn=turn,
                    )
                    acted = acted or turn_result.normalized_call["name"] not in READ_ONLY_TOOLS

                    response_parts.append({
                        "functionResponse": {
                            "name": turn_result.normalized_call["name"],
                            "response": turn_result.tool_result,
                        }
                    })
                    if turn_result.image_bytes:
                        response_parts.append({
                            "inlineData": {
                                "mimeType": "image/jpeg",
                                "data": base64.b64encode(turn_result.image_bytes).decode("ascii"),
                            }
                        })

                history.append({"role": "user", "parts": response_parts})

            if acted:
                return stopped_part_way(history, f"It took more than {max_turns} steps.")
            del history[base_history_len:]
            return ProviderResult(
                text=(
                    f"I couldn't complete the request after {max_turns} tool-call turns. "
                    "Try asking in smaller steps."
                ),
                is_retryable_error=True,
            )
        except Exception as exc:
            logger.exception("Error in NvidiaClient.send_message: %s", exc)
            if acted:
                drop_unanswered_call(history)
                return stopped_part_way(history, f"Something went wrong: {exc}")
            del history[base_history_len:]
            return ProviderResult(text=f"Error: {exc}", is_retryable_error=True)

    async def send_message_with_image(
        self,
        user_id: int,
        message: str,
        image_bytes: bytes,
        history: list,
    ) -> ProviderResult:
        """Send a message with an image to NVIDIA for vision analysis (no tools).

        Uses ``Config.NVIDIA_VISION_MODEL`` since the chat model is text-only;
        a failure is a normal provider error that AIRouter's fallback handles.
        """
        if not self.is_configured():
            return ProviderResult(text=self.not_configured_text(), is_retryable_error=True)

        try:
            base_history_len = len(history)
            loop = asyncio.get_running_loop()
            image_b64 = base64.b64encode(image_bytes).decode("utf-8")
            system_prompt = Config.SYSTEM_PROMPT or DEFAULT_SYSTEM_INSTRUCTION
            messages = gemini_history_to_openai(history, system_prompt)
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": message},
                    {"type": "image_url", "image_url": {"url": f"data:{image_mime(image_bytes)};base64,{image_b64}"}},
                ],
            })
            payload = {
                "model": self._vision_model(),
                "messages": messages,
                "temperature": 0.7,
                "top_p": 0.95,
                "max_tokens": Config.MAX_TOKENS_PER_REQUEST,
            }
            data = await loop.run_in_executor(None, self._call_raw, payload)

            if data.get("error"):
                problem = data["error"] if data.get("rate_limited") else self._error_text(str(data["error"]))
                return ProviderResult(text=f"⚠️ {problem}", is_retryable_error=True)

            choices = data.get("choices", [])
            if not choices:
                return ProviderResult(text=f"{self.label} returned an empty response.", is_retryable_error=True)

            response_text = message_text((choices[0].get("message", {}) or {}).get("content"))
            if response_text.strip():
                history.append({"role": "user", "parts": [{"text": message}]})
                history.append({"role": "model", "parts": [{"text": response_text}]})
                return ProviderResult(text=response_text)
            return ProviderResult(text=f"No response from {self.label}.", is_retryable_error=True)
        except Exception as exc:
            logger.error("Error in NvidiaClient.send_message_with_image: %s", exc, exc_info=True)
            del history[base_history_len:]
            return ProviderResult(text=f"Error processing image: {exc}", is_retryable_error=True)


class OpenAICompatibleClient(NvidiaClient):
    """Any provider in ``ai_providers.PROVIDERS`` that speaks the OpenAI chat format."""

    limiter = None
    max_retries = _MAX_RETRIES

    def __init__(self, provider: str, *, label: str = "", request_timeout: int = 120) -> None:
        from pocket_desk_agent.ai_providers import PROVIDERS

        super().__init__()
        self.provider = provider
        self.spec = PROVIDERS[provider]
        self.label = label or self.spec.label
        self.request_timeout = request_timeout

    def _settings(self) -> dict[str, str]:
        from pocket_desk_agent.ai_providers import settings

        return settings(self.provider)

    def _api_key(self) -> str:
        return self._settings()["api_key"]

    def _base_url(self) -> str:
        return self._settings()["base_url"]

    def _model(self) -> str:
        return self._settings()["model"]

    def _vision_model(self) -> str:
        return self._model()

    def _extra_headers(self) -> dict[str, str]:
        return dict(self.spec.extra_headers)

    def not_configured_text(self) -> str:
        return f"{self.spec.label} isn't set up. Set it up with /aimodel {self.provider}."

    def is_configured(self) -> bool:
        from pocket_desk_agent.ai_providers import provider_configured

        return provider_configured(self.provider)


class LocalModelClient(OpenAICompatibleClient):
    """Your own model on any OpenAI-compatible server: Ollama, LM Studio, llama.cpp, vLLM…

    The API key is optional (local servers usually need none), and replies get
    more time, since a big model on a home PC can take minutes.
    """

    def __init__(self) -> None:
        super().__init__("local", label="your local model", request_timeout=600)

    def _vision_model(self) -> str:
        return Config.LOCAL_AI_VISION_MODEL or self._model()

    def not_configured_text(self) -> str:
        return "No local model is set. Point the bot at one with /aimodel local."


_CLAUDE_MIN_MAX_TOKENS = 16000


def openai_to_anthropic(payload: dict[str, Any]) -> dict[str, Any]:
    """An OpenAI chat-completions request as a Claude Messages API request."""
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": list(blocks)})

    for message in payload.get("messages") or []:
        role = message.get("role")
        content = message.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content:
                system_parts.append(content)
            continue
        blocks: list[dict[str, Any]] = []
        if isinstance(content, str):
            if content.strip():
                blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text" and str(part.get("text") or "").strip():
                    blocks.append({"type": "text", "text": part["text"]})
                elif part.get("type") == "image_url":
                    url = str((part.get("image_url") or {}).get("url") or "")
                    if url.startswith("data:") and ";base64," in url:
                        media, data = url[5:].split(";base64,", 1)
                        media = {"image/jpg": "image/jpeg"}.get(media.lower(), media.lower())
                        if media not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
                            media = "image/png"
                        blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
        if role == "tool":
            add("user", [{
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                # Claude rejects an empty tool result.
                "content": (content if isinstance(content, str) else blocks) or "(no output)",
            }])
            continue
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                blocks.append({
                    "type": "tool_use", "id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""), "input": as_arguments(function.get("arguments")),
                })
            add("assistant", blocks)
        else:
            add("user", blocks)

    # Claude needs the conversation to open with the user (a trimmed history
    # can start with an answer).
    if messages and messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "(earlier conversation)"}]})
    body: dict[str, Any] = {
        "model": payload.get("model"),
        "max_tokens": int(payload.get("max_tokens") or 4096),
        "messages": messages,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    tools = [
        {
            "name": t["function"]["name"],
            "description": t["function"].get("description", ""),
            "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}},
        }
        for t in payload.get("tools") or []
        if t.get("type") == "function" and t.get("function", {}).get("name")
    ]
    if tools:
        body["tools"] = tools
        body["tool_choice"] = {"type": "auto"}
    else:
        # A conversation with earlier tool calls is refused without its tools,
        # also when this request (a photo) isn't meant to use any.
        used = {b["name"] for m in messages for b in m["content"] if b["type"] == "tool_use"}
        if used:
            body["tools"] = [
                {"name": name, "description": "", "input_schema": {"type": "object", "properties": {}}}
                for name in sorted(used)
            ]
            body["tool_choice"] = {"type": "none"}
    # Temperature and top_p are left to the model's defaults: newer Claude
    # models refuse some combinations of them.
    return body


def anthropic_to_openai(data: dict[str, Any]) -> dict[str, Any]:
    """A Claude Messages API answer in the OpenAI chat-completions shape."""
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in data.get("content") or []:
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {"name": str(block.get("name") or ""), "arguments": json.dumps(block.get("input") or {})},
            })
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length",
              "refusal": "refused"}.get(str(data.get("stop_reason")), "stop")
    return {"choices": [{"message": message, "finish_reason": finish}]}


class AnthropicClient(OpenAICompatibleClient):
    """Claude through Anthropic's own Messages API with an API key.

    The tool loop is shared with the OpenAI-format providers; only the wire
    format differs, so requests and answers are translated here.
    """

    def __init__(self) -> None:
        super().__init__("anthropic", request_timeout=180)

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key(),
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "application/json",
        }

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url().rstrip('/')}/messages"
        body = openai_to_anthropic(payload)
        # Newer Claude models think before they answer, and that counts toward
        # this limit; with a small one they can stop before any text.
        body["max_tokens"] = max(int(body["max_tokens"]), _CLAUDE_MIN_MAX_TOKENS)
        last_error = "Unknown error"
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = requests.post(url, headers=self._headers(), json=body, timeout=(10, self.request_timeout))
            except Exception as exc:
                return {"error": str(exc)}
            if resp.status_code == 200:
                try:
                    return anthropic_to_openai(resp.json())
                except (ValueError, AttributeError) as exc:
                    return {"error": f"Claude's answer couldn't be read ({exc.__class__.__name__})"}
            last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in (429, 529) and attempt < _MAX_RETRIES:
                wait = _retry_wait(resp, attempt)
                if wait <= _MAX_RETRY_WAIT_SECS:
                    time.sleep(wait)
                    continue
            break
        return {"error": last_error}
