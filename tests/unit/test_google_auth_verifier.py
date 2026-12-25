from typing import Any

import pytest

from app.core.errors import UnauthorizedError
from app.integrations.google_auth import verifier as verifier_module
from app.integrations.google_auth.verifier import (
    GoogleAuthNotConfiguredError,
    GoogleAuthVerifier,
)

WEB_CLIENT_ID = "1234-web.apps.googleusercontent.com"


@pytest.mark.asyncio
async def test_refuses_when_only_placeholder_client_id_is_configured() -> None:
    verifier = GoogleAuthVerifier(["your-google-client-id.apps.googleusercontent.com"])

    with pytest.raises(GoogleAuthNotConfiguredError) as exc_info:
        await verifier.verify_id_token("any-token")

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    ["google_dev_token_1700000000", "google_user_123_me@gmail.com", "dev_token", "test_token"],
)
async def test_dev_style_tokens_are_not_accepted(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    def reject(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ValueError("Wrong number of segments in token")

    monkeypatch.setattr(verifier_module.id_token, "verify_oauth2_token", reject)
    verifier = GoogleAuthVerifier([WEB_CLIENT_ID])

    with pytest.raises(UnauthorizedError) as exc_info:
        await verifier.verify_id_token(token)

    assert exc_info.value.code == "invalid_google_token"


@pytest.mark.asyncio
async def test_checks_audience_against_every_configured_client_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_verify(token: str, _request: Any, audience: Any = None) -> dict[str, Any]:
        seen["token"] = token
        seen["audience"] = audience
        return {"sub": "1", "email": "real.person@gmail.com", "email_verified": True}

    monkeypatch.setattr(verifier_module.id_token, "verify_oauth2_token", fake_verify)
    verifier = GoogleAuthVerifier(["ios-client-id", WEB_CLIENT_ID])

    claims = await verifier.verify_id_token("real-token")

    assert claims["email"] == "real.person@gmail.com"
    assert seen == {"token": "real-token", "audience": ["ios-client-id", WEB_CLIENT_ID]}
