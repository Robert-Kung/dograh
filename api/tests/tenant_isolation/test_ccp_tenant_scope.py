"""CCP call records and usage report are scoped to one organization
(mt-s1-foundation 5.1 / 5.5).

tenant-isolation〈服務間請求攜帶組織編號〉, call-records〈通話紀錄以組織為範圍〉,
usage-report〈用量報表以組織為範圍〉. Real test DB, real routes; rows in 2021 so
nothing else falls into the queried range.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from api.db.models import CcpTenantModel

CR = "/api/v1/internal/call-records"
UR = "/api/v1/internal/usage-report"
CR_SECRET = "test-call-records-secret"
DEVOPS = "test-devops-secret"
ORG_HEADER = "X-CCP-Organization-Id"
BODY = {"from": "2021-03-01", "to": "2021-03-31", "timezone": "Asia/Taipei"}
USAGE = {"from": "2021-03-01", "to": "2021-03-31", "timezone": "Asia/Taipei"}


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    monkeypatch.setattr("api.constants.DOGRAH_CALL_RECORDS_SECRET", CR_SECRET)
    monkeypatch.setattr("api.constants.DOGRAH_DEVOPS_SECRET", DEVOPS)


@pytest.fixture
def scope_pair(two_tenants):
    """The shared two-tenant fixture (conftest) as (user A, org A, run A, org B, run B)."""
    a, b = two_tenants.a, two_tenants.b
    return a.user, a.org, a.run, b.org, b.run


def _cr(org_id):
    return {"X-Dograh-Call-Records-Secret": CR_SECRET, ORG_HEADER: str(org_id)}


def _ur(org_id):
    return {"X-Dograh-Devops-Secret": DEVOPS, ORG_HEADER: str(org_id)}


@pytest.mark.scenario("call-records:他組織的通話不入清單")
async def test_list_only_shows_own_organization(test_client_factory, scope_pair):
    ua, a, run_a, b, run_b = scope_pair
    async with test_client_factory(ua) as client:
        r = await client.post(f"{CR}/query", json=BODY, headers=_cr(a.id))
    assert r.status_code == 200
    assert [row["run_id"] for row in r.json()["rows"]] == [run_a.id]


@pytest.mark.scenario("call-records:他組織的 run id 回 404")
async def test_other_org_detail_is_not_found(test_client_factory, scope_pair):
    ua, a, run_a, b, run_b = scope_pair
    async with test_client_factory(ua) as client:
        other = await client.get(f"{CR}/{run_b.id}", headers=_cr(a.id))
        missing = await client.get(f"{CR}/2147483000", headers=_cr(a.id))
        own = await client.get(f"{CR}/{run_a.id}", headers=_cr(a.id))
    assert own.status_code == 200
    assert (other.status_code, other.json()) == (missing.status_code, missing.json())
    assert other.status_code == 404


@pytest.mark.scenario("call-records:他組織的 run id 回 404")
async def test_other_org_audio_is_not_found(test_client_factory, scope_pair):
    ua, a, run_a, b, run_b = scope_pair
    async with test_client_factory(ua) as client:
        other = await client.get(f"{CR}/{run_b.id}/audio", headers=_cr(a.id))
        missing = await client.get(f"{CR}/2147483000/audio", headers=_cr(a.id))
    assert (other.status_code, other.json()) == (missing.status_code, missing.json())
    assert other.status_code == 404


@pytest.mark.scenario("usage-report:他組織的通話不計入")
async def test_usage_report_counts_own_organization(test_client_factory, scope_pair):
    ua, a, run_a, b, run_b = scope_pair
    async with test_client_factory(ua) as client:
        r = await client.get(UR, params=USAGE, headers=_ur(a.id))
    assert r.status_code == 200
    assert r.json()["calls"] == 1


# --- 5.5 header contract: secret first, then organization ------------------


@pytest.mark.scenario("tenant-isolation:缺組織編號被拒")
@pytest.mark.scenario("call-records:缺組織編號")
@pytest.mark.parametrize(
    "raw", [None, "", "0", "-1", "01", "abc", "1 ", "2147483648", "1;2"]
)
async def test_malformed_or_missing_organization_is_400(
    test_client_factory, scope_pair, raw
):
    ua = scope_pair[0]
    cr_h = {"X-Dograh-Call-Records-Secret": CR_SECRET}
    ur_h = {"X-Dograh-Devops-Secret": DEVOPS}
    if raw is not None:
        cr_h[ORG_HEADER] = raw
        ur_h[ORG_HEADER] = raw
    async with test_client_factory(ua) as client:
        rs = [
            await client.post(f"{CR}/query", json=BODY, headers=cr_h),
            await client.get(f"{CR}/1", headers=cr_h),
            await client.get(f"{CR}/1/audio", headers=cr_h),
            await client.get(UR, params=USAGE, headers=ur_h),
        ]
    assert [(r.status_code, r.json()) for r in rs] == [
        (400, {"detail": "organization_required"})
    ] * 4


@pytest.mark.scenario("tenant-isolation:非租戶組織被拒")
@pytest.mark.scenario("usage-report:非租戶組織")
@pytest.mark.scenario("tenant-isolation:非租戶組織")
async def test_non_tenant_organization_is_403(
    test_client_factory, db_session, scope_pair
):
    ua = scope_pair[0]
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        "scope_org_not_tenant", ua.id
    )
    async with test_client_factory(ua) as client:
        rs = [
            await client.post(f"{CR}/query", json=BODY, headers=_cr(org.id)),
            await client.get(f"{CR}/1", headers=_cr(org.id)),
            await client.get(f"{CR}/1/audio", headers=_cr(org.id)),
            await client.get(UR, params=USAGE, headers=_ur(org.id)),
        ]
    assert [(r.status_code, r.json()) for r in rs] == [
        (403, {"detail": "tenant_unknown"})
    ] * 4


async def test_secret_is_checked_before_organization(
    test_client_factory, scope_pair, monkeypatch
):
    ua = scope_pair[0]
    called = []

    async def spy(organization_id):
        called.append(organization_id)
        return True

    monkeypatch.setattr("api.services.ccp.tenants.is_tenant", spy)
    bad = {"X-Dograh-Call-Records-Secret": "wrong", ORG_HEADER: "nope"}
    bad_ur = {"X-Dograh-Devops-Secret": "wrong", ORG_HEADER: "nope"}
    async with test_client_factory(ua) as client:
        rs = [
            await client.post(f"{CR}/query", json=BODY, headers=bad),
            await client.get(f"{CR}/1", headers=bad),
            await client.get(UR, params=USAGE, headers=bad_ur),
        ]
    assert [r.status_code for r in rs] == [403, 403, 403]
    assert all(
        r.json()["detail"] not in {"organization_required", "tenant_unknown"}
        for r in rs
    )
    assert called == []


async def test_suspended_tenant_is_still_scoped_to_itself(
    test_client_factory, async_session, scope_pair
):
    """Suspension has no call-records effect in this change (tenant-isolation
    〈租戶狀態〉): the header still resolves and scopes to that tenant."""
    from sqlalchemy import update

    ua, a, run_a, b, run_b = scope_pair
    await async_session.execute(
        update(CcpTenantModel)
        .where(CcpTenantModel.organization_id == b.id)
        .values(status="suspended")
    )
    async with test_client_factory(ua) as client:
        r = await client.post(f"{CR}/query", json=BODY, headers=_cr(b.id))
    assert [row["run_id"] for row in r.json()["rows"]] == [run_b.id]


async def test_caller_coverage_counts_own_organization_only(
    test_client_factory, scope_pair, async_session
):
    """caller_coverage_from is the own org's earliest searchable call (review gate R7)."""
    ua, a, run_a, b, run_b = scope_pair
    for run_id, at in (
        (run_a.id, datetime(2021, 3, 10, 2, tzinfo=UTC)),
        (run_b.id, datetime(2019, 6, 1, 2, tzinfo=UTC)),
    ):
        await async_session.execute(
            text(
                "UPDATE ccp_call_meta SET created_at = :at WHERE workflow_run_id = :r"
            ),
            {"at": at, "r": run_id},
        )
    await async_session.flush()
    async with test_client_factory(ua) as client:
        r = await client.post(f"{CR}/query", json=BODY, headers=_cr(a.id))
    assert r.status_code == 200
    assert r.json()["caller_coverage_from"] == "2021-03-10"


