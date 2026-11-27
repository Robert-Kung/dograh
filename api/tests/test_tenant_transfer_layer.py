"""mt-s1-tenant-settings 4.1–4.2：轉接收斂點的租戶部署層改為必填參數（design D3）。

收斂點（``revalidate_transfer_config``／``_merge_deployment_layer``）不再自己讀 env，
由呼叫端以該通租戶的快照傳入。**必填、無預設**：給「未傳就讀 env」的預設，
等於讓漏改的呼叫端靜默拿到第一號租戶的目的地，而所有單租戶測試照綠。
"""

from __future__ import annotations

import pytest

from api.services.pipecat import transfer_call_config as tcc
from api.tests.support.platform_artifacts import requires_sip_uri

TENANT_DESTINATION = "tel:+886912345678"
DEFINITION_DESTINATION = "tel:+886900000001"
TENANT_HEALTH_URL = "http://queue:8080/internal/health"

SIX = (
    "destination",
    "alternateDestination",
    "queueHealthUrl",
    "queueHealthToken",
    "queueHealthTimeoutSeconds",
    "queueHealthCacheTtlSeconds",
)


def _definition(**overrides) -> dict:
    """Stored tool config still carrying every deployment field (pre-W3a shape)."""
    config = {
        "destination": DEFINITION_DESTINATION,
        "alternateDestination": "tel:+886900000002",
        "queueHealthUrl": "http://queue:8080/definition-residue",
        "queueHealthToken": "definition-residue-token",
        "queueHealthTimeoutSeconds": 2.0,
        "queueHealthCacheTtlSeconds": 5.0,
        "transferFailedMessage": "轉接失敗",
    }
    config.update(overrides)
    return config


@pytest.fixture(autouse=True)
def _env_must_not_matter(monkeypatch):
    """Env carries a *different* destination: if the merge point still read
    env, the assertions below would see it."""
    monkeypatch.setenv("DOGRAH_TRANSFER_DESTINATION", "tel:+886933333333")
    monkeypatch.setenv("QUEUE_HEALTH_TOKEN", "env-token")


def test_revalidate_without_platform_layer_is_a_type_error():
    with pytest.raises(TypeError):
        tcc.revalidate_transfer_config(_definition())


def test_merge_without_platform_layer_is_a_type_error():
    with pytest.raises(TypeError):
        tcc._merge_deployment_layer(_definition())


def test_platform_layer_is_keyword_only():
    with pytest.raises(TypeError):
        tcc.revalidate_transfer_config(_definition(), {"destination": "x"})


def test_definition_residue_never_wins_over_the_tenant_layer():
    merged = tcc._merge_deployment_layer(
        _definition(),
        platform_layer={
            "destination": TENANT_DESTINATION,
            "queueHealthUrl": TENANT_HEALTH_URL,
            "queueHealthToken": "tenant-token",
        },
    )
    assert merged["destination"] == TENANT_DESTINATION
    assert merged["queueHealthUrl"] == TENANT_HEALTH_URL
    assert merged["queueHealthToken"] == "tenant-token"
    # Not supplied by the tenant → removed, not left at the definition's value.
    for key in (
        "alternateDestination",
        "queueHealthTimeoutSeconds",
        "queueHealthCacheTtlSeconds",
    ):
        assert key not in merged
    assert merged["transferFailedMessage"] == "轉接失敗"


def test_empty_platform_layer_removes_all_six():
    merged = tcc._merge_deployment_layer(_definition(), platform_layer={})
    for key in SIX:
        assert key not in merged
    assert merged["transferFailedMessage"] == "轉接失敗"


@requires_sip_uri
def test_revalidate_uses_the_passed_layer_not_env():
    out = tcc.revalidate_transfer_config(
        _definition(),
        platform_layer={"destination": TENANT_DESTINATION, "queueHealthToken": "t"},
    )
    assert out["destination"] == TENANT_DESTINATION
    assert out.get("queueHealthToken") != "env-token"


