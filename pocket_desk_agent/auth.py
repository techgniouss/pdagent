"""Authentication module with multi-provider support.

Supports three authentication modes:
  - antigravity : Internal Google OAuth (cloudcode-pa endpoints)
  - gemini-cli  : Public Gemini CLI OAuth (generativelanguage.googleapis.com)
  - apikey      : Google API key (no OAuth needed)
"""

import logging
import time
from typing import Optional, Dict, Tuple, Union
from telegram import Update

from pocket_desk_agent.config import Config
from pocket_desk_agent.constants import (
    AUTH_MODE_ANTIGRAVITY,
    AUTH_MODE_GEMINI_CLI,
    AUTH_MODE_APIKEY,
)
from pocket_desk_agent.antigravity_auth import AntigravityOAuth
from pocket_desk_agent.gemini_cli_auth import GeminiCLIOAuth

logger = logging.getLogger(__name__)

# How long the address from a sign-in link is accepted after /login.
SIGN_IN_LIFETIME_SECS = 3600

# Type alias for either OAuth provider
OAuthInstance = Union[AntigravityOAuth, GeminiCLIOAuth]


class AntigravityAuth:
    """Handles authentication for multiple users.

    Despite the legacy name, this class now serves as the multi-provider
    auth manager — it creates the right OAuth instance based on the
    configured (or per-login-request) auth mode.
    """

    def __init__(self):
        # Store OAuth instances per user
        self.user_oauth_instances: Dict[int, OAuthInstance] = {}
        # Pending verifiers from /login (keyed by user ID)
        self._pending_verifiers: Dict[int, str] = {}
        # Track which auth mode each user used for /login
        self._pending_auth_modes: Dict[int, str] = {}
        # Every sign-in link still open: user ID -> verifier -> (auth mode, started at)
        self._started_sign_ins: Dict[int, Dict[str, Tuple[str, float]]] = {}

    def remember_sign_in(self, user_id: int, verifier: str, auth_mode: str) -> None:
        """Note a sign-in link given to a user, so its answer can be recognised."""
        now = time.monotonic()
        started = {
            known: entry
            for known, entry in self._started_sign_ins.get(user_id, {}).items()
            if now - entry[1] <= SIGN_IN_LIFETIME_SECS
        }
        started[verifier] = (auth_mode, now)
        self._started_sign_ins[user_id] = started
        self._pending_verifiers[user_id] = verifier
        self._pending_auth_modes[user_id] = auth_mode

    def started_sign_in_mode(self, user_id: int, verifier: str) -> Optional[str]:
        """Auth mode of a sign-in this user started here, or None if unknown or too old."""
        entry = self._started_sign_ins.get(user_id, {}).get(verifier)
        if entry is None or time.monotonic() - entry[1] > SIGN_IN_LIFETIME_SECS:
            return None
        return entry[0]

    def forget_sign_ins(self, user_id: int) -> None:
        """Drop a user's open sign-in links, once one of them worked."""
        self._started_sign_ins.pop(user_id, None)
        self._pending_verifiers.pop(user_id, None)
        self._pending_auth_modes.pop(user_id, None)

    def _build_oauth_instance(self, user_id: int, mode: str) -> OAuthInstance:
        """Create a fresh OAuth instance for the requested provider."""
        def status_callback(msg: str):
            logger.info(f"[User {user_id}] {msg}")

        # Each Telegram user has their own token files (see TokenStorage).
        if mode == AUTH_MODE_GEMINI_CLI:
            return GeminiCLIOAuth(on_status_update=status_callback, user_id=user_id)
        return AntigravityOAuth(on_status_update=status_callback, user_id=user_id)

    def _get_oauth_instance(
        self, user_id: int, auth_mode: Optional[str] = None
    ) -> OAuthInstance:
        """Get or create OAuth instance for user.

        Args:
            user_id: Telegram user ID.
            auth_mode: Force a specific mode ("antigravity" or "gemini-cli").
                       If None, uses the globally configured mode.
        """
        mode = auth_mode or Config.GEMINI_AUTH_MODE

        # If user already has an instance of the right type, return it
        if user_id in self.user_oauth_instances:
            existing = self.user_oauth_instances[user_id]
            # Check type matches requested mode
            if mode == AUTH_MODE_GEMINI_CLI and isinstance(existing, GeminiCLIOAuth):
                return existing
            elif mode == AUTH_MODE_ANTIGRAVITY and isinstance(existing, AntigravityOAuth):
                return existing
            # Wrong type — recreate
            del self.user_oauth_instances[user_id]

        instance = self._build_oauth_instance(user_id, mode)
        self.user_oauth_instances[user_id] = instance
        return instance

    def new_sign_in(self, user_id: int, auth_mode: str) -> OAuthInstance:
        """An OAuth instance for one sign-in attempt; the current sign-in stays until it works."""
        return self._build_oauth_instance(user_id, auth_mode)

    def use_sign_in(self, user_id: int, oauth: OAuthInstance) -> None:
        """Make a sign-in that just worked the user's own."""
        self.user_oauth_instances[user_id] = oauth

    @staticmethod
    def _token_mtime(oauth: OAuthInstance) -> float:
        """Return the saved-token file mtime, or 0 when unavailable."""
        try:
            return oauth.storage.tokens_file.stat().st_mtime
        except Exception:
            return 0.0

    def _load_saved_instance(
        self, user_id: int, preferred_mode: Optional[str] = None
    ) -> Optional[OAuthInstance]:
        """Load the best saved OAuth instance for a user.

        If ``preferred_mode`` is explicitly requested, it wins when valid.
        Otherwise, prefer the most recently updated valid token store.
        """
        if preferred_mode and preferred_mode != AUTH_MODE_APIKEY:
            preferred = self._build_oauth_instance(user_id, preferred_mode)
            if preferred.load_saved_tokens():
                self.user_oauth_instances[user_id] = preferred
                return preferred

        candidates: list[tuple[float, OAuthInstance]] = []
        for mode in (AUTH_MODE_ANTIGRAVITY, AUTH_MODE_GEMINI_CLI):
            oauth = self._build_oauth_instance(user_id, mode)
            if oauth.load_saved_tokens():
                candidates.append((self._token_mtime(oauth), oauth))

        if not candidates:
            return None

        _, selected = max(candidates, key=lambda item: item[0])
        self.user_oauth_instances[user_id] = selected
        return selected

    def get_auth_mode(self, user_id: int, fallback: Optional[str] = None) -> str:
        """Return the active auth mode for a user."""
        if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
            # An old Google sign-in left on the PC must not take over from the key.
            return AUTH_MODE_APIKEY
        existing = self.user_oauth_instances.get(user_id)
        if isinstance(existing, GeminiCLIOAuth):
            return AUTH_MODE_GEMINI_CLI
        if isinstance(existing, AntigravityOAuth):
            return AUTH_MODE_ANTIGRAVITY
        saved = self._load_saved_instance(user_id)
        if isinstance(saved, GeminiCLIOAuth):
            return AUTH_MODE_GEMINI_CLI
        if isinstance(saved, AntigravityOAuth):
            return AUTH_MODE_ANTIGRAVITY
        return fallback or Config.GEMINI_AUTH_MODE

    def is_authenticated(self, user_id: int) -> bool:
        """Check if user is authenticated."""
        if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
            return bool(Config.GOOGLE_API_KEY)

        if user_id in self.user_oauth_instances:
            oauth = self.user_oauth_instances[user_id]
            return oauth.is_authenticated() or oauth.load_saved_tokens()

        return self._load_saved_instance(user_id) is not None

    def has_credentials(self, user_id: int) -> bool:
        """Cheap, network-free "can this user authenticate?" check.

        Unlike :meth:`is_authenticated` this never refreshes an expired
        access token (a blocking HTTP call): a saved refresh token is enough,
        since the real request path refreshes off the event loop. The router
        calls this on every incoming message.
        """
        if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
            return bool(Config.GOOGLE_API_KEY)

        existing = self.user_oauth_instances.get(user_id)
        if existing is not None and (existing.is_authenticated() or existing.refresh_token):
            return True

        for mode in (AUTH_MODE_ANTIGRAVITY, AUTH_MODE_GEMINI_CLI):
            instance = self._build_oauth_instance(user_id, mode)
            if isinstance(instance, GeminiCLIOAuth) and instance._may_use_cli_login():
                return True
            tokens = instance.storage.load_tokens()
            if tokens and (tokens.get("refresh_token") or tokens.get("access_token")):
                return True
        return False

    def get_user_info(self, user_id: int, auth_mode: Optional[str] = None) -> Optional[dict]:
        """Get authenticated user info."""
        if Config.GEMINI_AUTH_MODE == AUTH_MODE_APIKEY:
            return {
                "email": "(API key mode)",
                "project_id": None,
                "access_token": None,
                "auth_mode": AUTH_MODE_APIKEY,
            }

        if auth_mode is None and user_id in self.user_oauth_instances:
            oauth = self.user_oauth_instances[user_id]
            if oauth.is_authenticated() or oauth.load_saved_tokens():
                return {
                    "email": oauth.email,
                    "project_id": getattr(oauth, "project_id", None),
                    "access_token": oauth.access_token,
                    "auth_mode": AUTH_MODE_GEMINI_CLI
                    if isinstance(oauth, GeminiCLIOAuth)
                    else AUTH_MODE_ANTIGRAVITY,
                }

        oauth = self._load_saved_instance(user_id, preferred_mode=auth_mode)
        if oauth:
            return {
                "email": oauth.email,
                "project_id": getattr(oauth, "project_id", None),
                "access_token": oauth.access_token,
                "auth_mode": AUTH_MODE_GEMINI_CLI
                if isinstance(oauth, GeminiCLIOAuth)
                else AUTH_MODE_ANTIGRAVITY,
            }

        return None

    def logout_user(self, user_id: int):
        """Clear this user's saved Google sign-in for all OAuth modes.

        Other allowed users keep their own sign-ins.
        """
        existing = self.user_oauth_instances.pop(user_id, None)
        if existing is not None:
            existing.logout()

        # Scrub this user's token files for both providers.
        AntigravityOAuth(on_status_update=lambda msg: None, user_id=user_id).logout()
        GeminiCLIOAuth(on_status_update=lambda msg: None, user_id=user_id).logout()
        logger.info(f"User {user_id} logged out (tokens cleared)")


def is_user_allowed(update: Update) -> bool:
    """Check if user is in allowed list."""
    if not update.effective_user:
        return False
    return update.effective_user.id in Config.AUTHORIZED_USER_IDS
