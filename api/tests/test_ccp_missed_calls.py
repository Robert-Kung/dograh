"""Missed-call query for the daily digest (line-missed-call-push 2.3–2.6, 2.10).

Against the real test database. Rows sit in November 2021 so nothing else in
the test DB falls into the queried windows; ``now`` is pinned accordingly.
"""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update

from api.db.models import (
    CcpCallMetaModel,
    OrganizationModel,
    UserModel,
    WorkflowRunModel,
)
from api.services.ccp import call_scope as cs
from api.services.ccp import missed_calls as mc

NOW = datetime(2021, 11, 20, 4, 0, tzinfo=UTC)
SINCE = datetime(2021, 11, 1, tzinfo=UTC)
UNTIL = datetime(2021, 11, 8, tzinfo=UTC)
IN_WINDOW = datetime(2021, 11, 3, 2, tzinfo=UTC)

SCOPE: dict = {}


async def _org_workflow(db_session, async_session, tag):
    org = OrganizationModel(provider_id=f"test-org-missed-{tag}")
    async_session.add(org)
    await async_session.flush()
    user = UserModel(
        provider_id=f"test-user-missed-{tag}", selected_organization_id=org.id
    )
    async_session.add(user)
    await async_session.flush()
    return await db_session.create_workflow(
        name=f"Missed {tag}",
        workflow_definition={"nodes": [], "edges": []},
        user_id=user.id,
        organization_id=org.id,
    )


@pytest.fixture
async def workflow(db_session, async_session):
    wf = await _org_workflow(db_session, async_session, "a")
    SCOPE["org"] = wf.organization_id
    return wf


@pytest.fixture
async def other_workflow(db_session, async_session):
    return await _org_workflow(db_session, async_session, "b")


@pytest.fixture
def add_run(workflow, async_session):
    async def _add(
        created_at: datetime = IN_WINDOW,
        *,
        outcome: str | None = "ai_completed",
        completed: bool = True,
        mode: str = "livekit",
        call_type: str = "inbound",
        facts: dict | None = None,
        disposition: str | None = None,
        smoke: bool = False,
        caller_masked: str | None = "***5678",
        meta: bool = True,
        wf=None,
    ) -> int:
        wf = wf or workflow
        annotations = {"call_outcome": outcome} if outcome else {}
        annotations.update(facts or {})
        run = WorkflowRunModel(
            name="missed-run",
            initial_context={"ccp_smoke": "true"} if smoke else {},
            workflow_id=wf.id,
            organization_id=wf.organization_id,
            mode=mode,
            call_type=call_type,
            is_completed=completed,
            created_at=created_at,
            annotations=annotations,
            usage_info={},
            gathered_context=(
                {"mapped_call_disposition": disposition} if disposition else {}
            ),
        )
        async_session.add(run)
        await async_session.flush()
        if meta:
            async_session.add(
                CcpCallMetaModel(workflow_run_id=run.id, caller_masked=caller_masked)
            )
            await async_session.flush()
        return run.id

    return _add


def _q(since=SINCE, until=UNTIL, codes=(), carry=(), limit=20) -> mc.MissedQuery:
    return mc.validate_query(
        since=since,
        until=until,
        codes=list(codes),
        carry_run_ids=list(carry),
        limit=limit,
    )


async def _query(q=None, *, org=None, now=NOW) -> dict:
    return await mc.query_missed_calls(
        q or _q(), organization_id=org or SCOPE["org"], now=now
    )


def _reasons(result) -> dict[int, str]:
    return {item["run_id"]: item["reason"] for item in result["items"]}


# --- 2.3 the scope split keeps scope_clause's meaning ----------------------

# scope_clause as it read before line-missed-call-push split it (task 2.3).
_SCOPE_BEFORE = """(
    organization_id = :organization_id
    AND mode = 'livekit'
    AND call_type = 'inbound'
    AND COALESCE(initial_context->>'ccp_smoke', '') <> 'true'
    AND (
        COALESCE(is_completed, false)
        OR starts_with(annotations->>'call_outcome', 'transferred:')
        OR annotations->>'call_outcome' = 'safetynet_terminated'
        OR created_at < :stale_before
    )
)"""


