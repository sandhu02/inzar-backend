import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.alerts.models import AlertPreference, DeviceToken
from app.modules.auth.models import EmailToken, RefreshToken
from app.modules.users.models import User

# Deleted accounts keep their row (reports point at it) but lose every personal
# detail. The address is unique per user and never receives mail.
DELETED_EMAIL_DOMAIN = "deleted.inzar.app"


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, user_id: uuid.UUID, include_deleted: bool = False) -> User | None:
        stmt = select(User).where(User.id == user_id)
        if not include_deleted:
            stmt = stmt.where(User.deleted_at.is_(None))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        stmt = select(User).where(
            func.lower(User.email) == email.lower().strip(), User.deleted_at.is_(None)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_google_sub(self, google_sub: str) -> User | None:
        stmt = select(User).where(User.google_sub == google_sub, User.deleted_at.is_(None))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def create(
        self,
        email: str,
        password_hash: str | None = None,
        display_name: str | None = None,
        role: str = "user",
        google_sub: str | None = None,
        email_verified_at: datetime | None = None,
    ) -> User:
        user = User(
            email=email.lower().strip(),
            password_hash=password_hash,
            display_name=display_name,
            role=role,
            google_sub=google_sub,
            email_verified_at=email_verified_at,
        )
        self.session.add(user)
        await self.session.flush()
        return user

    async def update(self, user: User, **kwargs: object) -> User:
        for key, value in kwargs.items():
            setattr(user, key, value)
        await self.session.flush()
        return user

    async def soft_delete(self, user: User) -> None:
        """Delete the account: end every session, drop alert settings, devices and
        pending codes, and strip personal details from the row.

        Freeing the email and Google identity lets the person sign up again later
        instead of hitting a unique-constraint error."""
        now = datetime.now(UTC)
        await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await self.session.execute(delete(EmailToken).where(EmailToken.user_id == user.id))
        await self.session.execute(delete(DeviceToken).where(DeviceToken.user_id == user.id))
        await self.session.execute(
            delete(AlertPreference).where(AlertPreference.user_id == user.id)
        )

        user.email = f"deleted-{user.id.hex}@{DELETED_EMAIL_DOMAIN}"
        user.password_hash = None
        user.display_name = None
        user.google_sub = None
        user.deleted_at = now
        await self.session.flush()
