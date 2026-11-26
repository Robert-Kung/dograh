"""Per-tenant settings endpoint is scoped to the path organization
(mt-s1-tenant-settings 3.4).

tenant-settings〈設定寫入路徑限實施方〉＋ tenant-isolation〈服務間請求攜帶組織編號〉:
with A's organization in the path, nothing of B's settings is readable or
writable. Real test DB, real route.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from api.db.models import OrganizationConfigurationModel, OrganizationModel
from api.services.ccp import tenant_settings as ts

SECRET = "test-tenant-settings-secret"
BASE = "/api/v1/internal/ccp/tenants"
H = {"X-Dograh-Tenant-Settings-Secret": SECRET}
B_QUEUE = {"destination": "tel:+886255550002"}


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr("api.constants.DOGRAH_TENANT_SETTINGS_SECRET", SECRET)


@pytest.fixture
async def client(two_tenants, monkeypatch):
    from api.app import app

    # neither is the first tenant: nothing comes from env
    monkeypatch.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID", raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def _row(async_session, org, key):
    result = await async_session.execute(
        select(OrganizationConfigurationModel.value).where(
            OrganizationConfigurationModel.organization_id == org,
            OrganizationConfigurationModel.key == key,
        )
    )
    return result.scalar_one_or_none()


async def test_tenant_a_cannot_read_b_settings(client, two_tenants, async_session):
    a, b = two_tenants.a.organization_id, two_tenants.b.organization_id
    async_session.add(
        OrganizationConfigurationModel(
            organization_id=b, key=ts.FALLBACK, value=B_QUEUE
        )
    )
    await async_session.flush()
    view = (await client.get(f"{BASE}/{a}/settings", headers=H)).json()
    assert view["organizationId"] == a
    assert view["settings"][ts.FALLBACK] == {"source": "absent", "value": None}
    assert B_QUEUE["destination"] not in str(view)


async def test_tenant_a_cannot_write_or_delete_b_settings(
    client, two_tenants, async_session
):
    a, b = two_tenants.a.organization_id, two_tenants.b.organization_id
    async_session.add(
        OrganizationConfigurationModel(
            organization_id=b, key=ts.FALLBACK, value=B_QUEUE
        )
    )
    await async_session.flush()
    resp = await client.put(
        f"{BASE}/{a}/settings/{ts.FALLBACK}",
        headers=H,
        json={"destination": "tel:+886255550001"},
    )
    assert resp.status_code == 200
    assert await _row(async_session, b, ts.FALLBACK) == B_QUEUE
    resp = await client.delete(f"{BASE}/{a}/settings/{ts.FALLBACK}", headers=H)
    assert resp.status_code == 200
    assert await _row(async_session, b, ts.FALLBACK) == B_QUEUE


@pytest.mark.scenario("tenant-isolation:路徑參數指向非租戶")
async def test_path_organization_not_a_tenant(client, async_session):
    org = OrganizationModel(provider_id="ts_iso_plain")
    async_session.add(org)
    await async_session.flush()
    resp = await client.get(f"{BASE}/{org.id}/settings", headers=H)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "tenant_unknown"
