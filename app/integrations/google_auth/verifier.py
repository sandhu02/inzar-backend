import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Any

from google.auth.transport import requests
from google.oauth2 import id_token

from app.core.config import settings
from app.core.errors import AppError, UnauthorizedError

logger = logging.getLogger("inzar.google_auth")

_PLACEHOLDER_CLIENT_ID_PREFIX = "your-google-client-id"


class BaseGoogleAuthVerifier(ABC):
    @abstractmethod
    async def verify_id_token(self, token: str) -> dict[str, Any]:
        """Verify Google ID token and return claims dict."""
        pass


class GoogleAuthNotConfiguredError(AppError):
    status_code = 503
    code = "google_auth_not_configured"
    message = "Google sign-in is not configured on the server."


class GoogleAuthVerifier(BaseGoogleAuthVerifier):
    """Verifies Google ID tokens with Google's public signing keys.

    A token is accepted only if its audience is one of ``GOOGLE_CLIENT_IDS``.
    The mobile app requests tokens for its *Web application* OAuth client
    (``serverClientId``), so that client ID must be listed there.
    """

    def __init__(self, allowed_client_ids: list[str]) -> None:
        self.allowed_client_ids = [
            cid
            for cid in allowed_client_ids
            if cid and not cid.startswith(_PLACEHOLDER_CLIENT_ID_PREFIX)
        ]

    async def verify_id_token(self, token: str) -> dict[str, Any]:
        if not self.allowed_client_ids:
            # Without an audience check any Google token, issued to any app,
            # would be accepted. Refuse instead of guessing.
            raise GoogleAuthNotConfiguredError()

        try:
            # Blocking call (fetches Google's certs over HTTP); keep it off the event loop.
            claims = await asyncio.to_thread(
                id_token.verify_oauth2_token,
                token,
                requests.Request(),
                self.allowed_client_ids,
            )
            return dict(claims)
        except Exception as exc:
            logger.info("Rejected Google ID token: %s", exc)
            raise UnauthorizedError(
                message="Invalid or expired Google ID token",
                code="invalid_google_token",
            ) from exc


_allowed_ids = (
    settings.GOOGLE_CLIENT_IDS
    if isinstance(settings.GOOGLE_CLIENT_IDS, list)
    else [settings.GOOGLE_CLIENT_IDS]
)
_default_verifier = GoogleAuthVerifier(_allowed_ids)


def get_google_auth_verifier() -> BaseGoogleAuthVerifier:
    return _default_verifier