def test_revalidate_with_empty_layer_has_no_destination():
    out = tcc.revalidate_transfer_config(_definition(), platform_layer={})
    assert not (out.get("destination") or "").strip()


# ── 4.6 四條讀取路徑，兩租戶 ────────────────────────────────────────────────
#
# 每條路徑各一組：取得的是**該通租戶**的部署層；第二租戶未設轉接時不轉第一租戶的
# 目的地。租戶 A＝第一號租戶（部署層來自 env 或租戶列皆同形），租戶 B＝第二租戶。

import types  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from types import MappingProxyType  # noqa: E402

from api.enums import ToolCategory, WorkflowRunMode  # noqa: E402
from api.services.ccp import tenant_settings as ts  # noqa: E402

ORG_A, ORG_B = 11, 22
A_DESTINATION = "tel:+886911111111"
B_DESTINATION = "tel:+886922222222"
A_HEALTH_URL = "http://queue:8080/internal/health"


def _snapshot(org: int, transfer: dict | None) -> ts.TenantSettings:
    groups = {}
    if transfer is not None:
        groups[ts.TRANSFER] = ts.Setting(MappingProxyType(transfer), ts.SOURCE_TENANT)
    return ts.TenantSettings(org, ts._frozen(groups))


TENANT_A = _snapshot(
    ORG_A,
    {
        "destination": A_DESTINATION,
        "queueHealthUrl": A_HEALTH_URL,
        "queueHealthToken": "a-token",
    },
)
TENANT_B = _snapshot(ORG_B, {"destination": B_DESTINATION})
TENANT_B_UNSET = _snapshot(ORG_B, None)
TENANT_B_WITH_FALLBACK = ts.TenantSettings(
    ORG_B,
    ts._frozen(
        {
            **TENANT_B.groups,
            ts.FALLBACK: ts.Setting(
                MappingProxyType({"destination": "tel:+886255550002"}),
                ts.SOURCE_TENANT,
            ),
        }
    ),
)


def _transfer_tool(config: dict | None = None):
    return types.SimpleNamespace(
        tool_uuid="xfer-1",
        category=ToolCategory.TRANSFER_CALL.value,
        definition={"type": "transfer_call", "config": config or _definition()},
    )


def _graph(tool_uuids=("xfer-1",)):
    return types.SimpleNamespace(
        nodes={"n1": types.SimpleNamespace(tool_uuids=list(tool_uuids))}
    )


@pytest.fixture
def tools_in_db(monkeypatch):
    from api.db import db_client

    async def fake_get_tools_by_uuids(uuids, organization_id):
        return [_transfer_tool()]

    monkeypatch.setattr(db_client, "get_tools_by_uuids", fake_get_tools_by_uuids)


@pytest.fixture
def config_events(monkeypatch):
    seen = []

    def fake_event(event, message, **fields):
        seen.append(event)

    monkeypatch.setattr(tcc, "_config_event", fake_event)
    return seen


# ① press-0／safetynet：engine.resolve_transfer_call_config → A，用 engine 快照


def _engine(org: int, settings):
    from api.services.workflow.pipecat_engine import PipecatEngine

    engine = PipecatEngine(
        workflow=_graph(),
        call_context_vars={},
        workflow_run_id=1,
        tenant_settings=settings,
    )
    engine._organization_id = org
    return engine


@requires_sip_uri
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org", "settings", "expected"),
    [(ORG_A, TENANT_A, A_DESTINATION), (ORG_B, TENANT_B, B_DESTINATION)],
)
async def test_path1_engine_lookup_uses_the_calls_tenant(
    tools_in_db, org, settings, expected
):
    config = await _engine(org, settings).resolve_transfer_call_config()
    assert config["destination"] == expected


