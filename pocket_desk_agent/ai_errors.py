"""Says what an AI provider's error means and what to do about it.

Providers answer with an HTTP code and a block of JSON. ``explain`` turns the
usual ones into a sentence or two a user can act on from Telegram; the code
stays in the text, because it is what people search for.
"""

from __future__ import annotations

import json
import re
from typing import Optional

_CODE = re.compile(r"^HTTP (\d{3})\b:?\s*(.*)$", re.DOTALL)
_MAX_DETAIL = 200


def _provider_words(body: str) -> str:
    """The message inside a provider's JSON error, or the plain body, shortened."""
    text = body.strip()
    try:
        data = json.loads(text)
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict):
            error = data.get("error", data)
            if isinstance(error, dict):
                error = error.get("message") or error.get("detail") or error.get("title") or ""
            text = str(error or data.get("detail") or data.get("message") or "")
    except ValueError:
        # Errors are cut short before they get here, so the JSON may not
        # parse; the message is usually still in it.
        found = re.search(r'"(?:message|detail)"\s*:\s*"((?:[^"\\]|\\.)*)', text)
        if found:
            text = found.group(1).replace('\\"', '"').replace("\\n", " ")
        elif text.startswith("<"):
            text = ""  # an HTML error page says nothing useful here
    text = " ".join(text.split())
    return text if len(text) <= _MAX_DETAIL else text[: _MAX_DETAIL - 1] + "…"


def _network(error: str, label: str, local: bool) -> Optional[str]:
    lowered = error.lower()
    if "timed out" in lowered or "timeout" in lowered:
        if local:
            return f"{label} took too long to answer. A smaller model answers faster: /aimodel local."
        return f"{label} took too long to answer. It may be busy; try again in a moment."
    if any(mark in lowered for mark in ("connection refused", "failed to establish", "max retries", "getaddrinfo",
                                        "connection aborted", "connection reset", "name or service", "10061")):
        if local:
            return f"{label} isn't answering. Check that its app (Ollama, LM Studio) is running on the PC."
        return f"The PC couldn't reach {label}. Check the PC's internet connection."
    return None


def explain(label: str, error: str, *, command: str = "", local: bool = False) -> str:
    """``Error contacting <label>`` in plain words.

    ``command`` is where this provider is set up, e.g. ``/aimodel nvidia``.
    """
    command = command or "/aimodel"
    match = _CODE.match(error or "")
    if match is None:
        return _network(error or "", label, local) or f"Error contacting {label}: {error}"
    code, body = int(match.group(1)), match.group(2)
    said = _provider_words(body)
    lowered = said.lower()
    if code == 401 or (code in (400, 403) and "api key" in lowered):
        meaning = f"{label} didn't accept the key (error {code}). Add a new one with {command}."
    elif code == 402 or "insufficient_quota" in body or "credit balance" in lowered:
        meaning = f"The {label} account has no credit left (error {code}). Add credit there, or use another AI with /aimodel."
    elif code == 403:
        meaning = f"{label} refused this request (error 403). The account may not have access to this model; pick another with {command}."
    elif code in (404, 410):
        meaning = f"{label} doesn't have this model any more, or not for this account (error {code}). Pick another with {command}."
    elif code == 413:
        meaning = f"The conversation got too big for {label} (error 413). Send /new to start a fresh one."
    elif code == 429:
        meaning = f"{label} says too many requests (error 429). Wait a minute, or add a second AI with /aimodel."
    elif code >= 500:
        meaning = f"{label} has a problem on its side (error {code}). Try again in a moment."
    elif "/v1/responses" in body:
        meaning = f"This {label} model can't use the bot's tools (error {code}). Pick another with {command}."
    else:
        return f"Error contacting {label} (HTTP {code}): {said or 'no reason given'}"
    return f"{meaning}\n{label} said: {said}" if said else meaning
