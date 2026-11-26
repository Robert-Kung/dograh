"""Per-tenant settings resolution (mt-s1-tenant-settings 2.1–2.2, 2.6 boot scan).

tenant-settings〈設定值的解析優先序〉〈設定變更於下一通生效〉: tenant row → first
tenant's env → absent, whole groups only; other tenants never inherit env; a
DB failure gives the first tenant (and unattributed calls) the env snapshot
and everyone else an empty one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from api.db.models import (
    CcpTenantModel,
    OrganizationConfigurationModel,
    OrganizationModel,
)
from api.services.ccp import tenant_settings as ts
from api.tests.support.platform_artifacts import SUPPORT_DIR

BASELINE = json.loads(
    (Path(__file__).parent / "fixtures" / "tenant_settings_baseline.json").read_text(
        encoding="utf-8"
    )
)

# The baseline's env, as the first tenant's deployment supplies it today.
ENV = {
    "DOGRAH_TRANSFER_DESTINATION": "tel:+886287654321",
    "QUEUE_HEALTH_URL": "http://queue:8080/internal/health",
    "QUEUE_HEALTH_TOKEN": "env-health-token",
    "QUEUE_HEALTH_TIMEOUT_SECONDS": "2",
    "QUEUE_HEALTH_CACHE_TTL_SECONDS": "5",
    "SAFETYNET_FALLBACK_QUEUE": "tel:+886287654321",
    "CAPACITY_OVERFLOW_TRANSFER_TO": "tel:+886287654321",
    "RECORD_CONSENT_NOTICE_TEXT": "",
    "RECORD_CONSENT_SCRIPT_VERSION": "",
    "RECORD_AUDIO_RETENTION_DAYS": "180",
    "RECORD_TRANSCRIPT_RETENTION_DAYS": "30",
}
UNSET = ("DOGRAH_TRANSFER_ALTERNATE_DESTINATION",)

GOOD_TRANSFER = {
    "destination": "tel:+886212340000",
    "queueHealthUrl": "http://queue:8080/internal/health",
    "queueHealthToken": "tenant-token",
}


@pytest.fixture(autouse=True)
def _health_url_canon(monkeypatch):
    from api.services import platform_scope

    platform_scope.reset_cache()
    monkeypatch.setenv(
        "PLATFORM_FEATURE_SCOPE", str(SUPPORT_DIR / "feature_scope_health_url.json")
    )
    yield
    platform_scope.reset_cache()


@pytest.fixture
def env(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    for name in UNSET:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


async def _org(async_session, tag: str, *, tenant: bool = True, status="active") -> int:
    org = OrganizationModel(provider_id=f"ts_org_{tag}")
    async_session.add(org)
    await async_session.flush()
    if tenant:
        async_session.add(
            CcpTenantModel(
                organization_id=org.id, display_name=f"ts {tag}", status=status
            )
        )
        await async_session.flush()
    return org.id


async def _row(async_session, org: int, key: str, value) -> None:
    async_session.add(
        OrganizationConfigurationModel(organization_id=org, key=key, value=value)
    )
    await async_session.flush()


@pytest.fixture
async def orgs(db_session, async_session, env):
    first = await _org(async_session, "first")
    second = await _org(async_session, "second")
    env.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(first))
    return {"first": first, "second": second}


def _effective(snapshot: ts.TenantSettings) -> dict:
    """The snapshot in the baseline fixture's shape (token never in clear)."""
    transfer = snapshot.transfer_platform_layer()
    transfer["queueHealthTokenConfigured"] = bool(
        transfer.pop("queueHealthToken", None)
    )
    consent = snapshot.get(ts.CONSENT).value
    retention = snapshot.get(ts.RETENTION).value
    return {
        ts.TRANSFER: transfer,
        ts.FALLBACK: snapshot.fallback_queue(),
        ts.OVERFLOW: snapshot.overflow_transfer_to(),
        ts.CONSENT: {
            "notice_text": consent["text"] if consent else None,
            "script_version": consent["script_version"] if consent else "",
        },
        ts.RETENTION: {
            "audio_days": retention["audio_days"],
            "transcript": retention["transcript_days"],
        },
    }