@pytest.mark.asyncio
async def test_path1_second_tenant_unset_never_gets_the_first_tenants_destination(
    tools_in_db,
):
    config = await _engine(ORG_B, TENANT_B_UNSET).resolve_transfer_call_config()
    # Tool present, tenant layer empty → destination blank (not A's, not the
    # definition's residue): the defective-config branch, not a transfer.
    assert config is not None
    assert not (config.get("destination") or "").strip()
    assert DEFINITION_DESTINATION not in str(config)
    assert A_DESTINATION not in str(config)


@pytest.mark.asyncio
async def test_engine_without_snapshot_loads_its_own_organization(monkeypatch):
    """Non-LIVEKIT run modes get no snapshot from the runner: the engine loads
    one for the run's organization, once."""
    loaded = []

    async def fake_load(org):
        loaded.append(org)
        return TENANT_B

    monkeypatch.setattr(ts, "load_tenant_settings", fake_load)
    engine = _engine(ORG_B, None)
    assert await engine.get_tenant_settings() is TENANT_B
    assert await engine.get_tenant_settings() is TENANT_B
    assert loaded == [ORG_B]


@pytest.mark.asyncio
async def test_orgless_engine_gets_the_empty_snapshot(monkeypatch):
    from api.db import db_client

    async def no_org(run_id):
        return None

    monkeypatch.setattr(db_client, "get_organization_id_by_workflow_run_id", no_org)
    from api.services.workflow.pipecat_engine import PipecatEngine

    engine = PipecatEngine(workflow=_graph(), call_context_vars={}, workflow_run_id=1)
    assert (await engine.get_tenant_settings()).transfer_platform_layer() == {}


# ② AI 發起的轉接：custom tools handler 直讀 ORM row → B，用 engine 快照


async def _drive_ai_transfer(monkeypatch, settings):
    from api.db import db_client
    from api.services.workflow.pipecat_engine_custom_tools import CustomToolManager

    async def livekit_run(run_id):
        return types.SimpleNamespace(mode=WorkflowRunMode.LIVEKIT.value)

    monkeypatch.setattr(db_client, "get_workflow_run_by_id", livekit_run)

    async def get_settings():
        return settings

    engine = types.SimpleNamespace(_workflow_run_id=1, get_tenant_settings=get_settings)
    manager = CustomToolManager(engine)
    seen = {}

    async def fake_cold_transfer(config, workflow_run, params, properties):
        seen["transferred_to"] = config["destination"]

    async def fake_result(result, params, properties):
        seen["failed"] = result["reason"]

    monkeypatch.setattr(manager, "_handle_livekit_cold_transfer", fake_cold_transfer)
    monkeypatch.setattr(manager, "_handle_transfer_result", fake_result)
    handler = manager._create_transfer_call_handler(_transfer_tool(), "transfer")
    await handler(types.SimpleNamespace(arguments={}))
    return seen


@requires_sip_uri
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "expected"), [(TENANT_A, A_DESTINATION), (TENANT_B, B_DESTINATION)]
)
async def test_path2_ai_transfer_uses_the_calls_tenant(monkeypatch, settings, expected):
    seen = await _drive_ai_transfer(monkeypatch, settings)
    assert seen == {"transferred_to": expected}


@pytest.mark.asyncio
async def test_path2_second_tenant_unset_does_not_transfer(monkeypatch):
    seen = await _drive_ai_transfer(monkeypatch, TENANT_B_UNSET)
    assert seen == {"failed": "no_destination"}


# ③ 節點圖無轉接工具：_deployment_only_config 用傳入的租戶部署層


@requires_sip_uri
@pytest.mark.asyncio
async def test_path3_no_transfer_tool_falls_back_to_the_calls_tenant(config_events):
    config = await tcc.find_transfer_call_config(
        _graph(tool_uuids=()), ORG_B, settings=TENANT_B
    )
    assert config["destination"] == B_DESTINATION
    # The press-0 / overflow alert branch still fires (review gate F-11).
    assert "transfer.failed" in config_events


