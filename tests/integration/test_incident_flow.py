"""Report lifecycle through the API: submit, photo, review, community, lifecycle."""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import rate_limiter
from app.core.security import create_access_token
from app.integrations.cloudinary.service import FakeCloudinaryService
from app.integrations.review.provider import FakeReviewProvider
from app.jobs.handlers.review_incident import handle_review_dead_letter, handle_review_incident
from app.jobs.models import Job
from app.modules.categories.models import Category
from app.modules.categories.repository import CategoryRepository
from app.modules.incidents.models import Incident
from app.modules.incidents.service import IncidentService
from app.modules.users.models import User
from app.modules.users.service import UserService


@pytest.fixture(autouse=True)
def fake_cloudinary(monkeypatch: pytest.MonkeyPatch) -> FakeCloudinaryService:
    fake = FakeCloudinaryService()
    monkeypatch.setattr("app.modules.incidents.service.get_cloudinary_service", lambda: fake)
    rate_limiter.reset()
    return fake


@pytest.fixture
async def category(db_session: AsyncSession) -> AsyncGenerator[Category, None]:
    cat = await CategoryRepository(db_session).create_category(
        slug=f"fire-{uuid.uuid4().hex[:8]}",
        name="Fire",
        icon_key="flame",
        color_hex="#FF5722",
        sort_order=1,
        urgency="high",
        default_ttl_minutes=720,
        stale_after_minutes=120,
        resolve_flag_threshold=2,
        notify_throttle_minutes=30,
        notify_by_default=True,
        require_manual_review=False,
    )
    await db_session.commit()
    yield cat


async def _user(db_session: AsyncSession, label: str) -> tuple[User, dict[str, str]]:
    user = await UserService(db_session).create_user(
        email=f"{label}-{uuid.uuid4().hex[:6]}@example.com",
        email_verified_at=datetime.now(UTC),
    )
    await db_session.commit()
    token = create_access_token(str(user.id), user.role)
    return user, {"Authorization": f"Bearer {token}"}