async def test_first_tenant_without_rows_equals_baseline(orgs):
    snapshot = await ts.load_tenant_settings(orgs["first"])
    expected = {k: v for k, v in BASELINE["settings"].items() if k != ts.SYSTEM_NAME}
    assert _effective(snapshot) == expected
    assert snapshot.get(ts.TRANSFER).source == ts.SOURCE_ENV
    # dograh never infers the system name's env layer (queue applies it).
    assert snapshot.get(ts.SYSTEM_NAME).source == ts.SOURCE_ABSENT


async def test_first_tenant_row_replaces_whole_group(orgs, async_session, env):
    env.setenv("DOGRAH_TRANSFER_ALTERNATE_DESTINATION", "tel:+886287650000")
    await _row(async_session, orgs["first"], ts.TRANSFER, GOOD_TRANSFER)
    snapshot = await ts.load_tenant_settings(orgs["first"])
    assert snapshot.get(ts.TRANSFER).source == ts.SOURCE_TENANT
    assert snapshot.transfer_platform_layer() == GOOD_TRANSFER
    # no per-field env merge: env's alternate and timeouts do not leak in
    assert "alternateDestination" not in snapshot.transfer_platform_layer()
    # other groups still come from env
    assert snapshot.get(ts.FALLBACK).source == ts.SOURCE_ENV


async def test_second_tenant_does_not_inherit_env(orgs):
    snapshot = await ts.load_tenant_settings(orgs["second"])
    assert snapshot.transfer_platform_layer() == {}
    assert snapshot.fallback_queue() is None
    assert snapshot.overflow_transfer_to() is None
    assert snapshot.get(ts.CONSENT).value is None
    assert all(snapshot.get(k).source == ts.SOURCE_ABSENT for k in ts.KEYS)


async def test_second_tenant_uses_its_own_rows(orgs, async_session):
    await _row(
        async_session, orgs["second"], ts.FALLBACK, {"destination": "tel:+886255550000"}
    )
    snapshot = await ts.load_tenant_settings(orgs["second"])
    assert snapshot.fallback_queue() == "tel:+886255550000"
    # overflow unset → same tenant's fallback, never env
    assert snapshot.overflow_transfer_to() == "tel:+886255550000"


@pytest.fixture
def alerts(monkeypatch):
    seen: list[tuple[str, dict]] = []
    from api.services.observability import alerts as al

    monkeypatch.setattr(
        al, "notify", lambda event, fields: seen.append((event, fields))
    )
    return seen


async def test_first_tenant_id_unset_nobody_inherits(orgs, env, alerts):
    env.delenv("CCP_FIRST_TENANT_ORGANIZATION_ID")
    snapshot = await ts.load_tenant_settings(orgs["first"])
    assert snapshot.transfer_platform_layer() == {}
    assert snapshot.fallback_queue() is None
    assert any(e == "tenant_settings.first_tenant_unset" for e, _ in alerts)


async def test_first_tenant_id_names_non_tenant(db_session, async_session, env, alerts):
    plain = await _org(async_session, "plain", tenant=False)
    env.setenv("CCP_FIRST_TENANT_ORGANIZATION_ID", str(plain))
    snapshot = await ts.load_tenant_settings(plain)
    assert snapshot.fallback_queue() is None
    assert any(e == "tenant_settings.first_tenant_unset" for e, _ in alerts)


@pytest.fixture
def db_down(monkeypatch):
    async def boom(*_a, **_k):
        raise ConnectionRefusedError("db down")

    monkeypatch.setattr(ts, "_tenant_rows", boom)
    from api.services.ccp import tenants

    monkeypatch.setattr(tenants, "is_tenant", boom)
    monkeypatch.setattr(tenants, "count_tenants", boom)


async def test_db_down_first_tenant_gets_env_snapshot(orgs, db_down, alerts):
    """2.2: a DB outage must not turn the single-tenant dispatch_error safetynet
    from "REFER to a human" into "closing prompt". Red on the
    "failure → empty snapshot" variant (recorded in tasks.md 2.2)."""
    snapshot = await ts.load_tenant_settings(orgs["first"])
    assert snapshot.fallback_queue() == ENV["SAFETYNET_FALLBACK_QUEUE"]
    assert (
        snapshot.transfer_platform_layer()["destination"]
        == ENV["DOGRAH_TRANSFER_DESTINATION"]
    )
    assert any(e == "tenant_settings.load_failed" for e, _ in alerts)


