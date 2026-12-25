import hashlib
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import BadRequestError
from app.modules.auth.schemas import (
    LoginRequest,
    ResetPasswordRequest,
    SignupRequest,
    VerifyEmailRequest,
)
from app.modules.auth.service import AuthService
from tests.fakes import FakeEmailProvider, FakeGoogleAuthVerifier
from tests.helpers import age_email_codes

PASSWORD = "Password123!"


@pytest.fixture
def auth_service(
    db_session: AsyncSession,
    fake_email: FakeEmailProvider,
    fake_google: FakeGoogleAuthVerifier,
) -> AuthService:
    return AuthService(session=db_session, email_provider=fake_email, google_verifier=fake_google)


def fixed_codes(*codes: int):
    """Make the service generate the given codes, in order."""
    return patch("app.modules.auth.service.secrets.randbelow", side_effect=list(codes))


async def signup(service: AuthService, email: str) -> None:
    await service.signup(SignupRequest(email=email, password=PASSWORD))


@pytest.mark.asyncio
async def test_signup_sends_a_six_digit_code_stored_as_hmac(
    auth_service: AuthService, fake_email: FakeEmailProvider
):
    email = "hmac@example.com"
    await signup(auth_service, email)

    code = fake_email.get_last_code_for(email)
    assert code is not None and re.fullmatch(r"\d{6}", code)

    user = await auth_service.user_service.get_by_email(email)
    assert user is not None
    token = await auth_service.auth_repo.get_latest_email_token(user.id, "verify")
    assert token is not None
    assert token.attempts == 0
    assert token.token_hash != hashlib.sha256(code.encode()).hexdigest()
    assert token.token_hash == AuthService._hash_email_code(user.id, "verify", code)
    assert token.expires_at - token.created_at <= timedelta(
        minutes=settings.EMAIL_CODE_TTL_MINUTES, seconds=1
    )


@pytest.mark.asyncio
async def test_codes_are_zero_padded(auth_service: AuthService, fake_email: FakeEmailProvider):
    with fixed_codes(42):
        await signup(auth_service, "padded@example.com")
    assert fake_email.get_last_code_for("padded@example.com") == "000042"


@pytest.mark.asyncio
async def test_verify_returns_session_and_code_is_single_use(
    auth_service: AuthService, fake_email: FakeEmailProvider
):
    email = "single-use@example.com"
    await signup(auth_service, email)
    code = fake_email.get_last_code_for(email)
    assert code is not None

    res = await auth_service.verify_email(VerifyEmailRequest(email=email, code=code))
    assert res.access_token and res.refresh_token
    assert res.user.email_verified is True

    with pytest.raises(BadRequestError) as reuse:
        await auth_service.verify_email(VerifyEmailRequest(email=email, code=code))
    assert reuse.value.code == "invalid_code"


@pytest.mark.asyncio
async def test_a_code_only_works_for_the_account_it_was_sent_to(auth_service: AuthService):
    with fixed_codes(111111, 222222):
        await signup(auth_service, "alice@example.com")
        await signup(auth_service, "bob@example.com")

    with pytest.raises(BadRequestError):
        await auth_service.verify_email(
            VerifyEmailRequest(email="alice@example.com", code="222222")
        )
    await auth_service.verify_email(VerifyEmailRequest(email="alice@example.com", code="111111"))


@pytest.mark.asyncio
async def test_wrong_attempts_persist_and_lock_the_code(
    auth_service: AuthService, db_session: AsyncSession
):
    email = "locked@example.com"
    with fixed_codes(123456):
        await signup(auth_service, email)
    await db_session.commit()

    for _ in range(settings.EMAIL_CODE_MAX_ATTEMPTS):
        with pytest.raises(BadRequestError):
            await auth_service.verify_email(VerifyEmailRequest(email=email, code="000000"))
        # The request session is rolled back on error; the attempt must survive that.
        await db_session.rollback()

    user = await auth_service.user_service.get_by_email(email)
    assert user is not None
    token = await auth_service.auth_repo.get_latest_email_token(user.id, "verify")
    assert token is not None
    await db_session.refresh(token)
    assert token.attempts == settings.EMAIL_CODE_MAX_ATTEMPTS

    # Even the correct code no longer works.
    with pytest.raises(BadRequestError):
        await auth_service.verify_email(VerifyEmailRequest(email=email, code="123456"))


@pytest.mark.asyncio
async def test_resend_honours_cooldown_and_replaces_the_old_code(
    auth_service: AuthService, fake_email: FakeEmailProvider, db_session: AsyncSession
):
    email = "cooldown@example.com"
    with fixed_codes(111111, 222222):
        await signup(auth_service, email)

        # Inside the cooldown: nothing is sent, and the first code stays valid.
        await auth_service.resend_verification(email)
        assert fake_email.count_sent_to(email) == 1

        user = await auth_service.user_service.get_by_email(email)
        assert user is not None
        await age_email_codes(
            db_session, user.id, seconds=settings.EMAIL_CODE_RESEND_COOLDOWN_SECONDS + 1
        )
        await auth_service.resend_verification(email)

    assert fake_email.count_sent_to(email) == 2
    assert fake_email.get_last_code_for(email) == "222222"

    with pytest.raises(BadRequestError):
        await auth_service.verify_email(VerifyEmailRequest(email=email, code="111111"))
    await db_session.rollback()
    await auth_service.verify_email(VerifyEmailRequest(email=email, code="222222"))


@pytest.mark.asyncio
async def test_hourly_cap_on_codes_sent(
    auth_service: AuthService,
    fake_email: FakeEmailProvider,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "EMAIL_CODE_RESEND_COOLDOWN_SECONDS", 0)
    email = "hourly@example.com"
    await signup(auth_service, email)

    for _ in range(settings.EMAIL_CODE_MAX_SENDS_PER_HOUR + 2):
        await auth_service.resend_verification(email)

    assert fake_email.count_sent_to(email) == settings.EMAIL_CODE_MAX_SENDS_PER_HOUR


@pytest.mark.asyncio
async def test_password_reset_with_code(
    auth_service: AuthService, fake_email: FakeEmailProvider, db_session: AsyncSession
):
    email = "reset-code@example.com"
    await signup(auth_service, email)
    verify_code = fake_email.get_last_code_for(email)
    assert verify_code is not None
    await auth_service.verify_email(VerifyEmailRequest(email=email, code=verify_code))

    await auth_service.forgot_password(email)
    await auth_service.forgot_password(email)  # inside cooldown: no second email
    reset_code = fake_email.get_last_code_for(email)
    assert reset_code is not None
    assert fake_email.count_sent_to(email) == 2  # verification + one reset

    # A weak password is rejected before the code is checked, so no attempt is used.
    with pytest.raises(BadRequestError) as weak:
        await auth_service.reset_password(
            ResetPasswordRequest(email=email, code=reset_code, new_password="alllowercase1")
        )
    assert weak.value.code == "weak_password"
    user = await auth_service.user_service.get_by_email(email)
    assert user is not None
    token = await auth_service.auth_repo.get_latest_email_token(user.id, "reset")
    assert token is not None and token.attempts == 0

    await auth_service.reset_password(
        ResetPasswordRequest(email=email, code=reset_code, new_password="BrandNewPass123")
    )
    login = await auth_service.login(LoginRequest(email=email, password="BrandNewPass123"))
    assert login.access_token

    with pytest.raises(BadRequestError):
        await auth_service.reset_password(
            ResetPasswordRequest(email=email, code=reset_code, new_password="AnotherPass123")
        )
