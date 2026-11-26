"""Internal per-tenant settings endpoint (mt-s1-tenant-settings 3.1–3.3).

Against the real test DB: secret first (503/403), then the path organization
(400 organization_required / 403 tenant_unknown), then the key table (422).
The health token never leaves dograh — not in responses, not in logs.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from loguru import logger
from sqlalchemy import select

from api.db.models import (
    CcpTenantModel,
    OrganizationConfigurationModel,
    OrganizationModel,
)
from api.services.ccp import tenant_settings as ts
from api.tests.support.platform_artifacts import SUPPORT_DIR, requires_sip_uri

SECRET = "test-tenant-settings-secret"
BASE = "/api/v1/internal/ccp/tenants"
HEADER = "X-Dograh-Tenant-Settings-Secret"
TOKEN = "S3CR3T-HEALTH-TOKEN-xyz"
TRANSFER = {
    "destination": "tel:+886212340000",
    "queueHealthUrl": "http://queue:8080/internal/health",
    "queueHealthToken": TOKEN,
}


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    from api import constants
    from api.services import platform_scope

    monkeypatch.setattr(constants, "DOGRAH_TENANT_SETTINGS_SECRET", SECRET)
    monkeypatch.setattr(constants, "DOGRAH_DEVOPS_SECRET", "devops-secret")
    monkeypatch.setattr(constants, "DOGRAH_CALL_RECORDS_SECRET", "records-secret")
    platform_scope.reset_cache()
    monkeypatch.setenv(
        "PLATFORM_FEATURE_SCOPE", str(SUPPORT_DIR / "feature_scope_health_url.json")
    )
    yield
    platform_scope.reset_cache()


@pytest.fixture
async def client(db_session):
    from api.app import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


@pytest.fixture
async def tenant(db_session, async_session, monkeypatch) -> int:
    org = OrganizationModel(provider_id="ts_route_tenant")
    async_session.add(org)
    await async_session.flush()
    async_session.add(
        CcpTenantModel(organization_id=org.id, display_name="route", status="active")
    )
    await async_session.flush()
    # not the first tenant: nothing inherited from env
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(org.id + 100000))
    return org.id


@pytest.fixture
async def plain_org(async_session) -> int:
    org = OrganizationModel(provider_id="ts_route_plain")
    async_session.add(org)
    await async_session.flush()
    return org.id


@pytest.fixture
def logs():
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    yield lines
    logger.remove(sink)


def _h(secret=SECRET):
    return {HEADER: secret} if secret is not None else {}


async def _rows(async_session, org):
    result = await async_session.execute(
        select(
            OrganizationConfigurationModel.key, OrganizationConfigurationModel.value
        ).where(OrganizationConfigurationModel.organization_id == org)
    )
    return dict(result.all())


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_secret_unset_503(client, tenant, monkeypatch, method):
    from api import constants

    monkeypatch.setattr(constants, "DOGRAH_TENANT_SETTINGS_SECRET", None)
    path = f"{BASE}/{tenant}/settings" + ("" if method == "GET" else f"/{ts.FALLBACK}")
    resp = await client.request(
        method, path, headers=_h(), json={"destination": "tel:+886212340000"}
    )
    assert resp.status_code == 503


@pytest.mark.parametrize("secret", [None, "wrong", "devops-secret", "records-secret"])
async def test_bad_secret_403(client, tenant, async_session, secret):
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.FALLBACK}",
        headers=_h(secret),
        json={"destination": "tel:+886212340000"},
    )
    assert resp.status_code == 403
    assert await _rows(async_session, tenant) == {}


@pytest.mark.parametrize("raw", ["0", "01", "abc", "-1", "99999999999"])
async def test_malformed_organization_400(client, db_session, raw):
    resp = await client.get(f"{BASE}/{raw}/settings", headers=_h())
    assert resp.status_code == 400
    assert resp.json()["detail"] == "organization_required"


async def test_non_tenant_403_and_no_write(client, plain_org, async_session):
    resp = await client.put(
        f"{BASE}/{plain_org}/settings/{ts.FALLBACK}",
        headers=_h(),
        json={"destination": "tel:+886212340000"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "tenant_unknown"
    assert await _rows(async_session, plain_org) == {}


async def test_unknown_key_422(client, tenant, async_session):
    resp = await client.put(
        f"{BASE}/{tenant}/settings/CCP_MAX_CONCURRENT_CALLS",
        headers=_h(),
        json={"n": 99},
    )
    assert resp.status_code == 422
    assert await _rows(async_session, tenant) == {}


async def test_invalid_value_422_names_field_only(client, tenant, async_session):
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.FALLBACK}",
        headers=_h(),
        json={"destination": "tel:+19005551212"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == {"code": "invalid", "fields": ["destination"]}
    assert "19005551212" not in resp.text
    assert await _rows(async_session, tenant) == {}


async def test_put_get_delete_roundtrip(client, tenant, async_session):
    body = {"audio_days": 90, "transcript_days": "never"}
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.RETENTION}", headers=_h(), json=body
    )
    assert resp.status_code == 200
    assert (await _rows(async_session, tenant))[ts.RETENTION] == body

    view = (await client.get(f"{BASE}/{tenant}/settings", headers=_h())).json()
    assert view["status"] == "active"
    assert view["settings"][ts.RETENTION] == {"source": "tenant", "value": body}
    assert view["settings"][ts.FALLBACK] == {"source": "absent", "value": None}
    assert set(view["settings"]) == set(ts.KEYS)

    resp = await client.delete(f"{BASE}/{tenant}/settings/{ts.RETENTION}", headers=_h())
    assert resp.json() == {"ok": True, "deleted": True}
    assert ts.RETENTION not in await _rows(async_session, tenant)


@requires_sip_uri
async def test_token_write_only_and_kept_on_omission(
    client, tenant, async_session, logs
):
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.TRANSFER}", headers=_h(), json=TRANSFER
    )
    assert resp.status_code == 200, resp.text

    view = await client.get(f"{BASE}/{tenant}/settings", headers=_h())
    value = view.json()["settings"][ts.TRANSFER]["value"]
    assert value["queueHealthTokenConfigured"] is True
    assert "queueHealthToken" not in value
    assert TOKEN not in view.text

    # change only the destination, omit the token: kept, existence judged on it
    update = {k: v for k, v in TRANSFER.items() if k != "queueHealthToken"}
    update["destination"] = "tel:+886212349999"
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.TRANSFER}", headers=_h(), json=update
    )
    assert resp.status_code == 200, resp.text
    stored = (await _rows(async_session, tenant))[ts.TRANSFER]
    assert stored["queueHealthToken"] == TOKEN
    assert stored["destination"] == "tel:+886212349999"

    assert not any(TOKEN in line for line in logs)


async def test_omitted_token_without_stored_one_is_rejected(client, tenant):
    update = {k: v for k, v in TRANSFER.items() if k != "queueHealthToken"}
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.TRANSFER}", headers=_h(), json=update
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["fields"] == ["queueHealthToken"]


async def test_first_tenant_env_token_not_copied(
    client, tenant, async_session, monkeypatch
):
    """The first tenant's env token is not pinned into a row by an omission."""
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(tenant))
    monkeypatch.setenv("DOGRAH_TRANSFER_DESTINATION", "tel:+886287654321")
    monkeypatch.setenv("QUEUE_HEALTH_URL", "http://queue:8080/internal/health")
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "env-token")
    update = {k: v for k, v in TRANSFER.items() if k != "queueHealthToken"}
    resp = await client.put(
        f"{BASE}/{tenant}/settings/{ts.TRANSFER}", headers=_h(), json=update
    )
    assert resp.status_code == 422
    assert ts.TRANSFER not in await _rows(async_session, tenant)


async def test_delete_first_tenant_key_returns_to_env(client, tenant, monkeypatch):
    monkeypatch.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(tenant))
    monkeypatch.setenv("RECORD_AUDIO_RETENTION_DAYS", "180")
    monkeypatch.setenv("RECORD_TRANSCRIPT_RETENTION_DAYS", "30")
    body = {"audio_days": 7, "transcript_days": 7}
    await client.put(
        f"{BASE}/{tenant}/settings/{ts.RETENTION}", headers=_h(), json=body
    )
    await client.delete(f"{BASE}/{tenant}/settings/{ts.RETENTION}", headers=_h())
    view = (await client.get(f"{BASE}/{tenant}/settings", headers=_h())).json()
    assert view["settings"][ts.RETENTION] == {
        "source": "env_default",
        "value": {"audio_days": 180, "transcript_days": 30},
    }
