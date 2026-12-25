import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.review.provider import BaseReviewProvider, get_review_provider
from app.jobs.queue import JobQueue
from app.modules.categories.repository import CategoryRepository
from app.modules.incidents.repository import IncidentRepository
from app.modules.settings.service import SettingsService

logger = logging.getLogger("jobs.review_incident")

REVIEW_UNAVAILABLE_REASON = (
    "Automatic review is unavailable right now. A moderator will review your report."
)


async def handle_review_incident(
    payload: dict[str, Any],
    session: AsyncSession,
    review_provider: BaseReviewProvider | None = None,
) -> None:
    """Review a report whose photo has arrived.

    A provider error propagates so the worker retries the job with backoff; if
    every attempt fails, handle_review_dead_letter hands the report to a person.
    """
    incident_id_str = payload.get("incident_id")
    if not incident_id_str:
        logger.error("Missing incident_id in review job payload")
        return

    incident_id = uuid.UUID(incident_id_str)
    incident_repo = IncidentRepository(session)
    category_repo = CategoryRepository(session)
    settings_service = SettingsService(session)
    queue = JobQueue(session)

    incident = await incident_repo.get_by_id(incident_id, include_media=True)
    if not incident:
        logger.warning(f"Incident {incident_id} not found for review")
        return

    # A moderator may have decided already, or the reporter resubmitted and a
    # newer review job owns the report now.
    if incident.review_status != "checking":
        logger.info(
            f"Incident {incident_id} is '{incident.review_status}', not 'checking'; skipping review."
        )
        return

    category = await category_repo.get_by_id(incident.category_id)
    if not category:
        logger.error(f"Category {incident.category_id} not found for incident {incident_id}")
        return

    global_settings = await settings_service.get_global_settings()
    provider = review_provider or get_review_provider()

    # Media is ordered newest first; a resubmission's photo replaces the old one.
    photo_url = next((m.secure_url for m in incident.media if m.status == "confirmed"), None)

    incident_data = {
        "id": str(incident.id),
        "title": incident.title,
        "description": incident.description,
        "category_slug": category.slug,
        "photo_url": photo_url,
    }
    category_data = {
        "slug": category.slug,
        "name": category.name,
        "require_manual_review": category.require_manual_review,
        "urgency": category.urgency,
    }

    decision = await provider.review(
        incident_data=incident_data,
        category_data=category_data,
        review_mode=global_settings.review_mode,
    )

    now = datetime.now(UTC)

    if decision.decision == "approved":
        updates: dict[str, Any] = {
            "review_status": "published",
            "review_reason": decision.reason,
            "published_at": now,
            "expires_at": now + timedelta(minutes=category.default_ttl_minutes),
            "lifecycle_status": "active",
        }
        if decision.ai_reviewed:
            updates["verification_label"] = "ai_reviewed"
        await incident_repo.update(incident, updates)
        await queue.enqueue(
            job_type="fanout_alerts",
            payload={"incident_id": str(incident.id), "kind": "new"},
        )
        logger.info(f"Incident {incident_id} published successfully.")

    elif decision.decision == "needs_review":
        await incident_repo.update(
            incident,
            {
                "review_status": "needs_review",
                "review_reason": decision.reason or "Moderator review required",
            },
        )
        logger.info(f"Incident {incident_id} moved to needs_review.")

    elif decision.decision == "rejected":
        await incident_repo.update(
            incident,
            {
                "review_status": "rejected",
                "review_reason": decision.reason or "Report rejected during review",
            },
        )
        logger.info(f"Incident {incident_id} rejected.")


async def handle_review_dead_letter(
    payload: dict[str, Any], session: AsyncSession, error: str
) -> None:
    """Every review attempt failed: queue the report for a moderator instead of
    leaving it stuck in 'checking' forever."""
    incident_id_str = payload.get("incident_id")
    if not incident_id_str:
        return

    incident_repo = IncidentRepository(session)
    incident = await incident_repo.get_by_id(uuid.UUID(incident_id_str))
    if not incident or incident.review_status != "checking":
        return

    await incident_repo.update(
        incident,
        {"review_status": "needs_review", "review_reason": REVIEW_UNAVAILABLE_REASON},
    )
    logger.warning(
        f"Review failed for incident {incident_id_str} after all retries ({error}); "
        "moved to needs_review."
    )