async def test_scope_clause_selects_the_same_runs_after_the_split(
    add_run, other_workflow, async_session
):
    recent = NOW - timedelta(hours=1)
    ids = [
        await add_run(),
        await add_run(outcome=None, completed=False),
        await add_run(recent, outcome=None, completed=False),
        await add_run(recent, outcome="transferred:safetynet", completed=False),
        await add_run(recent, outcome="safetynet_terminated", completed=False),
        await add_run(recent, outcome="transfer_failed:no_agent", completed=False),
        await add_run(recent, outcome=None, completed=True),
        await add_run(smoke=True),
        await add_run(mode="smallwebrtc"),
        await add_run(call_type="outbound"),
        await add_run(wf=other_workflow),
    ]
    params = {**cs.scope_params(SCOPE["org"], NOW), "ids": ids}

    async def selected(clause):
        rows = await async_session.execute(
            text(
                f"SELECT id FROM workflow_runs WHERE id = ANY(CAST(:ids AS integer[])) "
                f"AND {clause} ORDER BY id"
            ),
            params,
        )
        return [r[0] for r in rows]

    before = await selected(_SCOPE_BEFORE)
    assert await selected(cs.scope_clause()) == before
    assert len(before) == 5  # sanity: the batch exercises both sides


# --- 2.4 the four reasons ---------------------------------------------------


async def test_each_run_gets_one_reason(add_run):
    stale = IN_WINDOW  # created more than 6 h before NOW
    expect = {
        # 轉真人失敗
        await add_run(outcome="transfer_failed:no_agent"): "transfer_failed",
        await add_run(facts={"transfer_unavailable": True}): "transfer_failed",
        await add_run(
            stale, outcome=None, completed=False, facts={"transfer_unavailable": True}
        ): "transfer_failed",
        await add_run(
            outcome="transfer_failed:voice_tool", facts={"after_hours_transfer": True}
        ): "transfer_failed",
        # 系統異常
        await add_run(outcome="safetynet_terminated", completed=False): "system_error",
        await add_run(outcome="transfer_failed:press0_not_installed"): "system_error",
        await add_run(outcome="transfer_failed:config_unresolvable"): "system_error",
        await add_run(outcome="transfer_unknown"): "system_error",
        await add_run(stale, outcome=None, completed=False): "system_error",
        # 打烊來電
        await add_run(facts={"after_hours_transfer": True}): "after_hours",
        await add_run(facts={"after_hours_hangup": True}): "after_hours",
    }
    excluded = [
        await add_run(
            outcome="transferred:voice_tool", facts={"transfer_unavailable": True}
        ),
        await add_run(outcome="transferred:safetynet", completed=False),
        await add_run(),  # 夜間 AI 已處理完：ai_completed, no marker
        await add_run(outcome="transferred:voice_tool"),  # 打烊轉夜間隊列成功
    ]

    result = await _query(_q(limit=50))

    assert _reasons(result) == expect
    assert not set(excluded) & set(_reasons(result))
    assert result["counts"] == {
        "transfer_failed": 4,
        "system_error": 5,
        "after_hours": 2,
        "ai_unresolved": 0,
    }
    assert result["unsettled_run_ids"] == []


async def test_ai_unresolved_uses_the_requested_codes(add_run):
    rid = await add_run(disposition=" Callback_Request \n")
    other = await add_run(disposition="general_inquiry")

    assert _reasons(await _query(_q(codes=["callback_request"]))) == {
        rid: "ai_unresolved"
    }
    assert other not in _reasons(await _query(_q(codes=["callback_request"])))
    assert _reasons(await _query(_q())) == {}  # empty list: the class is off


async def test_after_hours_beats_ai_unresolved(add_run):
    rid = await add_run(
        disposition="callback_request", facts={"after_hours_hangup": True}
    )
    assert _reasons(await _query(_q(codes=["callback_request"]))) == {
        rid: "after_hours"
    }


