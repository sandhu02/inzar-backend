import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import EmailToken


async def age_email_codes(session: AsyncSession, user_id: uuid.UUID, seconds: int) -> None:
    """Shift a user's email codes into the past, e.g. to step past the resend cooldown."""
    result = await session.execute(select(EmailToken).where(EmailToken.user_id == user_id))
    for token in result.scalars():
        token.created_at -= timedelta(seconds=seconds)
    await session.commit()
