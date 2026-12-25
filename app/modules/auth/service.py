import asyncio
import hashlib
import hmac
import logging
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import (
    AppError,
    BadRequestError,
    ConflictError,
    ForbiddenError,
    UnauthorizedError,
)
from app.core.security import (
    create_access_token,
    hash_password,
    validate_password_strength,
    verify_password,
)
from app.integrations.email.provider import BaseEmailProvider
from app.integrations.google_auth.verifier import BaseGoogleAuthVerifier
from app.modules.auth.constants import EMAIL_CODE_DIGITS, EmailCodePurpose
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas import (
    GoogleLoginRequest,
    LoginRequest,
    LogoutRequest,
    RefreshTokenRequest,
    ResetPasswordRequest,
    SignupRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from app.modules.users.models import User
from app.modules.users.service import UserService

logger = logging.getLogger("inzar.auth")


class AuthService:
    def __init__(
        self,
        session: AsyncSession,
        email_provider: BaseEmailProvider,
        google_verifier: BaseGoogleAuthVerifier,
    ) -> None:
        self.session = session
        self.auth_repo = AuthRepository(session)
        self.user_service = UserService(session)
        self.email_provider = email_provider
        self.google_verifier = google_verifier

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _hash_email_code(user_id: uuid.UUID, purpose: EmailCodePurpose, code: str) -> str:
        # Keyed hash: a plain SHA-256 of one of 1M possible codes is trivial to reverse.
        message = f"email-code:{purpose}:{user_id}:{code}".encode()
        return hmac.new(settings.SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()

    @staticmethod
    def _invalid_code_error() -> BadRequestError:
        return BadRequestError("Invalid or expired code", code="invalid_code")

    async def _email_code_allowed(
        self, user_id: uuid.UUID, purpose: EmailCodePurpose, now: datetime
    ) -> bool:
        """Enforce the resend cooldown and the hourly cap on codes sent to one user."""
        latest = await self.auth_repo.get_latest_email_token(user_id, purpose)
        cooldown = timedelta(seconds=settings.EMAIL_CODE_RESEND_COOLDOWN_SECONDS)
        if latest is not None and latest.created_at > now - cooldown:
            logger.info(
                "Email code not sent: resend cooldown active",
                extra={"extra_data": {"user_id": str(user_id), "purpose": purpose}},
            )
            return False

        sent_last_hour = await self.auth_repo.count_email_tokens_since(
            user_id, purpose, now - timedelta(hours=1)
        )
        if sent_last_hour >= settings.EMAIL_CODE_MAX_SENDS_PER_HOUR:
            logger.warning(
                "Email code not sent: hourly limit reached",
                extra={"extra_data": {"user_id": str(user_id), "purpose": purpose}},
            )
            return False
        return True

    async def _create_email_code(
        self, user_id: uuid.UUID, purpose: EmailCodePurpose, now: datetime
    ) -> str:
        """Store a new code (hashed) and invalidate any older active codes."""
        await self.auth_repo.expire_active_email_tokens(user_id, purpose, now)
        code = f"{secrets.randbelow(10**EMAIL_CODE_DIGITS):0{EMAIL_CODE_DIGITS}d}"
        await self.auth_repo.create_email_token(
            user_id=user_id,
            purpose=purpose,
            token_hash=self._hash_email_code(user_id, purpose, code),
            expires_at=now + timedelta(minutes=settings.EMAIL_CODE_TTL_MINUTES),
        )
        return code

    async def _redeem_email_code(
        self, user_id: uuid.UUID, purpose: EmailCodePurpose, code: str
    ) -> None:
        """Consume the user's active code, counting failed attempts against it."""
        token = await self.auth_repo.get_active_email_token_for_update(
            user_id, purpose, datetime.now(UTC), settings.EMAIL_CODE_MAX_ATTEMPTS
        )
        if token is None:
            raise self._invalid_code_error()

        if not hmac.compare_digest(token.token_hash, self._hash_email_code(user_id, purpose, code)):
            await self.auth_repo.increment_email_token_attempts(token)
            # The error response rolls the request back, so persist the attempt first.
            await self.session.commit()
            raise self._invalid_code_error()

        await self.auth_repo.mark_email_token_used(token)

    async def _issue_token_pair(
        self,
        user: User,
        user_agent: str | None = None,
        family_id: uuid.UUID | None = None,
    ) -> tuple[str, str, int]:
        """Issue access token and a hashed rotating refresh token."""
        access_token = create_access_token(user_id=str(user.id), role=user.role)

        raw_refresh_token = secrets.token_urlsafe(48)
        refresh_hash = self._hash_token(raw_refresh_token)
        refresh_family = family_id or uuid.uuid4()
        expires_at = datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_TTL_DAYS)

        await self.auth_repo.create_refresh_token(
            user_id=user.id,
            token_hash=refresh_hash,
            family_id=refresh_family,
            expires_at=expires_at,
            user_agent=user_agent,
        )

        expires_in = settings.ACCESS_TOKEN_TTL_MINUTES * 60
        return access_token, raw_refresh_token, expires_in

    async def signup(self, data: SignupRequest, user_agent: str | None = None) -> TokenResponse:
        # Check duplicate email
        existing = await self.user_service.get_by_email(data.email)
        if existing:
            raise ConflictError("User with this email already exists", code="user_exists")

        validate_password_strength(data.password)
        hashed_pwd = await asyncio.to_thread(hash_password, data.password)

        user = await self.user_service.create_user(
            email=data.email,
            password_hash=hashed_pwd,
            display_name=data.display_name,
            role="user",
        )

        code = await self._create_email_code(user.id, "verify", datetime.now(UTC))
        if not await self.email_provider.send_verification_email(user.email, code):
            raise AppError(
                message="Could not send verification email. Please try again later.",
                code="email_delivery_failed",
                status_code=503,
            )

        access_token, refresh_token, expires_in = await self._issue_token_pair(user, user_agent)
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=self.user_service._to_response(user),
        )

    async def login(self, data: LoginRequest, user_agent: str | None = None) -> TokenResponse:
        stage_started = time.perf_counter()
        logger.info(
            "Login user lookup started",
            extra={"extra_data": {"stage": "user_lookup"}},
        )
        user = await self.user_service.get_by_email(data.email)
        logger.info(
            "Login user lookup completed",
            extra={
                "extra_data": {
                    "stage": "user_lookup",
                    "duration_ms": round((time.perf_counter() - stage_started) * 1000, 2),
                    "found": user is not None,
                }
            },
        )
        # Prevent user enumeration: identical response if user doesn't exist or password mismatch.
        if not user or not user.password_hash:
            raise UnauthorizedError("Invalid email or password", code="invalid_credentials")

        stage_started = time.perf_counter()
        logger.info(
            "Login password verification started",
            extra={"extra_data": {"stage": "password_verification"}},
        )
        password_valid = await asyncio.to_thread(
            verify_password,
            data.password,
            user.password_hash,
        )
        logger.info(
            "Login password verification completed",
            extra={
                "extra_data": {
                    "stage": "password_verification",
                    "duration_ms": round((time.perf_counter() - stage_started) * 1000, 2),
                    "valid": password_valid,
                }
            },
        )
        if not password_valid:
            raise UnauthorizedError("Invalid email or password", code="invalid_credentials")

        if user.is_suspended:
            raise ForbiddenError("Your account has been suspended", code="account_suspended")

        if user.email_verified_at is None:
            raise ForbiddenError(
                "Please verify your email before signing in",
                code="email_not_verified",
            )

        stage_started = time.perf_counter()
        logger.info(
            "Login session creation started",
            extra={"extra_data": {"stage": "session_creation"}},
        )
        access_token, refresh_token, expires_in = await self._issue_token_pair(user, user_agent)
        logger.info(
            "Login session creation completed",
            extra={
                "extra_data": {
                    "stage": "session_creation",
                    "duration_ms": round((time.perf_counter() - stage_started) * 1000, 2),
                }
            },
        )
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=self.user_service._to_response(user),
        )

    async def google_login(
        self, data: GoogleLoginRequest, user_agent: str | None = None
    ) -> TokenResponse:
        claims = await self.google_verifier.verify_id_token(data.id_token)
        google_sub = claims.get("sub")
        email = claims.get("email")
        email_verified = claims.get("email_verified", False)
        display_name = claims.get("name")

        if not google_sub or not email:
            raise UnauthorizedError("Invalid Google ID token claims", code="invalid_google_token")

        if not email_verified:
            raise BadRequestError("Google email is not verified", code="unverified_google_email")

        # 1. Match by google_sub
        user = await self.user_service.get_by_google_sub(google_sub)

        # 2. Match by email if not found
        if not user:
            user = await self.user_service.get_by_email(email)
            if user:
                # Link google_sub
                await self.user_service.repository.update(
                    user,
                    google_sub=google_sub,
                    email_verified_at=user.email_verified_at or datetime.now(UTC),
                )
            else:
                # Create new user
                user = await self.user_service.create_user(
                    email=email,
                    display_name=display_name,
                    google_sub=google_sub,
                    email_verified_at=datetime.now(UTC),
                    role="user",
                )

        # Fill in the Google profile name for accounts that never set one.
        if display_name and not user.display_name:
            await self.user_service.repository.update(user, display_name=display_name)

        if user.is_suspended:
            raise ForbiddenError("Your account has been suspended", code="account_suspended")

        access_token, refresh_token, expires_in = await self._issue_token_pair(user, user_agent)
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=self.user_service._to_response(user),
        )

    async def refresh_tokens(
        self, data: RefreshTokenRequest, user_agent: str | None = None
    ) -> TokenResponse:
        token_hash = self._hash_token(data.refresh_token)
        token = await self.auth_repo.get_refresh_token_by_hash(token_hash)

        if not token:
            raise UnauthorizedError("Invalid refresh token", code="invalid_token")

        now = datetime.now(UTC)

        # Reuse detection: If token was already revoked, someone is reusing an old token!
        if token.revoked_at is not None:
            logger.warning(
                f"Refresh token reuse detected for user {token.user_id}, family {token.family_id}. Revoking entire family."
            )
            await self.auth_repo.revoke_refresh_token_family(token.family_id)
            await self.session.commit()
            raise UnauthorizedError(
                "Compromised refresh token detected. All sessions in this chain have been revoked.",
                code="token_compromised",
            )

        if token.expires_at < now:
            raise UnauthorizedError("Refresh token expired", code="token_expired")

        user = await self.user_service.repository.get_by_id(token.user_id)
        if user is None:
            # Deleted account: its sessions are over (401 tells the app to sign out).
            raise UnauthorizedError("Account has been deleted", code="account_deleted")
        if user.is_suspended:
            raise ForbiddenError("Your account has been suspended", code="account_suspended")

        # Generate new token in the same family
        raw_refresh_token = secrets.token_urlsafe(48)
        new_refresh_hash = self._hash_token(raw_refresh_token)
        new_expiry = now + timedelta(days=settings.REFRESH_TOKEN_TTL_DAYS)

        new_token = await self.auth_repo.create_refresh_token(
            user_id=user.id,
            token_hash=new_refresh_hash,
            family_id=token.family_id,
            expires_at=new_expiry,
            user_agent=user_agent,
        )

        # Revoke the used token and mark replaced_by
        await self.auth_repo.revoke_refresh_token(token, replaced_by=new_token.id)

        access_token = create_access_token(user_id=str(user.id), role=user.role)
        expires_in = settings.ACCESS_TOKEN_TTL_MINUTES * 60

        return TokenResponse(
            access_token=access_token,
            refresh_token=raw_refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=self.user_service._to_response(user),
        )

    async def logout(self, data: LogoutRequest) -> None:
        token_hash = self._hash_token(data.refresh_token)
        token = await self.auth_repo.get_refresh_token_by_hash(token_hash)
        if token and token.revoked_at is None:
            await self.auth_repo.revoke_refresh_token(token)

    async def verify_email(
        self, data: VerifyEmailRequest, user_agent: str | None = None
    ) -> TokenResponse:
        """Redeem a verification code and start a session, so the app skips a second login."""
        user = await self.user_service.get_by_email(data.email)
        if user is None or user.email_verified_at is not None:
            raise self._invalid_code_error()

        await self._redeem_email_code(user.id, "verify", data.code)
        await self.user_service.set_email_verified(user.id)

        if user.is_suspended:
            raise ForbiddenError("Your account has been suspended", code="account_suspended")

        access_token, refresh_token, expires_in = await self._issue_token_pair(user, user_agent)
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=self.user_service._to_response(user),
        )

    async def resend_verification(self, email: str) -> None:
        if not self.email_provider.can_deliver_email:
            raise AppError(
                message="Email delivery is not configured on the server.",
                code="email_delivery_unavailable",
                status_code=503,
            )

        user = await self.user_service.get_by_email(email)
        if not user or user.email_verified_at:
            return

        # A rate-limited request gets the same generic response; the previous code stays valid.
        now = datetime.now(UTC)
        if not await self._email_code_allowed(user.id, "verify", now):
            return

        code = await self._create_email_code(user.id, "verify", now)
        if not await self.email_provider.send_verification_email(user.email, code):
            raise AppError(
                message="Could not send verification email. Please try again later.",
                code="email_delivery_failed",
                status_code=503,
            )

    async def forgot_password(self, email: str) -> None:
        """Email a reset code. Accounts created with Google get one too, which is
        how they add a password. The response never says whether the email exists."""
        if not self.email_provider.can_deliver_email:
            raise AppError(
                message="Email delivery is not configured on the server.",
                code="email_delivery_unavailable",
                status_code=503,
            )

        user = await self.user_service.get_by_email(email)
        if not user or user.is_suspended:
            return

        now = datetime.now(UTC)
        if not await self._email_code_allowed(user.id, "reset", now):
            return

        code = await self._create_email_code(user.id, "reset", now)
        if not await self.email_provider.send_password_reset_email(user.email, code):
            # Same answer as success so the endpoint can't be used to probe for
            # accounts; the person can request another code after the cooldown.
            logger.error(
                "Password reset email could not be sent",
                extra={"extra_data": {"user_id": str(user.id)}},
            )

    async def reset_password(self, data: ResetPasswordRequest) -> None:
        # Check the password first so a weak one doesn't burn a code attempt.
        validate_password_strength(data.new_password)

        user = await self.user_service.get_by_email(data.email)
        if user is None:
            raise self._invalid_code_error()

        await self._redeem_email_code(user.id, "reset", data.code)
        hashed_pwd = await asyncio.to_thread(hash_password, data.new_password)

        await self.user_service.update_password(user.id, hashed_pwd)
        # Revoke all active sessions on password change
        await self.auth_repo.revoke_all_user_refresh_tokens(user.id)