async def test_out_of_scope_runs_never_appear(add_run):
    await add_run(outcome="transfer_failed:no_agent", smoke=True)
    await add_run(outcome="transfer_failed:no_agent", mode="smallwebrtc")
    await add_run(outcome="transfer_failed:no_agent", call_type="outbound")
    await add_run(
        outcome="transfer_failed:no_agent", created_at=UNTIL + timedelta(seconds=1)
    )
    await add_run(
        outcome="transfer_failed:no_agent", created_at=SINCE
    )  # (since, until]
    edge = await add_run(outcome="transfer_failed:no_agent", created_at=UNTIL)

    result = await _query()

    assert _reasons(result) == {edge: "transfer_failed"}
    assert result["counts"]["transfer_failed"] == 1


async def test_caller_masked_is_null_after_retention(add_run):
    cleared = await add_run(outcome="safetynet_terminated", caller_masked=None)
    no_meta = await add_run(outcome="safetynet_terminated", meta=False)
    kept = await add_run(outcome="safetynet_terminated")

    items = {i["run_id"]: i for i in (await _query())["items"]}

    assert items[cleared]["caller_masked"] is None
    assert items[no_meta]["caller_masked"] is None
    assert items[kept]["caller_masked"] == "***5678"
    assert set(items[kept]) == {"run_id", "started_at", "caller_masked", "reason"}


# --- 2.5 settled vs unsettled -----------------------------------------------

WINDOW_NOW = _q(since=NOW - timedelta(days=1), until=NOW)


async def test_completed_without_outcome_is_unsettled(add_run, async_session):
    """〈未結算通話的延續〉已完成但結局尚未寫入."""
    rid = await add_run(NOW - timedelta(hours=1), outcome=None, completed=True)

    first = await _query(WINDOW_NOW)
    assert first["unsettled_run_ids"] == [rid]
    assert first["items"] == [] and sum(first["counts"].values()) == 0

    await async_session.execute(
        update(WorkflowRunModel)
        .where(WorkflowRunModel.id == rid)
        .values(annotations={"call_outcome": "transfer_failed:voice_tool"})
    )
    await async_session.flush()
    later = _q(since=NOW, until=NOW + timedelta(hours=1), carry=[rid])
    second = await _query(later, now=NOW + timedelta(hours=1))
    assert _reasons(second) == {rid: "transfer_failed"}
    assert second["unsettled_run_ids"] == []


@pytest.mark.parametrize("completed", [True, False], ids=["cancelled", "pre-start"])
async def test_no_outcome_settles_as_system_error_after_six_hours(add_run, completed):
    """〈未結算通話的延續〉管線被取消未寫結局／〈每通只歸一類〉啟動前掛斷的 run."""
    young = await add_run(
        NOW - timedelta(hours=5, minutes=59), outcome=None, completed=completed
    )
    old = await add_run(
        NOW - timedelta(hours=6, minutes=1), outcome=None, completed=completed
    )

    result = await _query(WINDOW_NOW)

    assert result["unsettled_run_ids"] == [young]
    assert _reasons(result) == {old: "system_error"}


async def test_a_failed_transfer_not_yet_completed_is_unsettled(add_run):
    rid = await add_run(
        NOW - timedelta(minutes=5), outcome="transfer_failed:no_agent", completed=False
    )
    result = await _query(WINDOW_NOW)
    assert result["unsettled_run_ids"] == [rid]
    assert result["items"] == []


# --- 2.6 counts, top N, carry, caps ----------------------------------------


async def test_counts_are_complete_and_the_top_n_follows_priority(add_run):
    """〈逐筆列出與計數〉大量來電仍逐通計入."""
    base = datetime(2021, 11, 2, tzinfo=UTC)
    failed = [
        await add_run(base + timedelta(minutes=i), outcome="transfer_failed:no_agent")
        for i in range(5)
    ]
    closed = [
        await add_run(
            base + timedelta(minutes=10 + i), facts={"after_hours_hangup": True}
        )
        for i in range(300)
    ]

    result = await _query()

    assert result["counts"] == {
        "transfer_failed": 5,
        "system_error": 0,
        "after_hours": 300,
        "ai_unresolved": 0,
    }
    ids = [i["run_id"] for i in result["items"]]
    assert ids[:5] == failed[::-1]  # newest first within a reason
    assert ids[5:] == closed[::-1][:15]
    assert len(ids) == 20


