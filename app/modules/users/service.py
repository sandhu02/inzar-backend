import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.modules.alerts.service import AlertService
from app.modules.incidents.service import IncidentService
from app.modules.users.models import User
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import UserExportData, UserResponse, UserUpdate

# Enough to cover any real account; the export is a one-off download.
EXPORT_REPORT_LIMIT = 10_000


class UserService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = UserRepository(session)

    def _to_response(self, user: User, report_count: int | None = None) -> UserResponse:
        return UserResponse(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            role=user.role,
            email_verified=user.email_verified_at is not None,
            has_password=user.password_hash is not None,
            google_linked=user.google_sub is not None,
            created_at=user.created_at,
            report_count=report_count,
        )

    def _incidents(self) -> IncidentService:
        return IncidentService(self.session)

    async def get_user_by_id(self, user_id: uuid.UUID) -> User:
        user = await self.repository.get_by_id(user_id)
        if not user:
            raise NotFoundError("User not found", code="user_not_found")
        return user

    async def get_by_email(self, email: str) -> User | None:
        return await self.repository.get_by_email(email)

    async def get_by_google_sub(self, google_sub: str) -> User | None:
        return await self.repository.get_by_google_sub(google_sub)

    async def create_user(
        self,
        email: str,
        password_hash: str | None = None,
        display_name: str | None = None,
        role: str = "user",
        google_sub: str | None = None,
        email_verified_at: datetime | None = None,
    ) -> User:
        return await self.repository.create(
            email=email,
            password_hash=password_hash,
            display_name=display_name,
            role=role,
            google_sub=google_sub,
            email_verified_at=email_verified_at,
        )

    async def set_email_verified(self, user_id: uuid.UUID) -> None:
        user = await self.get_user_by_id(user_id)
        await self.repository.update(user, email_verified_at=datetime.now(UTC))

    async def update_password(self, user_id: uuid.UUID, password_hash: str) -> None:
        user = await self.get_user_by_id(user_id)
        await self.repository.update(user, password_hash=password_hash)

    async def get_profile(self, user_id: uuid.UUID) -> UserResponse:
        user = await self.get_user_by_id(user_id)
        report_count = await self._incidents().count_reports_by(user.id)
        return self._to_response(user, report_count=report_count)

    async def update_profile(self, user_id: uuid.UUID, data: UserUpdate) -> UserResponse:
        user = await self.get_user_by_id(user_id)
        changes = data.model_dump(exclude_unset=True)
        if "display_name" in changes:
            user = await self.repository.update(user, display_name=changes["display_name"])
        report_count = await self._incidents().count_reports_by(user.id)
        return self._to_response(user, report_count=report_count)

    async def delete_account(self, user_id: uuid.UUID) -> None:
        user = await self.get_user_by_id(user_id)
        await self.repository.soft_delete(user)

    async def export_data(self, user_id: uuid.UUID) -> UserExportData:
        user = await self.get_user_by_id(user_id)
        incidents = self._incidents()
        reports = await incidents.export_reports(user.id, limit=EXPORT_REPORT_LIMIT)
        alert_preferences, devices = await AlertService(self.session).export_for_user(user.id)

        return UserExportData(
            user=self._to_response(user, report_count=len(reports)),
            export_generated_at=datetime.now(UTC),
            reports=reports,
            alert_preferences=alert_preferences,
            devices=devices,
            flags_submitted=await incidents.count_flags_by(user.id),
            notes=[
                "Report locations are the approximate (~200 m) positions shown publicly.",
                "Your name is never shown on reports.",
            ],
        )

    async def admin_update_user(
        self,
        user_id: uuid.UUID,
        role: str | None = None,
        is_suspended: bool | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        user = await self.get_user_by_id(user_id)
        before = {"role": user.role, "is_suspended": user.is_suspended}
        updates: dict[str, Any] = {}
        if role is not None:
            updates["role"] = role
        if is_suspended is not None:
            updates["is_suspended"] = is_suspended
        if updates:
            await self.repository.update(user, **updates)
        after = {"role": user.role, "is_suspended": user.is_suspended}
        return before, after