# --- line-missed-call-push 2.9: the missed-calls endpoint ------------------

MC = "/api/v1/internal/missed-calls"
MC_BODY = {
    "since": "2021-03-01T00:00:00Z",
    "until": "2021-03-08T00:00:00Z",
    "codes": [],
    "carry_run_ids": [],
    "limit": 20,
}
MC_AT = datetime(2021, 3, 3, 2, tzinfo=UTC)


async def _missed_run(async_session, tenant, *, created_at=MC_AT, outcome, done=True):
    from api.db.models import WorkflowRunModel

    run = WorkflowRunModel(
        name=f"missed {tenant.tag}",
        workflow_id=tenant.workflow.id,
        organization_id=tenant.org.id,
        mode="livekit",
        call_type="inbound",
        is_completed=done,
        created_at=created_at,
        annotations={"call_outcome": outcome} if outcome else {},
        initial_context={},
    )
    async_session.add(run)
    await async_session.flush()
    return run.id


@pytest.mark.scenario("missed-call-digest:他組織的通話不入彙總")
async def test_missed_calls_only_count_own_organization(
    test_client_factory, two_tenants, async_session
):
    a, b = two_tenants.a, two_tenants.b
    own = await _missed_run(async_session, a, outcome="transfer_failed:no_agent")
    for _ in range(2):
        await _missed_run(async_session, b, outcome="transfer_failed:no_agent")
    async with test_client_factory(a.user) as client:
        r = await client.post(MC, json=MC_BODY, headers=_cr(a.org.id))
    assert r.status_code == 200
    assert r.json()["counts"]["transfer_failed"] == 1
    assert [i["run_id"] for i in r.json()["items"]] == [own]