@pytest.mark.asyncio
async def test_path3_second_tenant_unset_stays_quiet_none(config_events):
    config = await tcc.find_transfer_call_config(
        _graph(tool_uuids=()), ORG_B, settings=TENANT_B_UNSET
    )
    assert config is None
    assert "transfer.failed" not in config_events


@pytest.mark.asyncio
async def test_lookup_without_snapshot_loads_the_given_organization(
    monkeypatch, tools_in_db
):
    loaded = []

    async def fake_load(org):
        loaded.append(org)
        return TENANT_B_UNSET

    monkeypatch.setattr(ts, "load_tenant_settings", fake_load)
    await tcc.find_transfer_call_config(_graph(), ORG_B)
    assert loaded == [ORG_B]


@pytest.mark.asyncio
async def test_lookup_with_unknown_organization_gets_the_empty_layer(
    monkeypatch, tools_in_db
):
    async def must_not_load(org):
        raise AssertionError("an unknown organization must not load anyone's settings")

    monkeypatch.setattr(ts, "load_tenant_settings", must_not_load)
    config = await tcc.find_transfer_call_config(_graph(), None)
    assert not (config.get("destination") or "").strip()


# ④ capacity 溢流鏈：dispatch 的 ResolvedDid.organization_id 載入快照


def _patch_overflow_workflow(monkeypatch, org):
    from api.db import db_client
    from api.tests.support.workflow_rows import workflow_row

    async def fake_get_workflow(workflow_id, *, organization_id):
        return workflow_row(organization_id=org)

    monkeypatch.setattr(db_client, "get_workflow", fake_get_workflow)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org", "settings", "expected_url"),
    [(ORG_A, TENANT_A, A_HEALTH_URL), (ORG_B, TENANT_B, None)],
)
async def test_path4_overflow_gate_probes_the_calls_tenant_queue(
    monkeypatch, tools_in_db, org, settings, expected_url
):
    from api.services.pipecat import capacity_gate, queue_health

    _patch_overflow_workflow(monkeypatch, org)
    seen = {}

    async def fake_health(cfg):
        seen["url"] = cfg.get("queueHealthUrl")
        return True

    monkeypatch.setattr(queue_health, "queue_is_healthy", fake_health)
    assert await capacity_gate._gate_allows(
        1, org, datetime.now(timezone.utc), settings=settings
    )
    # B has no health endpoint of its own: it must not inherit A's (nor the
    # definition's residue).
    assert seen["url"] == expected_url


@pytest.mark.asyncio
async def test_path4_overflow_chain_loads_the_dispatch_organization(monkeypatch):
    """The chain loads one snapshot for the ``organization_id`` dispatch passed
    (``ResolvedDid.organization_id``) and hands that same snapshot to the gate."""
    from api.services.pipecat import capacity_gate

    loaded, gated = [], []

    async def fake_load(org):
        loaded.append(org)
        return TENANT_B_WITH_FALLBACK

    async def spy_gate(workflow_id, organization_id, now, *, settings=None):
        gated.append(settings)
        return False

    monkeypatch.setattr(ts, "load_tenant_settings", fake_load)
    monkeypatch.setattr(capacity_gate, "_gate_allows", spy_gate)

    class _NoLk:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    from api.services.pipecat import livekit_cold_transfer, livekit_safetynet

    async def no_caller(room, lk=None):
        return None

    async def deleted(room, client):
        return None

    monkeypatch.setattr(livekit_cold_transfer, "livekit_api", lambda lk: _NoLk())
    monkeypatch.setattr(livekit_cold_transfer, "wait_for_sip_participant", no_caller)
    monkeypatch.setattr(livekit_safetynet, "delete_room", deleted)
    monkeypatch.setattr(capacity_gate.call_events, "emit", lambda *a, **k: None)

    await capacity_gate.capacity_overflow(
        "cs-room", active=6, limit=6, workflow_id=1, organization_id=ORG_B
    )
    assert loaded == [ORG_B]
    assert gated == [TENANT_B_WITH_FALLBACK]