async def _submit(client: AsyncClient, headers: dict[str, str], category: Category) -> Any:
    res = await client.post(
        "/api/v1/incidents",
        headers=headers,
        json={
            "category_id": str(category.id),
            "title": "Smoke from a shop",
            "description": "Thick smoke coming out of a shop on the main road",
            "latitude": 33.7294,
            "longitude": 73.0560,
            "place_label": "Main road",
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _confirm_photo(
    client: AsyncClient, headers: dict[str, str], submission: dict[str, Any]
) -> Any:
    params = submission["upload_params"]
    public_id = f"{params['folder']}/{params['public_id']}"
    return await client.post(
        f"/api/v1/incidents/{submission['incident_id']}/media/confirm",
        headers=headers,
        json={
            "cloudinary_public_id": public_id,
            "secure_url": f"https://res.cloudinary.com/fake/image/upload/{public_id}.jpg",
        },
    )


async def _publish(
    client: AsyncClient,
    db_session: AsyncSession,
    headers: dict[str, str],
    category: Category,
    ai_reviewed: bool = True,
) -> str:
    submission = await _submit(client, headers, category)
    res = await _confirm_photo(client, headers, submission)
    assert res.status_code == 200, res.text
    await handle_review_incident(
        {"incident_id": submission["incident_id"]},
        db_session,
        review_provider=FakeReviewProvider("approved", ai_reviewed=ai_reviewed),
    )
    await db_session.commit()
    return str(submission["incident_id"])


async def _incident(db_session: AsyncSession, incident_id: str) -> Incident:
    """The row as it is now in the database (the API wrote it in another session)."""
    incident = await db_session.get(Incident, uuid.UUID(incident_id), populate_existing=True)
    assert incident is not None
    return incident


async def test_report_goes_live_after_photo_and_ai_review(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    reporter, headers = await _user(db_session, "reporter")
    incident_id = await _publish(client, db_session, headers, category)

    incident = await _incident(db_session, incident_id)
    assert incident.review_status == "published"
    assert incident.verification_label == "ai_reviewed"

    jobs = (await db_session.execute(select(Job).where(Job.type == "fanout_alerts"))).scalars()
    assert any(j.payload.get("incident_id") == incident_id for j in jobs)

    public = await client.get(f"/api/v1/incidents/{incident_id}")
    assert public.status_code == 200
    body = public.json()
    assert body["category_slug"] == category.slug
    assert body["is_mine"] is False
    assert body["review_reason"] is None

    mine = await client.get(f"/api/v1/incidents/{incident_id}", headers=headers)
    assert mine.json()["is_mine"] is True

    nearby = await client.get(
        "/api/v1/incidents", params={"lat": 33.7294, "lon": 73.0560, "radius_km": 5}
    )
    item = next(i for i in nearby.json() if i["id"] == incident_id)
    assert item["category_slug"] == category.slug
    assert item["description"].startswith("Thick smoke")
    assert item["reported_at"]


async def test_policy_approval_is_not_labelled_ai_reviewed(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    incident_id = await _publish(client, db_session, headers, category, ai_reviewed=False)

    incident = await _incident(db_session, incident_id)
    assert incident.review_status == "published"
    assert incident.verification_label == "none"


async def test_photo_must_belong_to_the_report(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    submission = await _submit(client, headers, category)

    res = await client.post(
        f"/api/v1/incidents/{submission['incident_id']}/media/confirm",
        headers=headers,
        json={
            "cloudinary_public_id": f"inzar/incidents/{uuid.uuid4()}/photo_other",
            "secure_url": "https://res.cloudinary.com/fake/image/upload/other.jpg",
        },
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "media_not_for_incident"


async def test_reporter_can_open_and_track_an_unpublished_report(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    _, other_headers = await _user(db_session, "other")
    submission = await _submit(client, headers, category)
    incident_id = submission["incident_id"]

    assert (await client.get(f"/api/v1/incidents/{incident_id}")).status_code == 404
    mine = await client.get(f"/api/v1/incidents/{incident_id}", headers=headers)
    assert mine.status_code == 200
    assert mine.json()["review_status"] == "awaiting_media"

    assert (await client.get(f"/api/v1/incidents/{incident_id}/status")).status_code == 401
    other = await client.get(f"/api/v1/incidents/{incident_id}/status", headers=other_headers)
    assert other.status_code == 403
    status = await client.get(f"/api/v1/incidents/{incident_id}/status", headers=headers)
    assert status.json()["review_status"] == "awaiting_media"


async def test_upload_params_can_be_refreshed_until_the_photo_arrives(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    submission = await _submit(client, headers, category)
    incident_id = submission["incident_id"]

    fresh = await client.post(
        f"/api/v1/incidents/{incident_id}/media/upload-params", headers=headers
    )
    assert fresh.status_code == 200
    assert fresh.json()["upload_params"]["signature"]

    assert (await _confirm_photo(client, headers, submission)).status_code == 200
    again = await client.post(
        f"/api/v1/incidents/{incident_id}/media/upload-params", headers=headers
    )
    assert again.status_code == 409


async def test_confirmations_corroborate_but_doubts_do_not(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    incident_id = await _publish(client, db_session, headers, category, ai_reviewed=False)
    _, first = await _user(db_session, "first")
    _, second = await _user(db_session, "second")
    _, doubter = await _user(db_session, "doubter")

    own = await client.post(
        f"/api/v1/incidents/{incident_id}/flags", headers=headers, json={"type": "confirm"}
    )
    assert own.status_code == 400

    doubt = await client.post(
        f"/api/v1/incidents/{incident_id}/flags", headers=doubter, json={"type": "incorrect"}
    )
    assert doubt.status_code == 201
    assert doubt.json()["verification_label"] == "none"

    res = await client.post(
        f"/api/v1/incidents/{incident_id}/flags", headers=first, json={"type": "confirm"}
    )
    assert res.json()["confirm_count"] == 1
    assert res.json()["verification_label"] == "none"

    res = await client.post(
        f"/api/v1/incidents/{incident_id}/flags", headers=second, json={"type": "confirm"}
    )
    assert res.json()["verification_label"] == "community_corroborated"

    duplicate = await client.post(
        f"/api/v1/incidents/{incident_id}/flags", headers=second, json={"type": "confirm"}
    )
    assert duplicate.status_code == 409

    detail = await client.get(f"/api/v1/incidents/{incident_id}", headers=second)
    assert detail.json()["my_flags"] == ["confirm"]
    assert detail.json()["confirm_count"] == 2


async def test_reporter_resolves_and_watchers_are_told(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    _, stranger = await _user(db_session, "stranger")
    incident_id = await _publish(client, db_session, headers, category)

    forbidden = await client.post(f"/api/v1/incidents/{incident_id}/resolve", headers=stranger)
    assert forbidden.status_code == 403

    res = await client.post(f"/api/v1/incidents/{incident_id}/resolve", headers=headers)
    assert res.status_code == 200
    assert res.json()["lifecycle_status"] == "resolved"

    jobs = (await db_session.execute(select(Job).where(Job.type == "fanout_alerts"))).scalars()
    assert any(
        j.payload.get("incident_id") == incident_id and j.payload.get("kind") == "resolved"
        for j in jobs
    )


async def test_lifecycle_sweep_marks_stale_and_expired(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    stale_id = await _publish(client, db_session, headers, category)
    expired_id = await _publish(client, db_session, headers, category)

    stale = await _incident(db_session, stale_id)
    stale.published_at = datetime.now(UTC) - timedelta(minutes=category.stale_after_minutes + 5)
    expired = await _incident(db_session, expired_id)
    expired.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    result = await IncidentService(db_session).run_lifecycle_sweep()
    assert result.expired >= 1
    assert result.stale >= 1

    assert (await _incident(db_session, stale_id)).lifecycle_status == "stale"
    assert (await _incident(db_session, expired_id)).lifecycle_status == "expired"
    assert (await client.get(f"/api/v1/incidents/{expired_id}")).status_code == 410


async def test_failed_review_hands_the_report_to_a_moderator(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    submission = await _submit(client, headers, category)
    assert (await _confirm_photo(client, headers, submission)).status_code == 200

    await handle_review_dead_letter(
        {"incident_id": submission["incident_id"]}, db_session, "provider down"
    )
    await db_session.commit()

    incident = await _incident(db_session, submission["incident_id"])
    assert incident.review_status == "needs_review"


async def test_rejected_report_can_change_category_on_resubmit(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    submission = await _submit(client, headers, category)
    assert (await _confirm_photo(client, headers, submission)).status_code == 200
    await handle_review_incident(
        {"incident_id": submission["incident_id"]},
        db_session,
        review_provider=FakeReviewProvider("rejected", ai_reviewed=True),
    )
    await db_session.commit()

    other = await CategoryRepository(db_session).create_category(
        slug=f"flood-{uuid.uuid4().hex[:8]}",
        name="Flooding",
        icon_key="water",
        color_hex="#42A5F5",
        sort_order=2,
        urgency="high",
        default_ttl_minutes=720,
        stale_after_minutes=120,
        resolve_flag_threshold=2,
        notify_throttle_minutes=30,
        notify_by_default=True,
        require_manual_review=False,
    )
    await db_session.commit()

    res = await client.post(
        f"/api/v1/incidents/{submission['incident_id']}/resubmit",
        headers=headers,
        json={"category_id": str(other.id)},
    )
    assert res.status_code == 200, res.text
    assert res.json()["review_status"] == "awaiting_media"
    assert (await _incident(db_session, submission["incident_id"])).category_id == other.id


async def test_my_reports_include_slug_and_age(
    client: AsyncClient, db_session: AsyncSession, category: Category
) -> None:
    _, headers = await _user(db_session, "reporter")
    await _submit(client, headers, category)

    res = await client.get("/api/v1/me/incidents", headers=headers)
    report = res.json()[0]
    assert report["category_slug"] == category.slug
    assert report["age_minutes"] == 0

    me = await client.get("/api/v1/me", headers=headers)
    assert me.json()["report_count"] == 1


async def test_photo_from_a_dynamic_folder_account_is_accepted(
    client: AsyncClient,
    db_session: AsyncSession,
    category: Category,
    fake_cloudinary: FakeCloudinaryService,
) -> None:
    """Dynamic-folder Cloudinary accounts return the bare public id and report
    the folder separately."""
    _, headers = await _user(db_session, "reporter")
    submission = await _submit(client, headers, category)
    params = submission["upload_params"]
    fake_cloudinary.verified_assets[params["public_id"]] = {
        "public_id": params["public_id"],
        "asset_folder": params["folder"],
        "secure_url": "https://res.cloudinary.com/fake/image/upload/photo.jpg",
    }

    res = await client.post(
        f"/api/v1/incidents/{submission['incident_id']}/media/confirm",
        headers=headers,
        json={
            "cloudinary_public_id": params["public_id"],
            "secure_url": "https://res.cloudinary.com/fake/image/upload/photo.jpg",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["review_status"] == "checking"


async def test_reporter_can_discard_a_report_that_never_went_live(
    client: AsyncClient,
    db_session: AsyncSession,
    category: Category,
    fake_cloudinary: FakeCloudinaryService,
) -> None:
    _, headers = await _user(db_session, "reporter")
    _, stranger = await _user(db_session, "stranger")
    stuck = await _submit(client, headers, category)
    live_id = await _publish(client, db_session, headers, category)

    forbidden = await client.delete(f"/api/v1/incidents/{stuck['incident_id']}", headers=stranger)
    assert forbidden.status_code == 403

    gone = await client.delete(f"/api/v1/incidents/{stuck['incident_id']}", headers=headers)
    assert gone.status_code == 204
    after = await client.get(f"/api/v1/incidents/{stuck['incident_id']}", headers=headers)
    assert after.status_code == 404

    live = await client.delete(f"/api/v1/incidents/{live_id}", headers=headers)
    assert live.status_code == 409
    assert live.json()["error"]["code"] == "incident_not_deletable"
