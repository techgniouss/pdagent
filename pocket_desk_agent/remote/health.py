"""Checks from the PC that a remote link really reaches the viewer.

Before this, the bot sent the link as soon as cloudflared printed it. When
something in between was wrong, the phone showed an empty page and nobody was
told why. ``check_link`` opens the link's ``/healthz`` like a phone would and
says which part failed.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

PROBE_HEADER = "X-PDAgent-Viewer"

OK = "ok"
# The link's name can't be looked up from the PC (yet).
DNS = "dns"
# Cloudflare has the name but no connection from this PC.
NOT_CONNECTED = "not_connected"
# cloudflared is connected but can't reach the viewer on this PC.
NO_VIEWER = "no_viewer"
# Something answers, but it isn't this viewer.
OTHER_SERVER = "other_server"
# The PC can't open the link for a reason of its own network.
NETWORK = "network"
# A sign-in page in front of the link (Cloudflare Access).
SIGN_IN = "sign_in"

# A name looked up before it exists can stay "not found" for minutes in the
# home router, which the phone may share. So give it a moment first, and
# don't ask often.
_FIRST_WAIT_SECS = 2.0
_RETRY_SECS = 3.0
_TOTAL_SECS = 15.0


@dataclass(frozen=True)
class LinkCheck:
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == OK


def _classify_error(exc: Exception) -> str:
    text = repr(exc).lower()
    if any(mark in text for mark in ("getaddrinfo", "name or service not known", "nameresolution", "failed to resolve")):
        return DNS
    return NETWORK


def probe(base_url: str, probe_id: str) -> LinkCheck:
    """One look at the link. Blocking."""
    import requests

    try:
        response = requests.get(f"{base_url.rstrip('/')}/healthz", timeout=(5, 8), allow_redirects=False,
                                headers={"User-Agent": "PocketDeskAgent"})
    except requests.RequestException as exc:
        return LinkCheck(_classify_error(exc), type(exc).__name__)
    code = response.status_code
    if response.headers.get(PROBE_HEADER) == probe_id:
        return LinkCheck(OK)
    if code in (530, 521, 522, 523):
        return LinkCheck(NOT_CONNECTED, f"HTTP {code}")
    if code in (502, 503, 504):
        return LinkCheck(NO_VIEWER, f"HTTP {code}")
    if code in (301, 302, 303, 307, 308, 401, 403):
        return LinkCheck(SIGN_IN, f"HTTP {code}")
    return LinkCheck(OTHER_SERVER, f"HTTP {code}")


def check_link(
    base_url: str, probe_id: str, *, total_secs: Optional[float] = None, sleep: Any = time.sleep,
) -> LinkCheck:
    """Look at the link until it works or the time is up. Blocking."""
    deadline = time.monotonic() + (_TOTAL_SECS if total_secs is None else total_secs)
    sleep(_FIRST_WAIT_SECS)
    while True:
        result = probe(base_url, probe_id)
        if result.ok:
            return result
        if time.monotonic() + _RETRY_SECS >= deadline:
            logger.warning("[remote] link check failed: %s (%s)", result.status, result.detail)
            return result
        sleep(_RETRY_SECS)
