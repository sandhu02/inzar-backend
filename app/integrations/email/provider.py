import logging
from abc import ABC, abstractmethod
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from typing import Any

import aiosmtplib
import httpx

from app.core.config import settings

logger = logging.getLogger("inzar.integrations.email")


def _code_email(heading: str, intro: str, code: str, footer: str) -> tuple[str, str]:
    """Build the (html, text) bodies for an email that carries a one-time code."""
    ttl = settings.EMAIL_CODE_TTL_MINUTES
    text = f"{intro}\n\nYour Inzar code is: {code}\n\nThis code expires in {ttl} minutes.\n{footer}"
    html = f"""\
<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:480px;margin:0 auto;padding:24px;color:#101318">
  <p style="font-size:13px;font-weight:700;letter-spacing:2px;color:#FF5B35;margin:0 0 24px">INZAR</p>
  <h1 style="font-size:22px;margin:0 0 12px">{heading}</h1>
  <p style="font-size:15px;line-height:1.5;color:#4A5361;margin:0 0 24px">{intro}</p>
  <p style="font-family:'SFMono-Regular',Consolas,'Roboto Mono',monospace;font-size:32px;font-weight:700;letter-spacing:10px;background:#F0EDE6;border-radius:12px;padding:16px 0;text-align:center;margin:0 0 24px">{code}</p>
  <p style="font-size:14px;line-height:1.5;color:#4A5361;margin:0 0 8px">This code expires in {ttl} minutes.</p>
  <p style="font-size:13px;line-height:1.5;color:#6C7684;margin:0">{footer}</p>
</div>"""
    return html, text


class BaseEmailProvider(ABC):
    @property
    def can_deliver_email(self) -> bool:
        return True

    @abstractmethod
    async def send_email(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str,
    ) -> bool:
        """Send an email."""
        pass

    async def send_verification_email(self, to_email: str, code: str) -> bool:
        html, text = _code_email(
            heading="Verify your email",
            intro="Enter this code in the Inzar app to finish setting up your account.",
            code=code,
            footer="If you didn't create an Inzar account, you can ignore this email.",
        )
        return await self.send_email(
            to_email, f"{code} is your Inzar verification code", html, text
        )

    async def send_password_reset_email(self, to_email: str, code: str) -> bool:
        html, text = _code_email(
            heading="Reset your password",
            intro="Enter this code in the Inzar app to choose a new password.",
            code=code,
            footer="If you didn't ask to reset your password, you can ignore this email.",
        )
        return await self.send_email(
            to_email, f"{code} is your Inzar password reset code", html, text
        )


class ConsoleEmailProvider(BaseEmailProvider):
    @property
    def can_deliver_email(self) -> bool:
        return False

    def __init__(self) -> None:
        self.sent_emails: list[dict[str, Any]] = []

    async def send_email(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str,
    ) -> bool:
        email_data = {
            "to": to_email,
            "subject": subject,
            "html": html_content,
            "text": text_content,
        }
        self.sent_emails.append(email_data)
        logger.info(
            f"[Console Email] To: {to_email} | Subject: {subject} | Content: {text_content}"
        )
        return True


class ResendEmailProvider(BaseEmailProvider):
    def __init__(self, api_key: str, from_address: str) -> None:
        self.api_key = api_key
        self.from_address = from_address
        self.endpoint = "https://api.resend.com/emails"

    @property
    def can_deliver_email(self) -> bool:
        return (
            bool(self.api_key.strip())
            and not self.api_key.strip().lower().startswith("re_placeholder")
            and bool(self.from_address.strip())
        )

    async def send_email(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str,
    ) -> bool:
        if not self.can_deliver_email:
            logger.error("Resend email delivery is not configured.")
            return False

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "from": self.from_address,
            "to": [to_email],
            "subject": subject,
            "html": html_content,
            "text": text_content,
        }
        async with httpx.AsyncClient() as client:
            try:
                res = await client.post(self.endpoint, json=payload, headers=headers, timeout=10.0)
                if res.status_code in (200, 201):
                    return True
                logger.error(
                    "Resend rejected an email request with status %s: %s",
                    res.status_code,
                    res.text,
                )
                return False
            except httpx.HTTPError as exc:
                logger.error("Resend email request failed: %s", type(exc).__name__)
                return False


class SmtpEmailProvider(BaseEmailProvider):
    """Sends mail through an SMTP server, e.g. Gmail with an app password.

    Port 465 uses implicit TLS; any other port upgrades with STARTTLS.
    """

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        from_address: str,
        timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.from_address = from_address
        self.timeout = timeout

    @property
    def can_deliver_email(self) -> bool:
        return all(
            value.strip() for value in (self.host, self.username, self.password, self.from_address)
        )

    def _build_message(
        self, to_email: str, subject: str, html_content: str, text_content: str
    ) -> EmailMessage:
        sender_domain = parseaddr(self.from_address)[1].rpartition("@")[2] or None
        message = EmailMessage()
        message["From"] = self.from_address
        message["To"] = to_email
        message["Subject"] = subject
        message["Date"] = formatdate(usegmt=True)
        message["Message-ID"] = make_msgid(domain=sender_domain)
        message.set_content(text_content)
        message.add_alternative(html_content, subtype="html")
        return message

    async def send_email(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str,
    ) -> bool:
        if not self.can_deliver_email:
            logger.error("SMTP email delivery is not configured.")
            return False

        implicit_tls = self.port == 465
        try:
            await aiosmtplib.send(
                self._build_message(to_email, subject, html_content, text_content),
                hostname=self.host,
                port=self.port,
                username=self.username,
                password=self.password,
                use_tls=implicit_tls,
                start_tls=not implicit_tls,
                timeout=self.timeout,
            )
            return True
        except aiosmtplib.SMTPAuthenticationError:
            logger.error(
                "SMTP login was rejected by %s. Check SMTP_USERNAME and SMTP_PASSWORD "
                "(Gmail requires a 16-character app password, not your account password).",
                self.host,
            )
            return False
        except (aiosmtplib.SMTPException, OSError) as exc:
            logger.error("SMTP email request failed: %s: %s", type(exc).__name__, exc)
            return False


# Singleton instances
_console_provider = ConsoleEmailProvider()


def get_email_provider() -> BaseEmailProvider:
    if settings.EMAIL_PROVIDER == "resend":
        return ResendEmailProvider(settings.RESEND_API_KEY, settings.EMAIL_FROM)
    if settings.EMAIL_PROVIDER == "smtp":
        return SmtpEmailProvider(
            host=settings.SMTP_HOST,
            port=settings.SMTP_PORT,
            username=settings.SMTP_USERNAME,
            password=settings.SMTP_PASSWORD,
            from_address=settings.EMAIL_FROM,
            timeout=settings.SMTP_TIMEOUT_SECONDS,
        )
    return _console_provider
