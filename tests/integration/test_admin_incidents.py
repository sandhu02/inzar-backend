import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.modules.categories.repository import CategoryRepository
from app.modules.incidents.repository import IncidentRepository
from app.modules.users.service import UserService


@pytest.mark.asyncio
async def test_admin_incidents_authorization(
    client: AsyncClient,
    db_session: AsyncSession,
):
    # 1. Setup users
    user_service = UserService(db_session)
    reg_user = await user_service.create_user(email="regular_inc@example.com", role="user")
    mod_user = await user_service.create_user(email="moderator_inc@example.com", role="moderator")
    admin_user = await user_service.create_user(email="admin_inc@example.com", role="admin")

    token_reg = create_access_token(str(reg_user.id), "user")
    token_mod = create_access_token(str(mod_user.id), "moderator")
    token_admin = create_access_token(str(admin_user.id), "admin")

    # 2. Anonymous request -> 401
    res_anon = await client.get("/api/v1/admin/incidents")
    assert res_anon.status_code == 401

    # 3. Regular user request -> 403
    res_user = await client.get(
        "/api/v1/admin/incidents",
        headers={"Authorization": f"Bearer {token_reg}"},
    )
    assert res_user.status_code == 403

    # 4. Moderator request -> 200
    res_mod = await client.get(
        "/api/v1/admin/incidents",
        headers={"Authorization": f"Bearer {token_mod}"},
    )
    assert res_mod.status_code == 200

    # 5. Admin request -> 200
    res_admin = await client.get(
        "/api/v1/admin/incidents",
        headers={"Authorization": f"Bearer {token_admin}"},
    )
    assert res_admin.status_code == 200


@pytest.mark.asyncio
async def test_admin_incidents_filtering_and_search(
    client: AsyncClient,
    db_session: AsyncSession,
):
    user_service = UserService(db_session)
    mod_user = await user_service.create_user(email="mod_filter@example.com", role="moderator")
    reporter = await user_service.create_user(email="reporter_filter@example.com", role="user")
    token_mod = create_access_token(str(mod_user.id), "moderator")
    headers = {"Authorization": f"Bearer {token_mod}"}

    # Setup categories
    cat_repo = CategoryRepository(db_session)
    cat1 = await cat_repo.create_category(
        slug=f"cat-fire-{uuid.uuid4().hex[:6]}",
        name="Fire Emergency",
        icon_key="flame",
        color_hex="#FF0000",
        sort_order=1,
        urgency="high",
        default_ttl_minutes=120,
        stale_after_minutes=30,
        resolve_flag_threshold=3,
        notify_throttle_minutes=15,
        notify_by_default=True,
        require_manual_review=False,
    )
    cat2 = await cat_repo.create_category(
        slug=f"cat-road-{uuid.uuid4().hex[:6]}",
        name="Road Hazard",
        icon_key="cone",
        color_hex="#FFAA00",
        sort_order=2,
        urgency="routine",
        default_ttl_minutes=240,
        stale_after_minutes=60,
        resolve_flag_threshold=3,
        notify_throttle_minutes=30,
        notify_by_default=False,
        require_manual_review=False,
    )

    # Setup incidents
    inc_repo = IncidentRepository(db_session)
    inc1 = await inc_repo.create_incident(
        reporter_id=reporter.id,
        category_id=cat1.id,
        title="Warehouse blaze downtown",
        description="Heavy smoke billowing from rooftop",
        exact_lat=34.05,
        exact_lon=-118.25,
        fuzzed_lat=34.051,
        fuzzed_lon=-118.251,
        place_label="Downtown Industrial District",
    )
    await inc_repo.update(inc1, {"review_status": "published", "lifecycle_status": "active"})

    inc2 = await inc_repo.create_incident(
        reporter_id=reporter.id,
        category_id=cat2.id,
        title="Spilled cargo on interstate",
        description="Boxes scattered across two lanes",
        exact_lat=34.06,
        exact_lon=-118.26,
        fuzzed_lat=34.061,
        fuzzed_lon=-118.261,
        place_label="Interstate 5 North",
    )
    await inc_repo.update(inc2, {"review_status": "needs_review", "lifecycle_status": "active"})

    inc3 = await inc_repo.create_incident(
        reporter_id=reporter.id,
        category_id=cat1.id,
        title="False alarm campfire",
        description="Just someone barbecuing safely",
        exact_lat=34.07,
        exact_lon=-118.27,
        fuzzed_lat=34.071,
        fuzzed_lon=-118.271,
        place_label="Park Pavilion",
    )
    await inc_repo.update(inc3, {"review_status": "rejected", "lifecycle_status": "resolved"})

    # 1. Query all
    res_all = await client.get("/api/v1/admin/incidents", headers=headers)
    assert res_all.status_code == 200
    data_all = res_all.json()["data"]
    returned_ids = [item["id"] for item in data_all]
    assert str(inc1.id) in returned_ids
    assert str(inc2.id) in returned_ids
    assert str(inc3.id) in returned_ids

    # 2. Filter by review_status
    res_pub = await client.get("/api/v1/admin/incidents?review_status=published", headers=headers)
    assert res_pub.status_code == 200
    data_pub = res_pub.json()["data"]
    assert len(data_pub) == 1
    assert data_pub[0]["id"] == str(inc1.id)
    assert data_pub[0]["category_slug"] == cat1.slug
    assert data_pub[0]["urgency"] == "high"

    res_nr = await client.get("/api/v1/admin/incidents?review_status=needs_review", headers=headers)
    assert res_nr.status_code == 200
    data_nr = res_nr.json()["data"]
    assert len(data_nr) == 1
    assert data_nr[0]["id"] == str(inc2.id)

    # 3. Filter by lifecycle_status
    res_res = await client.get("/api/v1/admin/incidents?lifecycle_status=resolved", headers=headers)
    assert res_res.status_code == 200
    data_res = res_res.json()["data"]
    assert len(data_res) == 1
    assert data_res[0]["id"] == str(inc3.id)

    # 4. Filter by category_id
    res_cat = await client.get(f"/api/v1/admin/incidents?category_id={cat2.id}", headers=headers)
    assert res_cat.status_code == 200
    data_cat = res_cat.json()["data"]
    assert len(data_cat) == 1
    assert data_cat[0]["id"] == str(inc2.id)

    # 5. Search query (matches title or description or place_label)
    res_search = await client.get("/api/v1/admin/incidents?query=cargo", headers=headers)
    assert res_search.status_code == 200
    data_search = res_search.json()["data"]
    assert len(data_search) == 1
    assert data_search[0]["id"] == str(inc2.id)

    res_search2 = await client.get("/api/v1/admin/incidents?query=Pavilion", headers=headers)
    assert res_search2.status_code == 200
    data_search2 = res_search2.json()["data"]
    assert len(data_search2) == 1
    assert data_search2[0]["id"] == str(inc3.id)

    # 6. Pagination (limit and offset)
    res_page = await client.get("/api/v1/admin/incidents?limit=1&offset=0", headers=headers)
    assert res_page.status_code == 200
    data_page = res_page.json()["data"]
    assert len(data_page) == 1
