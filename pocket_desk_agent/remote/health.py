"""Checks from the PC that a remote link really reaches the viewer.

Before this, the bot sent the link as soon as cloudflared printed it. When
something in between was wrong, the phone showed an empty page and nobody was
told why. ``check_link`` opens the link's ``/healthz`` like a phone would and
says which part failed.

A quick link's address is new, and Cloudflare puts it online later: within
seconds on a good day, after many minutes on a bad one (cloudflare/cloudflared
issue 1835). Looking it up too early makes the home router remember "no such
address" for a minute or more, for the phone too. So the check asks Cloudflare's
own servers for the page directly, without looking the new name up.
"""

from __future__ import annotations

import http.client
import logging
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

PROBE_HEADER = "X-PDAgent-Viewer"

OK = "ok"
# The link's name can't be looked up from the PC (yet).
DNS = "dns"
# Cloudflare gave the link a name but hasn't put it online (error 1016).
NO_ADDRESS = "no_address"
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
# How long /remote itself waits for a new address. After that the session
# stays open and the user gets a message when the link works.
_ADDRESS_SECS = 25.0
_LOOKUP_URL = "https://cloudflare-dns.com/dns-query"
_QUICK_DOMAIN = "trycloudflare.com"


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
    return _judge(response.status_code, response.headers, response.text[:4000], probe_id)


def _judge(code: int, headers: Mapping[str, str], body: str, probe_id: str) -> LinkCheck:
    if headers.get(PROBE_HEADER) == probe_id:
        return LinkCheck(OK)
    if code == 530 and "1016" in body:
        return LinkCheck(NO_ADDRESS, "error 1016")
    if code in (530, 521, 522, 523):
        return LinkCheck(NOT_CONNECTED, f"HTTP {code}")
    if code in (502, 503, 504):
        return LinkCheck(NO_VIEWER, f"HTTP {code}")
    if code in (301, 302, 303, 307, 308, 401, 403):
        return LinkCheck(SIGN_IN, f"HTTP {code}")
    return LinkCheck(OTHER_SERVER, f"HTTP {code}")


class _AtAddress(http.client.HTTPSConnection):
    """HTTPS to ``host`` on a server whose address is already known."""

    def __init__(self, host: str, address: str) -> None:
        super().__init__(host, timeout=8, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        plain = socket.create_connection((self._address, 443), 5)
        plain.settimeout(self.timeout)
        self.sock = self._context.wrap_socket(plain, server_hostname=self.host)  # type: ignore[attr-defined]


def probe_at_cloudflare(host: str, probe_id: str) -> Optional[LinkCheck]:
    """One look at a quick link on Cloudflare's own servers; None when the PC can't ask them that way."""
    connection = None
    try:
        connection = _AtAddress(host, socket.gethostbyname(_QUICK_DOMAIN))
        connection.request("GET", "/healthz", headers={"User-Agent": "PocketDeskAgent", "Connection": "close"})
        response = connection.getresponse()
        return _judge(response.status, response.headers, response.read(4000).decode("utf-8", "replace"), probe_id)
    except (OSError, http.client.HTTPException) as exc:
        logger.info("[remote] could not ask Cloudflare directly: %s", type(exc).__name__)
        return None
    finally:
        if connection is not None:
            connection.close()


def address_exists(host: str) -> Optional[bool]:
    """Whether Cloudflare's public name server knows ``host``; None when it can't be asked.

    The home router isn't asked, so it has nothing wrong to remember. Blocking.
    """
    import requests

    try:
        response = requests.get(_LOOKUP_URL, params={"name": host, "type": "A"}, timeout=(5, 8),
                                headers={"Accept": "application/dns-json"})
        answer = response.json()
        if not response.ok or answer.get("Status") not in (0, 3):  # found, or no such name
            return None
        return bool(answer.get("Answer"))
    except (requests.RequestException, ValueError, AttributeError):
        return None


def look(base_url: str, probe_id: str, *, second_opinion: bool = False) -> LinkCheck:
    """One look at the link, without making the network remember a name that doesn't exist yet. Blocking.

    ``second_opinion``: when Cloudflare's server says there is no address, also
    ask its name server, so that a working link is never held back.
    """
    host = (urlsplit(base_url).hostname or "").lower()
    if host.endswith("." + _QUICK_DOMAIN):
        direct = probe_at_cloudflare(host, probe_id)
        if direct is not None:
            if direct.status == NO_ADDRESS and second_opinion and address_exists(host):
                usual = probe(base_url, probe_id)
                return usual if usual.ok else direct
            return direct
        if address_exists(host) is False:
            return LinkCheck(NO_ADDRESS, "no such name")
    return probe(base_url, probe_id)


def check_link(
    base_url: str, probe_id: str, *, total_secs: Optional[float] = None, sleep: Any = time.sleep,
) -> LinkCheck:
    """Look at the link until it works or the time is up. Blocking."""
    started = time.monotonic()
    sleep(_FIRST_WAIT_SECS)
    while True:
        result = look(base_url, probe_id)
        if result.ok:
            return result
        allowed = _ADDRESS_SECS if result.status == NO_ADDRESS else _TOTAL_SECS
        if time.monotonic() + _RETRY_SECS >= started + (allowed if total_secs is None else total_secs):
            if result.status == NO_ADDRESS:
                result = look(base_url, probe_id, second_opinion=True)
                if result.ok:
                    return result
            logger.warning("[remote] link check failed: %s (%s)", result.status, result.detail)
            return result
        sleep(_RETRY_SECS)
