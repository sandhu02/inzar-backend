import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings as app_settings
from app.core.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    GoneError,
    NotFoundError,
    RateLimitExceededError,
)
from app.core.geo import fuzz_coordinates, haversine_distance_m, validate_bbox, validate_coordinates
from app.integrations.cloudinary.service import BaseCloudinaryService, get_cloudinary_service
from app.jobs.queue import JobQueue
from app.modules.categories.models import Category
from app.modules.categories.service import CategoryService
from app.modules.incidents.models import Incident
from app.modules.incidents.repository import IncidentRepository
from app.modules.incidents.schemas import (
    IncidentClusterResponse,
    IncidentCreate,
    IncidentFlagCreate,
    IncidentFlagResponse,
    IncidentMapItemResponse,
    IncidentPublicDetailResponse,
    IncidentResolveResponse,
    IncidentResubmitRequest,
    IncidentResubmitResponse,
    IncidentStatusResponse,
    IncidentSubmissionResponse,
    MediaConfirmRequest,
    MediaConfirmResponse,
    MediaUploadParamsResponse,
    ReporterIncidentResponse,
)
from app.modules.settings.service import SettingsService
from app.modules.users.models import User

STAFF_ROLES = ("admin", "moderator")
LIVE_LIFECYCLES = ("active", "stale")


logger = logging.getLogger("inzar.incidents")


@dataclass(frozen=True)
class LifecycleSweepResult:
    expired: int
    stale: int
    reactivated: int


def _age_minutes(since: datetime, now: datetime) -> int:
    return max(0, int((now - since).total_seconds() / 60))


def _is_staff(user: User | None) -> bool:
    return user is not None and user.role in STAFF_ROLES


