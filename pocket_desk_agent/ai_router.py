"""Routes AI chat/vision requests across configured providers, falling
back to the next one in ``Config.AI_PROVIDER_ORDER`` on a retryable error.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from pocket_desk_agent.ai_types import ProviderResult
from pocket_desk_agent.config import Config
from pocket_desk_agent.constants import AUTH_MODE_APIKEY

logger = logging.getLogger(__name__)

_PROVIDER_LABELS = {
    "gemini": "Gemini", "nvidia": "NVIDIA", "local": "your local model",
    "openrouter": "OpenRouter", "openai": "OpenAI", "anthropic": "Claude",
}
_ALL = tuple(_PROVIDER_LABELS)

_NO_PROVIDER_MESSAGE = (
    "No AI provider is configured. Use /login to sign in to Gemini, "
    "or /aimodel to use NVIDIA, OpenRouter, OpenAI, Claude or your own model."
)


def _model_news() -> str:
    """A line for each model that was swapped while this message was answered."""
    from pocket_desk_agent.model_lookup import take_notices

    return "".join(f"{text}\n\n" for text in take_notices())


def _all_failed(failures: list[tuple[str, str]]) -> str:
    """One message for providers that all failed; each says its own reason."""
    if len(failures) == 1:
        return failures[0][1]
    lines = ["⚠️ None of your AIs could answer."]
    for provider, text in failures:
        # The first paragraph is the reason; the tips below it repeat.
        reason = text.split("\n\n", 1)[0].removeprefix("⚠️").strip()
        lines.append(f"• {_PROVIDER_LABELS.get(provider, provider)}: {reason}")
    return "\n\n".join(lines) + "\n\nTry again later, or change your AIs with /aimodel."


class AIRouter:
    """Tries each configured AI provider in order, falling back on failure."""

    def __init__(self, gemini: Any, nvidia: Any, auth_client: Any, others: Optional[dict[str, Any]] = None) -> None:
        self.gemini = gemini
        self.nvidia = nvidia
        self.clients: dict[str, Any] = {"nvidia": nvidia, **(others or {})}
        self._auth_client = auth_client
        # How often each user cleared the chat: an answer that was still being
        # written then must not bring the old conversation back.
        self._cleared: dict[int, int] = {}

    def _openai_client(self, provider: str) -> Any:
        """The client for a provider other than Gemini."""
        return self.clients.get(provider)

    def _provider_order(self) -> list[str]:
        order = [p for p in Config.AI_PROVIDER_ORDER if p in _ALL]
        return order or ["gemini", "nvidia", "local"]

    def _is_provider_configured(self, provider: str, user_id: int) -> bool:
        if provider == "gemini":
            if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
                return bool(Config.GOOGLE_API_KEY)
            # Prefer the network-free check: is_authenticated() may refresh an
            # expired token with a blocking HTTP call, and this runs on the
            # event loop for every message.
            check = getattr(self._auth_client, "has_credentials", None) or self._auth_client.is_authenticated
            return bool(check(user_id))
        if provider != "gemini":
            client = self._openai_client(provider)
            return client is not None and bool(client.is_configured())
        return False

    def configured_providers(self, user_id: int) -> list[str]:
        return [p for p in self._provider_order() if self._is_provider_configured(p, user_id)]

    def _prefix_if_fallback(self, primary: str, used: str, used_fallback: bool) -> str:
        if not used_fallback:
            return ""
        return (
            f"⚠️ {_PROVIDER_LABELS.get(primary, primary)} unavailable — "
            f"answered via {_PROVIDER_LABELS.get(used, used)} fallback.\n\n"
        )

    async def send_message(self, user_id: int, message: str, file_manager: Any, **kwargs: Any) -> str:
        """The text to show for ``message``, whether it worked or not (see :meth:`ask`)."""
        note, result = await self.ask(user_id, message, file_manager, **kwargs)
        return note + result.text

    async def ask(self, user_id: int, message: str, file_manager: Any, **kwargs: Any) -> tuple[str, ProviderResult]:
        """(note about a fallback, the answer). ``is_retryable_error`` is set when no AI answered."""
        cleared = self._cleared.get(user_id, 0)
        try:
            return await self._ask(user_id, message, file_manager, **kwargs)
        finally:
            if self._cleared.get(user_id, 0) != cleared:
                self.gemini.clear_session(user_id)

    async def _ask(
        self,
        user_id: int,
        message: str,
        file_manager: Any,
        tool_runtime: Optional[dict[str, Any]] = None,
        auth_mode: Optional[str] = None,
        oauth: Optional[Any] = None,
    ) -> tuple[str, ProviderResult]:
        providers = self.configured_providers(user_id)
        if not providers:
            return "", ProviderResult(text=_NO_PROVIDER_MESSAGE, is_retryable_error=True)

        failures: list[tuple[str, str]] = []
        used_fallback = False
        for provider in providers:
            if provider == "gemini":
                result: ProviderResult = await self.gemini.send_message(
                    user_id, message, file_manager,
                    tool_runtime=tool_runtime, auth_mode=auth_mode, oauth=oauth,
                )
            else:
                history = self.gemini.get_or_create_session(user_id)
                result = await self._openai_client(provider).send_message(
                    user_id, message, file_manager, history=history, tool_runtime=tool_runtime,
                )
                self.gemini.commit_session(user_id, history)

            if not result.is_retryable_error:
                return _model_news() + self._prefix_if_fallback(providers[0], provider, used_fallback), result

            logger.warning(
                "AIRouter.send_message: provider '%s' failed retryably for user %d: %s",
                provider, user_id, result.text[:200],
            )
            failures.append((provider, result.text))
            used_fallback = True

        return "", ProviderResult(text=_all_failed(failures), is_retryable_error=True)

    async def send_message_with_image(
        self,
        user_id: int,
        message: str,
        image_bytes: bytes,
        auth_mode: Optional[str] = None,
        oauth: Optional[Any] = None,
    ) -> str:
        providers = self.configured_providers(user_id)
        if not providers:
            return _NO_PROVIDER_MESSAGE

        failures: list[tuple[str, str]] = []
        used_fallback = False
        for provider in providers:
            if provider == "gemini":
                result: ProviderResult = await self.gemini.send_message_with_image(
                    user_id, message, image_bytes, auth_mode=auth_mode, oauth=oauth,
                )
            else:
                history = self.gemini.get_or_create_session(user_id)
                result = await self._openai_client(provider).send_message_with_image(
                    user_id, message, image_bytes, history=history,
                )
                self.gemini.commit_session(user_id, history)

            if not result.is_retryable_error:
                return _model_news() + self._prefix_if_fallback(providers[0], provider, used_fallback) + result.text

            logger.warning(
                "AIRouter.send_message_with_image: provider '%s' failed retryably for user %d: %s",
                provider, user_id, result.text[:200],
            )
            failures.append((provider, result.text))
            used_fallback = True

        return _all_failed(failures)

    def clear_session(self, user_id: int) -> None:
        self._cleared[user_id] = self._cleared.get(user_id, 0) + 1
        self.gemini.clear_session(user_id)

    @property
    def sessions(self) -> dict:
        return self.gemini.sessions