async def test_db_down_unattributed_call_gets_env_snapshot(orgs, db_down, alerts):
    snapshot = await ts.load_unattributed_settings()
    assert snapshot.fallback_queue() == ENV["SAFETYNET_FALLBACK_QUEUE"]


async def test_db_down_second_tenant_gets_empty_snapshot(orgs, db_down, alerts):
    snapshot = await ts.load_tenant_settings(orgs["second"])
    assert snapshot.fallback_queue() is None
    assert snapshot.transfer_platform_layer() == {}
    assert any(e == "tenant_settings.load_failed" for e, _ in alerts)


@pytest.fixture
def tenant_count(monkeypatch):
    def set_count(value):
        monkeypatch.setattr(ts, "_tenant_count", value)

    return set_count


async def test_unresolved_known_org_first(orgs, db_down, tenant_count, alerts):
    """Known organization beats the tenant count (memory still says 1)."""
    tenant_count(1)
    snapshot = await ts.snapshot_for_unresolved(orgs["second"])
    assert snapshot is not None and snapshot.fallback_queue() is None


async def test_unresolved_single_tenant_count_uses_env(orgs, db_down, tenant_count):
    tenant_count(1)
    snapshot = await ts.snapshot_for_unresolved(None)
    assert snapshot.fallback_queue() == ENV["SAFETYNET_FALLBACK_QUEUE"]


@pytest.mark.parametrize("count", [2, None])
async def test_unresolved_multi_or_unknown_count_gives_nothing(
    orgs, db_down, tenant_count, alerts, count
):
    tenant_count(count)
    assert await ts.snapshot_for_unresolved(None) is None
    assert any(e == "tenant_settings.unresolved" for e, _ in alerts)


async def test_tenant_count_includes_suspended(db_session, async_session, monkeypatch):
    await async_session.execute(text("DELETE FROM ccp_tenants"))
    await _org(async_session, "c_active")
    await _org(async_session, "c_suspended", status="suspended")
    monkeypatch.setattr(ts, "_tenant_count", None)
    await ts.refresh_tenant_count()
    assert ts.known_tenant_count() == 2


async def test_tenant_count_keeps_last_good_value(db_down, monkeypatch):
    monkeypatch.setattr(ts, "_tenant_count", 3)
    await ts.refresh_tenant_count()
    assert ts.known_tenant_count() == 3


async def test_stored_invalid_transfer_strips_destination(orgs, async_session, alerts):
    """Read-time revalidation: a row written around the API with a destination
    but no health keys must not fail the health gate open."""
    await _row(
        async_session, orgs["second"], ts.TRANSFER, {"destination": "tel:+886212340000"}
    )
    snapshot = await ts.load_tenant_settings(orgs["second"])
    assert "destination" not in snapshot.transfer_platform_layer()
    assert any(e == "tenant_settings.invalid" for e, _ in alerts)


async def test_stored_invalid_group_becomes_absent(orgs, async_session, alerts):
    await _row(async_session, orgs["first"], ts.RETENTION, {"audio_days": 0})
    snapshot = await ts.load_tenant_settings(orgs["first"])
    # the row exists, so the group is decided by it: absent, not env
    assert snapshot.get(ts.RETENTION).source == ts.SOURCE_ABSENT
    event, fields = next((e, f) for e, f in alerts if e == "tenant_settings.invalid")
    assert "audio_days" in fields["reason"]


async def test_boot_scan_alerts_without_values_and_never_raises(
    orgs, async_session, alerts
):
    await _row(
        async_session,
        orgs["second"],
        ts.TRANSFER,
        {
            "destination": "tel:+19005551212",
            "queueHealthUrl": "x",
            "queueHealthToken": "SECRET",
        },
    )
    await _row(async_session, orgs["second"], "CCP_MAX_CONCURRENT_CALLS", {"n": 1})
    invalid = await ts.scan_tenant_rows()
    assert invalid == 2
    texts = json.dumps([f for e, f in alerts if e == "tenant_settings.invalid"])
    assert f"organization={orgs['second']}" in texts
    assert "SECRET" not in texts and "19005551212" not in texts


async def test_boot_scan_db_down_does_not_raise(monkeypatch):
    from api.db import db_client

    def broken():
        raise ConnectionRefusedError("db down")

    monkeypatch.setattr(db_client, "async_session", broken)
    assert await ts.scan_tenant_rows() == 0