class IncidentService:
    def __init__(
        self,
        session: AsyncSession,
        cloudinary_service: BaseCloudinaryService | None = None,
    ) -> None:
        self.session = session
        self.repo = IncidentRepository(session)
        self.category_service = CategoryService(session)
        self.settings_service = SettingsService(session)
        self.cloudinary = cloudinary_service or get_cloudinary_service()
        self.queue = JobQueue(session)

    async def get_incident_by_id(
        self, incident_id: uuid.UUID, include_media: bool = False
    ) -> Incident:
        incident = await self.repo.get_by_id(incident_id, include_media=include_media)
        if not incident:
            raise NotFoundError(code="incident_not_found", message="Incident not found.")
        return incident

    async def update_incident_for_moderation(
        self, incident: Incident, updates: dict[str, Any]
    ) -> Incident:
        return await self.repo.update(incident, updates)

    async def _categories_by_id(self) -> dict[uuid.UUID, Category]:
        """All categories (inactive too: old reports can use them), loaded once per call."""
        return {c.id: c for c in await self.category_service.list_all_categories()}

    def _require_reporter(self, incident: Incident, user: User, action: str) -> None:
        if incident.reporter_id != user.id and not _is_staff(user):
            raise ForbiddenError(
                code="forbidden", message=f"Cannot {action} another user's report."
            )

    async def delete_unpublished(self, incident_id: uuid.UUID, reporter: User) -> None:
        """The reporter discards a report that never went live: its photo never
        arrived, or it was not approved. Live reports stay (others rely on them)."""
        incident = await self.get_incident_by_id(incident_id, include_media=True)
        self._require_reporter(incident, reporter, "delete")
        if incident.review_status not in ("awaiting_media", "rejected"):
            raise ConflictError(
                code="incident_not_deletable",
                message="Only a report that is not live can be deleted.",
            )
        public_ids = [m.cloudinary_public_id for m in incident.media]
        await self.repo.delete(incident)
        await self.session.commit()
        for public_id in public_ids:
            try:
                await self.cloudinary.delete_asset(public_id)
            except Exception:  # the photo is unreachable now either way
                logger.warning("Could not delete Cloudinary asset %s", public_id)

    # ------------------------------------------------------------------ submit

    async def submit_incident(
        self,
        reporter: User,
        data: IncidentCreate,
    ) -> IncidentSubmissionResponse:
        # 1. Suspended check
        if reporter.is_suspended:
            raise ForbiddenError(code="account_suspended", message="Account is suspended.")

        # 2. Settings checks
        settings = await self.settings_service.get_global_settings()
        now = datetime.now(UTC)

        if settings.min_account_age_minutes_to_report > 0:
            min_age = timedelta(minutes=settings.min_account_age_minutes_to_report)
            if (now - reporter.created_at) < min_age:
                raise ForbiddenError(
                    code="account_too_new",
                    message="Account is too new to submit incident reports.",
                )

        if len(data.description) > settings.max_description_length:
            raise BadRequestError(
                code="description_too_long",
                message=f"Description exceeds maximum length of {settings.max_description_length} characters.",
            )

        # 3. Rate limiting per user per hour
        recent_count = await self.repo.count_user_reports_since(
            reporter.id, now - timedelta(hours=1)
        )
        if recent_count >= settings.max_reports_per_user_per_hour:
            raise RateLimitExceededError(
                code="report_rate_limit_exceeded",
                message="Report submission limit reached for this hour. Please try again later.",
            )

        # 4. Category validity
        category = await self.category_service.get_category_by_id(data.category_id)
        if not category.is_active:
            raise BadRequestError(
                code="category_inactive",
                message="Selected category is currently inactive.",
            )

        # 5. Coordinate validation & deterministic fuzzing
        validate_coordinates(data.latitude, data.longitude)
        incident_id = uuid.uuid4()
        fuzzed_lat, fuzzed_lon = fuzz_coordinates(
            lat=data.latitude,
            lon=data.longitude,
            seed=str(incident_id),
            fuzz_distance_m=float(settings.fuzz_distance_m),
        )

        # 6. Create incident in DB
        incident = await self.repo.create_incident(
            reporter_id=reporter.id,
            category_id=data.category_id,
            title=data.title,
            description=data.description,
            exact_lat=data.latitude,
            exact_lon=data.longitude,
            fuzzed_lat=fuzzed_lat,
            fuzzed_lon=fuzzed_lon,
            place_label=data.place_label,
        )

        # 7. Generate signed upload parameters for Cloudinary
        upload_params = self.cloudinary.generate_upload_signature(incident.id)

        await self.session.commit()

        return IncidentSubmissionResponse(
            incident_id=incident.id,
            review_status=incident.review_status,
            upload_params=upload_params,
        )

    async def get_upload_params(
        self, incident_id: uuid.UUID, reporter: User
    ) -> MediaUploadParamsResponse:
        """New signed upload parameters for a report still waiting for its photo.

        Signatures expire after an hour, so an upload retried later (for example
        after the app restarted) needs fresh ones."""
        incident = await self.get_incident_by_id(incident_id)
        self._require_reporter(incident, reporter, "upload a photo for")
        if incident.review_status != "awaiting_media":
            raise ConflictError(
                code="photo_not_expected",
                message="This report is not waiting for a photo.",
            )
        return MediaUploadParamsResponse(
            incident_id=incident.id,
            review_status=incident.review_status,
            upload_params=self.cloudinary.generate_upload_signature(incident.id),
        )

    async def confirm_media(
        self,
        incident_id: uuid.UUID,
        reporter: User,
        data: MediaConfirmRequest,
    ) -> MediaConfirmResponse:
        incident = await self.repo.get_by_id(incident_id, include_media=True)
        if not incident:
            raise NotFoundError(code="incident_not_found", message="Incident not found.")

        self._require_reporter(incident, reporter, "confirm media for")

        # Idempotency: the photo was already confirmed (e.g. the app retried
        # after losing the first response).
        if incident.review_status in (
            "checking",
            "published",
            "needs_review",
            "review_unavailable",
        ):
            existing_media = incident.media[0] if incident.media else None
            media_id = existing_media.id if existing_media else uuid.uuid4()
            return MediaConfirmResponse(
                incident_id=incident.id,
                review_status=incident.review_status,
                media_id=media_id,
            )

        if incident.review_status != "awaiting_media":
            # A rejected report takes a new photo only through /resubmit.
            raise ConflictError(
                code="photo_not_expected",
                message="This report is not waiting for a photo.",
            )

        # Verify asset with Cloudinary
        asset_info = await self.cloudinary.verify_asset(data.cloudinary_public_id)
        if not asset_info:
            raise BadRequestError(
                code="media_verification_failed",
                message="Cloudinary asset could not be verified or does not exist.",
            )

        # Only accept an asset uploaded with this report's signed parameters,
        # never someone else's photo. Accounts with fixed folders put the folder
        # in the public id; accounts with dynamic folders report it as the
        # asset's folder instead.
        expected_folder = f"{app_settings.CLOUDINARY_UPLOAD_FOLDER}/{incident.id}"
        in_report_folder = data.cloudinary_public_id.startswith(f"{expected_folder}/") or (
            asset_info.get("asset_folder") == expected_folder
        )
        if not in_report_folder:
            raise BadRequestError(
                code="media_not_for_incident",
                message="The uploaded photo does not belong to this report.",
            )

        media = await self.repo.create_media(
            incident_id=incident.id,
            cloudinary_public_id=data.cloudinary_public_id,
            secure_url=asset_info.get("secure_url", data.secure_url),
            width=asset_info.get("width") or data.width,
            height=asset_info.get("height") or data.height,
            bytes_count=asset_info.get("bytes") or data.bytes,
            format_ext=asset_info.get("format") or data.format,
            status="confirmed",
        )

        # Advance to checking and enqueue review job
        await self.repo.update(
            incident,
            {"review_status": "checking"},
        )

        await self.queue.enqueue(
            job_type="review_incident",
            payload={"incident_id": str(incident.id)},
        )

        await self.session.commit()

        return MediaConfirmResponse(
            incident_id=incident.id,
            review_status="checking",
            media_id=media.id,
        )

    async def get_incident_status(
        self, incident_id: uuid.UUID, viewer: User
    ) -> IncidentStatusResponse:
        incident = await self.get_incident_by_id(incident_id)
        self._require_reporter(incident, viewer, "check the status of")

        return IncidentStatusResponse(
            id=incident.id,
            review_status=incident.review_status,
            review_reason=incident.review_reason,
            verification_label=incident.verification_label,
            lifecycle_status=incident.lifecycle_status,
            published_at=incident.published_at,
        )

    async def resubmit_incident(
        self,
        incident_id: uuid.UUID,
        reporter: User,
        data: IncidentResubmitRequest,
    ) -> IncidentResubmitResponse:
        incident = await self.get_incident_by_id(incident_id)

        if incident.reporter_id != reporter.id and reporter.role != "admin":
            raise ForbiddenError(code="forbidden", message="Cannot resubmit another user's report.")

        if incident.review_status != "rejected":
            raise BadRequestError(
                code="invalid_state_for_resubmission",
                message="Only rejected incidents can be resubmitted.",
            )

        updates: dict[str, Any] = {
            "review_status": "awaiting_media",
            "review_reason": None,
            "verification_label": "none",
        }
        if data.category_id and data.category_id != incident.category_id:
            category = await self.category_service.get_category_by_id(data.category_id)
            if not category.is_active:
                raise BadRequestError(
                    code="category_inactive",
                    message="Selected category is currently inactive.",
                )
            updates["category_id"] = category.id
        if data.title:
            updates["title"] = data.title
        if data.description:
            settings = await self.settings_service.get_global_settings()
            if len(data.description) > settings.max_description_length:
                raise BadRequestError(
                    code="description_too_long",
                    message=f"Description exceeds maximum length of {settings.max_description_length} characters.",
                )
            updates["description"] = data.description

        await self.repo.update(incident, updates)
        upload_params = self.cloudinary.generate_upload_signature(incident.id)

        await self.session.commit()

        return IncidentResubmitResponse(
            incident_id=incident.id,
            review_status="awaiting_media",
            upload_params=upload_params,
        )

    # ------------------------------------------------------------------ reads

    async def list_my_incidents(
        self,
        reporter: User,
        review_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ReporterIncidentResponse]:
        incidents = await self.repo.list_by_reporter(
            reporter_id=reporter.id,
            review_status=review_status,
            limit=limit,
            offset=offset,
        )
        categories = await self._categories_by_id()
        now = datetime.now(UTC)

        results: list[ReporterIncidentResponse] = []
        for inc in incidents:
            category = categories.get(inc.category_id)
            media_url = inc.media[0].secure_url if inc.media else None
            results.append(
                ReporterIncidentResponse(
                    id=inc.id,
                    category_id=inc.category_id,
                    category_slug=category.slug if category else "other_hazard",
                    title=inc.title,
                    description=inc.description,
                    latitude=inc.public_lat,
                    longitude=inc.public_lon,
                    place_label=inc.place_label,
                    review_status=inc.review_status,
                    review_reason=inc.review_reason,
                    verification_label=inc.verification_label,
                    lifecycle_status=inc.lifecycle_status,
                    reported_at=inc.reported_at,
                    published_at=inc.published_at,
                    resolved_at=inc.resolved_at,
                    age_minutes=_age_minutes(inc.reported_at, now),
                    media_url=media_url,
                )
            )
        return results

    async def count_my_incidents(self, reporter: User) -> int:
        return await self.repo.count_by_reporter(reporter.id)

    async def count_reports_by(self, user_id: uuid.UUID) -> int:
        return await self.repo.count_by_reporter(user_id)

    async def count_flags_by(self, user_id: uuid.UUID) -> int:
        return await self.repo.count_flags_by_user(user_id)

    async def export_reports(self, reporter_id: uuid.UUID, limit: int) -> list[dict[str, Any]]:
        """A user's reports for their data export. Locations are the approximate
        public positions, never the exact ones."""
        incidents = await self.repo.list_by_reporter(reporter_id=reporter_id, limit=limit)
        categories = await self._categories_by_id()
        reports: list[dict[str, Any]] = []
        for inc in incidents:
            category = categories.get(inc.category_id)
            reports.append(
                {
                    "id": str(inc.id),
                    "category": category.slug if category else None,
                    "title": inc.title,
                    "description": inc.description,
                    "approximate_latitude": inc.public_lat,
                    "approximate_longitude": inc.public_lon,
                    "place_label": inc.place_label,
                    "review_status": inc.review_status,
                    "review_reason": inc.review_reason,
                    "verification_label": inc.verification_label,
                    "lifecycle_status": inc.lifecycle_status,
                    "reported_at": inc.reported_at.isoformat(),
                    "published_at": inc.published_at.isoformat() if inc.published_at else None,
                    "resolved_at": inc.resolved_at.isoformat() if inc.resolved_at else None,
                    "photos": [m.secure_url for m in inc.media],
                }
            )
        return reports

    async def get_public_incident_details(
        self,
        incident_id: uuid.UUID,
        client_lat: float | None = None,
        client_lon: float | None = None,
        viewer: User | None = None,
    ) -> IncidentPublicDetailResponse:
        incident = await self.repo.get_by_id(incident_id, include_media=True)
        if not incident:
            raise NotFoundError(code="incident_not_found", message="Incident not found.")

        is_mine = viewer is not None and incident.reporter_id == viewer.id
        # The reporter (and moderators) can open the report in any state, e.g.
        # to see why it was not approved. Everyone else sees live reports only.
        if not (is_mine or _is_staff(viewer)):
            if incident.review_status != "published":
                raise NotFoundError(
                    code="incident_not_found", message="Incident not found or unpublished."
                )
            if incident.lifecycle_status == "expired":
                raise GoneError(code="incident_expired", message="This incident has expired.")

        now = datetime.now(UTC)

        distance_m = None
        if client_lat is not None and client_lon is not None:
            distance_m = round(
                haversine_distance_m(
                    client_lat, client_lon, incident.public_lat, incident.public_lon
                ),
                1,
            )

        category = (await self._categories_by_id()).get(incident.category_id)
        media_url = incident.media[0].secure_url if incident.media else None
        my_flags = await self.repo.list_user_flag_types(incident.id, viewer.id) if viewer else []

        return IncidentPublicDetailResponse(
            id=incident.id,
            category_id=incident.category_id,
            category_slug=category.slug if category else "other_hazard",
            title=incident.title,
            description=incident.description,
            latitude=incident.public_lat,
            longitude=incident.public_lon,
            place_label=incident.place_label,
            review_status=incident.review_status,
            verification_label=incident.verification_label,
            lifecycle_status=incident.lifecycle_status,
            reported_at=incident.reported_at,
            published_at=incident.published_at,
            last_confirmed_at=incident.last_confirmed_at,
            resolved_at=incident.resolved_at,
            age_minutes=_age_minutes(incident.reported_at, now),
            distance_m=distance_m,
            media_url=media_url,
            confirm_count=await self.repo.count_confirmers(incident.id),
            is_mine=is_mine,
            my_flags=my_flags,
            review_reason=(incident.review_reason if (is_mine or _is_staff(viewer)) else None),
        )

    def _map_item(
        self,
        incident: Incident,
        category: Category | None,
        now: datetime,
        distance_m: float | None,
    ) -> IncidentMapItemResponse:
        return IncidentMapItemResponse(
            id=incident.id,
            category_id=incident.category_id,
            category_slug=category.slug if category else "other_hazard",
            title=incident.title,
            description=incident.description,
            latitude=incident.public_lat,
            longitude=incident.public_lon,
            place_label=incident.place_label,
            urgency=category.urgency if category else "routine",
            age_minutes=_age_minutes(incident.reported_at, now),
            reported_at=incident.reported_at,
            distance_m=round(distance_m, 1) if distance_m is not None else None,
            verification_label=incident.verification_label,
            lifecycle_status=incident.lifecycle_status,
            last_confirmed_at=incident.last_confirmed_at,
            media_thumbnail_url=incident.media[0].secure_url if incident.media else None,
        )

    async def search_map_incidents(
        self,
        center_lat: float | None = None,
        center_lon: float | None = None,
        radius_km: float | None = None,
        min_lat: float | None = None,
        min_lon: float | None = None,
        max_lat: float | None = None,
        max_lon: float | None = None,
        category_id: uuid.UUID | None = None,
        clustered: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[IncidentMapItemResponse] | list[IncidentClusterResponse]:
        settings = await self.settings_service.get_global_settings()
        now = datetime.now(UTC)

        # 1. Bounding box query
        if (
            min_lat is not None
            and min_lon is not None
            and max_lat is not None
            and max_lon is not None
        ):
            validate_bbox(min_lat, min_lon, max_lat, max_lon)
            incidents = await self.repo.search_by_bbox(
                min_lat=min_lat,
                min_lon=min_lon,
                max_lat=max_lat,
                max_lon=max_lon,
                category_id=category_id,
                limit=limit,
                offset=offset,
            )
            categories = await self._categories_by_id()
            distance_origin = (
                (center_lat, center_lon)
                if center_lat is not None and center_lon is not None
                else None
            )
            items: list[IncidentMapItemResponse] = []
            for inc in incidents:
                distance = (
                    haversine_distance_m(
                        distance_origin[0], distance_origin[1], inc.public_lat, inc.public_lon
                    )
                    if distance_origin
                    else None
                )
                items.append(self._map_item(inc, categories.get(inc.category_id), now, distance))
            return items

        # 2. Center + Radius query
        if center_lat is None or center_lon is None:
            raise BadRequestError(
                code="missing_query_parameters",
                message="Either (center_lat, center_lon, radius_km) or bounding box parameters are required.",
            )

        validate_coordinates(center_lat, center_lon)
        eff_radius_km = min(radius_km or 10.0, float(settings.max_search_radius_km))
        radius_meters = eff_radius_km * 1000.0

        if clustered:
            clusters_raw = await self.repo.cluster_by_radius(
                center_lat=center_lat,
                center_lon=center_lon,
                radius_meters=radius_meters,
                category_id=category_id,
            )
            return [IncidentClusterResponse.model_validate(c) for c in clusters_raw]

        pairs = await self.repo.search_by_radius(
            center_lat=center_lat,
            center_lon=center_lon,
            radius_meters=radius_meters,
            category_id=category_id,
            limit=limit,
            offset=offset,
        )
        categories = await self._categories_by_id()
        return [
            self._map_item(inc, categories.get(inc.category_id), now, dist_m)
            for inc, dist_m in pairs
        ]

    # ------------------------------------------------------------------ community

    async def submit_flag(
        self,
        incident_id: uuid.UUID,
        user: User,
        data: IncidentFlagCreate,
    ) -> IncidentFlagResponse:
        incident = await self.get_incident_by_id(incident_id)

        if (
            incident.review_status != "published"
            or incident.lifecycle_status not in LIVE_LIFECYCLES
        ):
            raise BadRequestError(
                code="incident_not_active",
                message="This report is no longer active.",
            )

        if incident.reporter_id == user.id:
            raise BadRequestError(
                code="cannot_flag_own_report",
                message="You can't flag your own report. To close it, mark it resolved.",
            )

        existing = await self.repo.get_flag(
            incident_id=incident_id,
            user_id=user.id,
            flag_type=data.type,
        )
        if existing:
            raise ConflictError(
                code="flag_already_submitted",
                message=f"You have already submitted a '{data.type}' flag for this incident.",
            )

        flag = await self.repo.create_flag(
            incident_id=incident_id,
            user_id=user.id,
            flag_type=data.type,
            note=data.note,
        )

        settings = await self.settings_service.get_global_settings()
        now = datetime.now(UTC)

        if data.type in ("abuse", "incorrect"):
            # Enough distinct people doubting a report hides it until a
            # moderator checks it.
            count = await self.repo.count_abuse_or_incorrect_flags(incident_id)
            if count >= settings.abuse_flag_hide_threshold:
                await self.repo.update(
                    incident,
                    {
                        "review_status": "needs_review",
                        "review_reason": f"Automatically hidden due to {count} community flags",
                    },
                )

        elif data.type == "resolved":
            count = await self.repo.count_flags_by_type(incident_id, "resolved")
            category = await self.category_service.get_category_by_id(incident.category_id)
            if count >= category.resolve_flag_threshold:
                await self.repo.update(
                    incident,
                    {"lifecycle_status": "resolved", "resolved_at": now},
                )
                await self.queue.enqueue(
                    job_type="fanout_alerts",
                    payload={"incident_id": str(incident.id), "kind": "resolved"},
                )

        elif data.type == "confirm":
            # Someone else can see it too: the report is still current.
            category = await self.category_service.get_category_by_id(incident.category_id)
            confirmations = await self.repo.count_confirmers(incident_id)
            updates: dict[str, Any] = {
                "last_confirmed_at": now,
                "lifecycle_status": "active",
            }
            # Don't let a report people are still confirming expire under them.
            still_relevant_until = now + timedelta(minutes=category.stale_after_minutes)
            if incident.expires_at is None or incident.expires_at < still_relevant_until:
                updates["expires_at"] = still_relevant_until
            if confirmations >= settings.corroboration_threshold:
                updates["verification_label"] = "community_corroborated"
            await self.repo.update(incident, updates)

        confirm_count = await self.repo.count_confirmers(incident_id)
        await self.session.commit()

        return IncidentFlagResponse(
            id=flag.id,
            incident_id=flag.incident_id,
            type=flag.type,
            created_at=flag.created_at,
            verification_label=incident.verification_label,
            lifecycle_status=incident.lifecycle_status,
            confirm_count=confirm_count,
        )

    async def resolve_by_reporter(
        self,
        incident_id: uuid.UUID,
        user: User,
    ) -> IncidentResolveResponse:
        incident = await self.get_incident_by_id(incident_id)

        if incident.reporter_id != user.id and not _is_staff(user):
            raise ForbiddenError(
                code="forbidden", message="Only the reporter or admin can resolve this incident."
            )

        if incident.lifecycle_status == "resolved" and incident.resolved_at is not None:
            # Already resolved: answer the same way again.
            return IncidentResolveResponse(
                incident_id=incident.id,
                lifecycle_status="resolved",
                resolved_at=incident.resolved_at,
            )

        if incident.review_status != "published" or incident.lifecycle_status == "expired":
            raise BadRequestError(
                code="incident_not_active",
                message="Only a live report can be marked resolved.",
            )

        now = datetime.now(UTC)
        await self.repo.update(
            incident,
            {
                "lifecycle_status": "resolved",
                "resolved_at": now,
            },
        )
        # Tell the people who were alerted about it.
        await self.queue.enqueue(
            job_type="fanout_alerts",
            payload={"incident_id": str(incident.id), "kind": "resolved"},
        )
        await self.session.commit()

        return IncidentResolveResponse(
            incident_id=incident.id,
            lifecycle_status="resolved",
            resolved_at=now,
        )

    # ------------------------------------------------------------------ lifecycle

    async def run_lifecycle_sweep(self) -> LifecycleSweepResult:
        """Expire reports past their time, mark unconfirmed ones stale, and make
        recently confirmed stale ones active again."""
        now = datetime.now(UTC)
        expired = await self.repo.expire_due(now)
        stale = await self.repo.mark_stale(now)
        reactivated = await self.repo.reactivate_confirmed(now)
        await self.session.commit()
        return LifecycleSweepResult(expired=expired, stale=stale, reactivated=reactivated)
