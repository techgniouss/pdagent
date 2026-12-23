"""Keep credentials out of log files and the console.

Libraries put secrets in exception text and log lines in ways we don't
control (PTB's ``InvalidToken`` message embeds the bot token; ``requests``
errors embed the request URL). ``SecretRedactingFilter`` scrubs every record
before any handler formats it.
"""

from __future__ import annotations

import logging
import re

_REDACTED = "***REDACTED***"

_SECRET_PATTERNS = (
    # Telegram bot token: <numeric id>:<35-char secret>, also right after "bot" in an API address
    re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    # NVIDIA NIM API key
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{10,}"),
    # Google API key
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    # OpenAI, Anthropic and OpenRouter keys (sk-…, sk-ant-…, sk-or-…)
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    # Google OAuth access and refresh tokens
    re.compile(r"\bya29\.[0-9A-Za-z._-]{20,}"),
    re.compile(r"\b1//[0-9A-Za-z_-]{20,}"),
    # Cloudflare tunnel tokens and JWTs (base64 JSON starting {"a or {"al)
    re.compile(r"\beyJh[A-Za-z0-9+/=_-]{60,}"),
    # Tailscale pages that sign a PC in or change the account
    re.compile(r"(https://login\.tailscale\.com/)[^\s\"'<>]+"),
    # x-api-key header values
    re.compile(r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"),
    # Authorization headers / bearer tokens
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    # key=... / api_key=... / access_token=... query parameters
    re.compile(r"(?i)([?&](?:key|api_key|apikey|access_token|token|code|refresh_token|t|k)=)[^&\s'\"]+"),
)


def redact_secrets(text: str) -> str:
    """Return ``text`` with anything that looks like a credential masked."""
    redacted = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            redacted = pattern.sub(lambda m: m.group(1) + _REDACTED, redacted)
        else:
            redacted = pattern.sub(_REDACTED, redacted)
    return redacted


class SecretRedactingFilter(logging.Filter):
    """Logging filter that masks credentials in the message and traceback."""

    _exception_formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact_secrets(record.getMessage())
            record.args = ()
            if record.exc_info and not record.exc_text:
                record.exc_text = self._exception_formatter.formatException(
                    record.exc_info
                )
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
            if record.stack_info:
                record.stack_info = redact_secrets(record.stack_info)
        except Exception:
            # A logging filter must never break logging itself.
            pass
        return True