async def test_a_call_in_progress_is_carried_and_counted_once(add_run, async_session):
    """〈未結算通話的延續〉送出時仍在通話中."""
    rid = await add_run(NOW - timedelta(minutes=30), outcome=None, completed=False)
    first = await _query(WINDOW_NOW)
    assert first["unsettled_run_ids"] == [rid]

    await async_session.execute(
        update(WorkflowRunModel)
        .where(WorkflowRunModel.id == rid)
        .values(
            is_completed=True,
            annotations={"call_outcome": "transfer_failed:voice_tool"},
        )
    )
    await async_session.flush()
    next_day = NOW + timedelta(days=1)
    second = await _query(
        _q(since=NOW, until=next_day, carry=first["unsettled_run_ids"]), now=next_day
    )
    assert _reasons(second) == {rid: "transfer_failed"}
    assert second["counts"]["transfer_failed"] == 1
    third = await _query(
        _q(since=next_day, until=next_day + timedelta(days=1)),
        now=next_day + timedelta(days=1),
    )
    assert rid not in _reasons(third)


async def test_unsettled_cap(add_run):
    """〈dograh 漏接查詢端點〉未結算超過上限: 500 正常, 501 拒絕."""
    recent = NOW - timedelta(minutes=10)
    ids = [
        await add_run(recent, outcome=None, completed=False, meta=False)
        for _ in range(500)
    ]
    result = await _query(WINDOW_NOW)
    assert sorted(result["unsettled_run_ids"]) == sorted(ids)

    await add_run(recent, outcome=None, completed=False, meta=False)
    with pytest.raises(mc.UnsettledOverflow):
        await _query(WINDOW_NOW)


async def test_statement_timeout_raises(db_session, monkeypatch, workflow):
    """Same timeout constant and detection as call records (review R10)."""
    from api.services.ccp import call_records as cr

    monkeypatch.setattr(cr, "STATEMENT_TIMEOUT", "1ms")
    monkeypatch.setattr(mc, "_MISSED_SQL", text("SELECT 1 FROM pg_sleep(1)"))
    with pytest.raises(mc.MissedCallsTimeout):
        await _query()


async def test_one_statement_one_snapshot(add_run, monkeypatch):
    """Review R1: unsettled ids, counts and items come from ONE statement, so
    they share one snapshot — a run settling meanwhile cannot be listed beyond
    its count, nor counted and carried at once. And one statement timeout
    bounds the whole query (R10)."""
    from api.db import db_client

    await add_run(NOW - timedelta(hours=1), outcome="transfer_failed:refer_failed")
    await add_run(NOW - timedelta(minutes=5), outcome=None, completed=False)
    statements = []
    real = db_client.async_session

    def spying():
        cm = real()

        class Wrap:
            async def __aenter__(self):
                session = await cm.__aenter__()
                execute = session.execute

                async def spy(stmt, *args, **kwargs):
                    statements.append(str(stmt))
                    return await execute(stmt, *args, **kwargs)

                session.execute = spy
                return session

            async def __aexit__(self, *exc):
                return await cm.__aexit__(*exc)

        return Wrap()

    monkeypatch.setattr(db_client, "async_session", spying)
    window = _q(since=NOW - timedelta(days=7), until=NOW)
    result = await _query(window)
    assert result["counts"]["transfer_failed"] >= 1 and result["unsettled_run_ids"]
    queries = [s for s in statements if not s.lstrip().upper().startswith("SET ")]
    assert len(queries) == 1, statements
    assert statements[0].startswith("SET LOCAL statement_timeout")


# --- validation (no DB) -----------------------------------------------------


