from unittest.mock import AsyncMock, patch

import aiosmtplib
import pytest

from app.core.config import settings
from app.integrations.email.provider import (
    ConsoleEmailProvider,
    ResendEmailProvider,
    SmtpEmailProvider,
    get_email_provider,
)


@pytest.mark.asyncio
async def test_console_email_provider():
    provider = ConsoleEmailProvider()
    assert provider.can_deliver_email is False
    ok = await provider.send_verification_email("user@example.com", "token123")
    assert ok is True
    assert len(provider.sent_emails) == 1
    assert provider.sent_emails[0]["to"] == "user@example.com"

    ok_reset = await provider.send_password_reset_email("user@example.com", "reset123")
    assert ok_reset is True
    assert len(provider.sent_emails) == 2


@pytest.mark.asyncio
async def test_resend_email_provider():
    # Without api key -> logs warning and returns False
    empty_provider = ResendEmailProvider(api_key="", from_address="test@inzar.app")
    assert empty_provider.can_deliver_email is False
    assert await empty_provider.send_email("to@example.com", "Sub", "<p>hi</p>", "hi") is False
    assert (
        ResendEmailProvider(
            api_key="re_placeholder", from_address="test@inzar.app"
        ).can_deliver_email
        is False
    )

    # With mocked httpx
    provider = ResendEmailProvider(api_key="re_12345", from_address="test@inzar.app")
    assert provider.can_deliver_email is True
    with patch("httpx.AsyncClient.post") as mock_post:
        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        ok = await provider.send_email("to@example.com", "Sub", "<p>hi</p>", "hi")
        assert ok is True

        mock_resp.status_code = 403
        assert await provider.send_email("to@example.com", "Sub", "<p>hi</p>", "hi") is False

    # Provider factory
    assert get_email_provider() is not None


def _smtp_provider(port: int = 587, password: str = "abcdabcdabcdabcd") -> SmtpEmailProvider:
    return SmtpEmailProvider(
        host="smtp.gmail.com",
        port=port,
        username="me@gmail.com",
        password=password,
        from_address="Inzar <me@gmail.com>",
    )


def test_smtp_provider_requires_credentials():
    assert _smtp_provider().can_deliver_email is True
    assert _smtp_provider(password="").can_deliver_email is False


@pytest.mark.asyncio
async def test_smtp_provider_sends_multipart_message_over_starttls():
    provider = _smtp_provider()
    with patch("app.integrations.email.provider.aiosmtplib.send", new_callable=AsyncMock) as send:
        ok = await provider.send_verification_email("to@example.com", "042917")

    assert ok is True
    message = send.call_args.args[0]
    kwargs = send.call_args.kwargs
    assert kwargs["hostname"] == "smtp.gmail.com"
    assert kwargs["port"] == 587
    assert kwargs["start_tls"] is True and kwargs["use_tls"] is False
    assert kwargs["username"] == "me@gmail.com"
    assert message["From"] == "Inzar <me@gmail.com>"
    assert message["To"] == "to@example.com"
    assert "042917" in message["Subject"]
    assert message["Message-ID"].endswith("@gmail.com>")
    text_part = message.get_body(preferencelist=("plain",))
    html_part = message.get_body(preferencelist=("html",))
    assert "Your Inzar code is: 042917" in text_part.get_content()
    assert "042917" in html_part.get_content()


@pytest.mark.asyncio
async def test_smtp_provider_uses_implicit_tls_on_port_465():
    with patch("app.integrations.email.provider.aiosmtplib.send", new_callable=AsyncMock) as send:
        assert await _smtp_provider(port=465).send_email("to@example.com", "S", "<p>h</p>", "h")
    assert send.call_args.kwargs["use_tls"] is True
    assert send.call_args.kwargs["start_tls"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        aiosmtplib.SMTPAuthenticationError(535, "Username and Password not accepted"),
        aiosmtplib.SMTPConnectError("connection refused"),
        OSError("network unreachable"),
    ],
)
async def test_smtp_provider_reports_failures_as_false(error: Exception):
    with patch(
        "app.integrations.email.provider.aiosmtplib.send",
        new_callable=AsyncMock,
        side_effect=error,
    ):
        assert await _smtp_provider().send_email("to@example.com", "S", "<p>h</p>", "h") is False


@pytest.mark.asyncio
async def test_unconfigured_smtp_provider_does_not_connect():
    with patch("app.integrations.email.provider.aiosmtplib.send", new_callable=AsyncMock) as send:
        assert await _smtp_provider(password="").send_email("to@x.com", "S", "h", "h") is False
    send.assert_not_called()


def test_factory_returns_smtp_provider(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "SMTP_PORT", 465)
    provider = get_email_provider()
    assert isinstance(provider, SmtpEmailProvider)
    assert provider.port == 465
