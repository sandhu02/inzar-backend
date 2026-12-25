import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import EmailToken, RefreshToken


class AuthRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_refresh_token(
        self,
        user_id: uuid.UUID,
        token_hash: str,
        family_id: uuid.UUID,
        expires_at: datetime,
        user_agent: str | None = None,
    ) -> RefreshToken:
        token = RefreshToken(
            user_id=user_id,
            token_hash=token_hash,
            family_id=family_id,
            expires_at=expires_at,
            user_agent=user_agent,
        )
        self.session.add(token)
        await self.session.flush()
        return token

    async def get_refresh_token_by_hash(self, token_hash: str) -> RefreshToken | None:
        stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def revoke_refresh_token(
        self, token: RefreshToken, replaced_by: uuid.UUID | None = None
    ) -> None:
        token.revoked_at = datetime.now(UTC)
        token.replaced_by = replaced_by
        await self.session.flush()

    async def revoke_refresh_token_family(self, family_id: uuid.UUID) -> None:
        now = datetime.now(UTC)
        stmt = (
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def revoke_all_user_refresh_tokens(self, user_id: uuid.UUID) -> None:
        now = datetime.now(UTC)
        stmt = (
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def create_email_token(
        self,
        user_id: uuid.UUID,
        purpose: str,
        token_hash: str,
        expires_at: datetime,
    ) -> EmailToken:
        token = EmailToken(
            user_id=user_id,
            purpose=purpose,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        self.session.add(token)
        await self.session.flush()
        return token

    async def get_latest_email_token(self, user_id: uuid.UUID, purpose: str) -> EmailToken | None:
        stmt = (
            select(EmailToken)
            .where(EmailToken.user_id == user_id, EmailToken.purpose == purpose)
            .order_by(EmailToken.created_at.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def count_email_tokens_since(
        self, user_id: uuid.UUID, purpose: str, since: datetime
    ) -> int:
        stmt = select(func.count(EmailToken.id)).where(
            EmailToken.user_id == user_id,
            EmailToken.purpose == purpose,
            EmailToken.created_at >= since,
        )
        result = await self.session.execute(stmt)
        return int(result.scalar_one())

    async def expire_active_email_tokens(
        self, user_id: uuid.UUID, purpose: str, now: datetime
    ) -> None:
        stmt = (
            update(EmailToken)
            .where(
                EmailToken.user_id == user_id,
                EmailToken.purpose == purpose,
                EmailToken.used_at.is_(None),
                EmailToken.expires_at > now,
            )
            .values(expires_at=now)
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def get_active_email_token_for_update(
        self, user_id: uuid.UUID, purpose: str, now: datetime, max_attempts: int
    ) -> EmailToken | None:
        """Lock and return the newest unused, unexpired code that still has attempts left."""
        stmt = (
            select(EmailToken)
            .where(
                EmailToken.user_id == user_id,
                EmailToken.purpose == purpose,
                EmailToken.used_at.is_(None),
                EmailToken.expires_at > now,
                EmailToken.attempts < max_attempts,
            )
            .order_by(EmailToken.created_at.desc())
            .limit(1)
            .with_for_update()
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def increment_email_token_attempts(self, token: EmailToken) -> None:
        token.attempts += 1
        await self.session.flush()

    async def mark_email_token_used(self, token: EmailToken) -> None:
        token.used_at = datetime.now(UTC)
        await self.session.flush()
