import asyncio
import json
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger("integrations.push")

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
# Must match the notification channel the app creates.
ANDROID_CHANNEL_ID = "nearby_alerts"
# FCM error codes that mean the token will never work again.
_DEAD_TOKEN_ERRORS = {"UNREGISTERED", "INVALID_ARGUMENT", "SENDER_ID_MISMATCH"}


class BasePushProvider(ABC):
    @abstractmethod
    async def send_multicast(
        self,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """
        Send notification to multiple tokens.
        Returns tuple of (successful_tokens, invalid_tokens_to_prune).
        """


class LogPushProvider(BasePushProvider):
    async def send_multicast(
        self,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> tuple[list[str], list[str]]:
        logger.info(
            f"[LogPushProvider] Sending push to {len(tokens)} devices: '{title}' - '{body}' (data: {data})"
        )
        return list(tokens), []


def load_service_account_info(value: str) -> dict[str, Any]:
    """FCM_SERVICE_ACCOUNT_JSON holds the key file's JSON, or a path to the file."""
    text = value.strip()
    if not text.startswith("{"):
        text = Path(text).read_text(encoding="utf-8")
    info = json.loads(text)
    if not isinstance(info, dict):
        raise ValueError("FCM service account JSON must be an object")
    return info


class FcmPushProvider(BasePushProvider):
    """Firebase Cloud Messaging HTTP v1 API, authenticated with a service account."""

    def __init__(
        self,
        project_id: str,
        service_account_json: str,
        http_client: httpx.AsyncClient | None = None,
        max_concurrency: int = 10,
    ) -> None:
        from google.oauth2 import service_account

        info = load_service_account_info(service_account_json)
        self.project_id = project_id or str(info.get("project_id", ""))
        if not self.project_id:
            raise ValueError("FCM project id is missing (set FCM_PROJECT_ID)")
        self._credentials = service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
            info, scopes=[FCM_SCOPE]
        )
        self._http_client = http_client
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._token_lock = asyncio.Lock()

    @property
    def _send_url(self) -> str:
        return f"https://fcm.googleapis.com/v1/projects/{self.project_id}/messages:send"

    async def _access_token(self) -> str:
        import google.auth.transport.requests

        async with self._token_lock:
            if not self._credentials.valid:
                await asyncio.to_thread(
                    self._credentials.refresh, google.auth.transport.requests.Request()
                )
            return str(self._credentials.token)

    def _message(
        self, token: str, title: str, body: str, data: dict[str, str] | None
    ) -> dict[str, Any]:
        return {
            "message": {
                "token": token,
                "notification": {"title": title, "body": body},
                "data": {k: str(v) for k, v in (data or {}).items()},
                "android": {
                    "priority": "high",
                    "notification": {"channel_id": ANDROID_CHANNEL_ID},
                },
                "apns": {"payload": {"aps": {"sound": "default"}}},
            }
        }

    @staticmethod
    def _fcm_error_code(response: httpx.Response) -> str | None:
        try:
            error = response.json().get("error", {})
        except ValueError:
            return None
        for detail in error.get("details", []) or []:
            if isinstance(detail, dict) and detail.get("errorCode"):
                return str(detail["errorCode"])
        status = error.get("status")
        return str(status) if status else None

    async def send_multicast(
        self,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> tuple[list[str], list[str]]:
        if not tokens:
            return [], []

        try:
            access_token = await self._access_token()
        except Exception as e:
            # Nothing was sent; the fanout job fails and is retried.
            raise RuntimeError(f"Could not get an FCM access token: {e}") from e

        headers = {"Authorization": f"Bearer {access_token}"}
        client = self._http_client or httpx.AsyncClient(timeout=10.0)
        successful: list[str] = []
        invalid: list[str] = []

        async def send_one(token: str) -> None:
            async with self._semaphore:
                try:
                    response = await client.post(
                        self._send_url,
                        json=self._message(token, title, body, data),
                        headers=headers,
                    )
                except httpx.HTTPError as e:
                    logger.warning(f"FCM request failed: {e}")
                    return
            if response.status_code == 200:
                successful.append(token)
                return
            code = self._fcm_error_code(response)
            if code in _DEAD_TOKEN_ERRORS or response.status_code == 404:
                invalid.append(token)
            else:
                logger.warning(f"FCM send failed ({response.status_code}, {code})")

        try:
            await asyncio.gather(*(send_one(t) for t in tokens))
        finally:
            if self._http_client is None:
                await client.aclose()

        return successful, invalid


class FakePushProvider(BasePushProvider):
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.invalid_tokens: set[str] = set()

    async def send_multicast(
        self,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> tuple[list[str], list[str]]:
        success = [t for t in tokens if t not in self.invalid_tokens]
        invalid = [t for t in tokens if t in self.invalid_tokens]
        self.sent_messages.append(
            {
                "tokens": success,
                "title": title,
                "body": body,
                "data": data or {},
            }
        )
        return success, invalid


_fcm_provider: FcmPushProvider | None = None


def get_push_provider() -> BasePushProvider:
    global _fcm_provider
    if settings.APP_ENV == "test":
        return FakePushProvider()
    if settings.PUSH_PROVIDER == "fcm" and settings.FCM_SERVICE_ACCOUNT_JSON:
        if _fcm_provider is None:
            try:
                _fcm_provider = FcmPushProvider(
                    project_id=settings.FCM_PROJECT_ID,
                    service_account_json=settings.FCM_SERVICE_ACCOUNT_JSON,
                )
            except Exception as e:
                logger.error(f"FCM is misconfigured, logging pushes instead: {e}")
                return LogPushProvider()
        return _fcm_provider
    if settings.PUSH_PROVIDER == "fcm":
        logger.warning("PUSH_PROVIDER=fcm but FCM_SERVICE_ACCOUNT_JSON is empty; logging pushes.")
    return LogPushProvider()
