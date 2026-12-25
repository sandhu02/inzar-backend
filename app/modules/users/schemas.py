import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    display_name: str | None = None
    role: str
    email_verified: bool = False
    # How the account can sign in, so the app can show "Signed in with Google"
    # and offer "Set password" vs "Change password".
    has_password: bool = False
    google_linked: bool = False
    created_at: datetime
    # Only filled in by GET /me.
    report_count: int | None = None


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Omit to keep the current name; send null or "" to remove it.
    display_name: str | None = Field(default=None, max_length=100)

    @field_validator("display_name")
    @classmethod
    def _clean_display_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = " ".join(v.split())
        return cleaned or None


class UserExportData(BaseModel):
    user: UserResponse
    export_generated_at: datetime
    reports: list[dict[str, Any]] = Field(default_factory=list)
    alert_preferences: dict[str, Any] | None = None
    devices: list[dict[str, Any]] = Field(default_factory=list)
    flags_submitted: int = 0
    notes: list[str] = Field(default_factory=list)
