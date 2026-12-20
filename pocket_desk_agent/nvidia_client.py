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
from typing import Any, Optional

import requests

from pocket_desk_agent.ai_history import (
    gemini_history_to_openai,
    gemini_tools_to_openai,
    openai_message_to_gemini_parts,
)
from pocket_desk_agent.ai_tool_loop import finish_empty_reply, run_tool_turn
from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.config import Config
from pocket_desk_agent.gemini_client import DEFAULT_SYSTEM_INSTRUCTION, _get_api_tools

logger = logging.getLogger(__name__)

_MAX_RETRIES = 3


def _retry_wait(resp: requests.Response, attempt: int) -> float:
    """Seconds to wait before retrying a 429 response. Respects Retry-After."""
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return float(retry_after)
        except ValueError:
            pass
    return min(5 * (2 ** attempt), 60)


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

    def _call_raw(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url().rstrip('/')}/chat/completions"
        last_error = "Unknown error"
        for attempt in range(_MAX_RETRIES + 1):
            try:
                # A short connect timeout: a server that isn't running fails
                # fast and the next provider answers instead.
                resp = requests.post(url, headers=self._headers(), json=payload, timeout=(10, self.request_timeout))
                if resp.status_code == 200:
                    return resp.json()
                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code == 429 and attempt < _MAX_RETRIES:
                    wait = _retry_wait(resp, attempt)
                    logger.info(
                        "%s rate limited (429); retrying in %.0fs (attempt %d/%d)",
                        self.label, wait, attempt + 1, _MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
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

        try:
            # Snapshot the original history length as the very first thing
            # inside the try block so it is guaranteed to be defined no
            # matter where below an exception is raised — the outer except
            # uses it to roll back any half-built tool-call sequence.
            base_history_len = len(history)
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
                if with_images and str(data.get("error", "")).startswith(("HTTP 400", "HTTP 415", "HTTP 422")) and payload != build(False):
                    logger.info("%s refused pictures in the conversation; sending without them", self.label)
                    self._text_only_models = self._text_only_models | {self._model()}
                    data = await loop.run_in_executor(None, self._call_raw, build(False))

                if data.get("error"):
                    logger.error("%s API error on turn %d: %s", self.label, turn, data["error"])
                    del history[base_history_len:]
                    return ProviderResult(
                        text=f"Error contacting {self.label}: {data['error']}", is_retryable_error=True
                    )

                choices = data.get("choices", [])
                if not choices:
                    logger.warning("%s returned no choices on turn %d: %s", self.label, turn, str(data)[:400])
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
                    try:
                        call_args = json.loads(function.get("arguments") or "{}")
                    except (ValueError, TypeError):
                        call_args = {}

                    turn_result = await run_tool_turn(
                        user_id=user_id,
                        raw_func_name=function.get("name"),
                        raw_args=call_args,
                        file_manager=file_manager,
                        tool_runtime=tool_runtime,
                        loop=loop,
                        turn=turn,
                    )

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
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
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
                return ProviderResult(text=f"Error contacting {self.label}: {data['error']}", is_retryable_error=True)

            choices = data.get("choices", [])
            if not choices:
                return ProviderResult(text=f"{self.label} returned an empty response.", is_retryable_error=True)

            response_text = (choices[0].get("message", {}) or {}).get("content") or ""
            if response_text:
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

    def __init__(self, provider: str, *, label: str = "", request_timeout: int = 120) -> None:
        from pocket_desk_agent.ai_providers import PROVIDERS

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
            if content:
                blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text" and part.get("text"):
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
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except (ValueError, TypeError):
                    arguments = {}
                blocks.append({
                    "type": "tool_use", "id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""), "input": arguments,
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
    finish = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length"}.get(str(data.get("stop_reason")), "stop")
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

    def _call_raw(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url().rstrip('/')}/messages"
        body = openai_to_anthropic(payload)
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
                time.sleep(_retry_wait(resp, attempt))
                continue
            break
        return {"error": last_error}