@pytest.mark.scenario("missed-call-digest:他組織的未結算 run id")
async def test_missed_calls_ignore_other_organizations_carry_ids(
    test_client_factory, two_tenants, async_session
):
    a, b = two_tenants.a, two_tenants.b
    now = datetime.now(UTC)
    b_unsettled = await _missed_run(
        async_session, b, created_at=now, outcome=None, done=False
    )
    b_settled = await _missed_run(async_session, b, outcome="transfer_failed:no_agent")
    body = {**MC_BODY, "carry_run_ids": [b_unsettled, b_settled]}
    async with test_client_factory(a.user) as client:
        r = await client.post(MC, json=body, headers=_cr(a.org.id))
    assert r.status_code == 200
    assert r.json() == {
        "counts": {
            "transfer_failed": 0,
            "system_error": 0,
            "after_hours": 0,
            "ai_unresolved": 0,
        },
        "items": [],
        "unsettled_run_ids": [],
    }


@pytest.mark.scenario("missed-call-digest:漏接端點缺組織編號")
@pytest.mark.parametrize("raw", [None, "", "0", "abc", "2147483648"])
async def test_missed_calls_without_organization_is_400(
    test_client_factory, two_tenants, monkeypatch, raw
):
    from api.services.ccp import missed_calls as mc

    queried = []

    async def spy(*args, **kwargs):
        queried.append(True)

    monkeypatch.setattr(mc, "query_missed_calls", spy)
    headers = {"X-Dograh-Call-Records-Secret": CR_SECRET}
    if raw is not None:
        headers[ORG_HEADER] = raw
    async with test_client_factory(two_tenants.a.user) as client:
        r = await client.post(MC, json=MC_BODY, headers=headers)
    assert (r.status_code, r.json()) == (400, {"detail": "organization_required"})
    assert queried == []


@pytest.mark.scenario("missed-call-digest:漏接端點非租戶組織")
async def test_missed_calls_non_tenant_organization_is_403(
    test_client_factory, db_session, two_tenants, monkeypatch
):
    from api.services.ccp import missed_calls as mc

    queried = []

    async def spy(*args, **kwargs):
        queried.append(True)

    monkeypatch.setattr(mc, "query_missed_calls", spy)
    ua = two_tenants.a.user
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        "missed_org_not_tenant", ua.id
    )
    async with test_client_factory(ua) as client:
        r = await client.post(MC, json=MC_BODY, headers=_cr(org.id))
    assert (r.status_code, r.json()) == (403, {"detail": "tenant_unknown"})
    assert queried == []