@pytest.mark.parametrize(
    "kwargs,code",
    [
        ({"until": SINCE + timedelta(days=7, seconds=1)}, "window_invalid"),
        ({"until": SINCE + timedelta(days=8)}, "window_invalid"),
        ({"until": SINCE}, "window_invalid"),
        ({"since": SINCE.replace(tzinfo=None)}, "window_invalid"),
        ({"codes": ["Bad Code"]}, "codes_invalid"),
        ({"carry_run_ids": list(range(1, 502))}, "carry_invalid"),
        ({"carry_run_ids": [0]}, "carry_invalid"),
        ({"carry_run_ids": [True]}, "carry_invalid"),
        ({"limit": 0}, "limit_invalid"),
        ({"limit": 51}, "limit_invalid"),
    ],
)
def test_invalid_queries_are_fixed_codes(kwargs, code):
    args = {
        "since": SINCE,
        "until": SINCE + timedelta(days=7),
        "codes": [],
        "carry_run_ids": [],
        "limit": 20,
        **kwargs,
    }
    with pytest.raises(mc.MissedCallsInvalid) as caught:
        mc.validate_query(**args)
    assert str(caught.value) == code


def test_a_seven_day_window_and_500_carry_ids_are_accepted():
    q = mc.validate_query(
        since=SINCE,
        until=SINCE + timedelta(days=7),
        codes=["callback_request"],
        carry_run_ids=list(range(1, 501)),
        limit=50,
    )
    assert len(q.carry_run_ids) == 500 and q.limit == 50


# --- 2.10 the same rules through the HTTP endpoint --------------------------

SECRET = "test-dograh-call-records-secret"
URL = "/api/v1/internal/missed-calls"


@pytest.fixture
def http(monkeypatch, workflow):
    from fastapi import FastAPI

    from api.routes import ccp_missed_calls

    monkeypatch.setattr("api.constants.DOGRAH_CALL_RECORDS_SECRET", SECRET)

    async def is_tenant(organization_id):
        return organization_id == workflow.organization_id

    monkeypatch.setattr("api.services.ccp.tenants.is_tenant", is_tenant)
    app = FastAPI()
    app.include_router(ccp_missed_calls.router, prefix="/api/v1")
    headers = {
        "X-Dograh-Call-Records-Secret": SECRET,
        "X-CCP-Organization-Id": str(workflow.organization_id),
    }
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://dograh")
    return client, headers


def _body(**kw):
    return {
        "since": SINCE.isoformat(),
        "until": UNTIL.isoformat(),
        "codes": [],
        "carry_run_ids": [],
        "limit": 20,
        **kw,
    }


async def test_endpoint_returns_one_of_each_reason_and_four_fields(http, add_run):
    client, headers = http
    expect = {
        await add_run(outcome="transfer_failed:no_agent"): "transfer_failed",
        await add_run(outcome="safetynet_terminated", completed=False): "system_error",
        await add_run(facts={"after_hours_transfer": True}): "after_hours",
        await add_run(disposition="callback_request"): "ai_unresolved",
    }
    skipped = await add_run(outcome="transferred:safetynet", completed=False)

    async with client:
        r = await client.post(
            URL, json=_body(codes=["callback_request"]), headers=headers
        )

    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"counts", "items", "unsettled_run_ids"}
    assert {i["run_id"]: i["reason"] for i in body["items"]} == expect
    assert skipped not in {i["run_id"] for i in body["items"]}
    assert body["counts"] == dict.fromkeys(mc.REASONS, 1)
    for item in body["items"]:
        assert set(item) == {"run_id", "started_at", "caller_masked", "reason"}
        assert item["caller_masked"] == "***5678"


async def test_endpoint_counts_are_not_limited_by_the_listed_rows(http, add_run):
    """〈dograh 漏接查詢端點〉完整計數不受列出筆數限制."""
    client, headers = http
    for i in range(120):
        await add_run(
            IN_WINDOW + timedelta(seconds=i), outcome="transfer_failed:no_agent"
        )

    async with client:
        r = await client.post(URL, json=_body(limit=20), headers=headers)

    body = r.json()
    assert body["counts"]["transfer_failed"] == 120
    assert len(body["items"]) == 20
    assert all(len(i) == 4 for i in body["items"])
