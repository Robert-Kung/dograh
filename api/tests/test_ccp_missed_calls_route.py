"""Internal missed-calls route: auth, organization, fixed 422 codes, 503s (2.7)."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import ccp_missed_calls as route
from api.services.ccp import missed_calls as mc

SECRET = "test-dograh-call-records-secret"
DEVOPS = "test-dograh-devops-secret"
URL = "/api/v1/internal/missed-calls"
TENANT = 7
ORG_HEADER = "X-CCP-Organization-Id"
BODY = {
    "since": "2021-11-01T00:15:00Z",
    "until": "2021-11-02T00:15:00Z",
    "codes": ["callback_request"],
    "carry_run_ids": [11, 12],
    "limit": 20,
}
RESULT = {
    "counts": {
        "transfer_failed": 1,
        "system_error": 0,
        "after_hours": 0,
        "ai_unresolved": 0,
    },
    "items": [
        {
            "run_id": 5,
            "started_at": "2021-11-01T02:00:00+00:00",
            "caller_masked": "***5678",
            "reason": "transfer_failed",
        }
    ],
    "unsettled_run_ids": [12],
}


@pytest.fixture
def svc(monkeypatch):
    seen = []

    async def fake(query, *, organization_id, **_):
        seen.append((query, organization_id))
        return RESULT

    monkeypatch.setattr(mc, "query_missed_calls", fake)
    return seen


def _client(monkeypatch, configured=SECRET) -> TestClient:
    monkeypatch.setattr("api.constants.DOGRAH_CALL_RECORDS_SECRET", configured)
    monkeypatch.setattr("api.constants.DOGRAH_DEVOPS_SECRET", DEVOPS)

    async def is_tenant(organization_id):
        return organization_id == TENANT

    monkeypatch.setattr("api.services.ccp.tenants.is_tenant", is_tenant)
    app = FastAPI()
    app.include_router(route.router, prefix="/api/v1")
    return TestClient(app)


def _h(secret=SECRET, org=str(TENANT)):
    headers = {} if secret is None else {"X-Dograh-Call-Records-Secret": secret}
    return headers if org is None else {**headers, ORG_HEADER: org}


def test_shape_and_query(monkeypatch, svc):
    r = _client(monkeypatch).post(URL, json=BODY, headers=_h())
    assert r.status_code == 200
    assert r.json()["items"][0] == RESULT["items"][0] | {
        "started_at": "2021-11-01T02:00:00Z"
    }
    ((query, org),) = svc
    assert org == TENANT
    assert query.codes == ("callback_request",)
    assert query.carry_run_ids == (11, 12)


def test_unconfigured_secret_is_503(monkeypatch, svc):
    r = _client(monkeypatch, configured=None).post(URL, json=BODY, headers=_h())
    assert r.status_code == 503 and svc == []


@pytest.mark.parametrize(
    "headers",
    [
        {ORG_HEADER: str(TENANT)},
        _h("wrong"),
        {"X-Dograh-Devops-Secret": DEVOPS, ORG_HEADER: str(TENANT)},
        _h(DEVOPS),
    ],
    ids=["missing", "wrong", "devops-header", "devops-value"],
)
def test_bad_secret_is_403_before_the_body(monkeypatch, svc, headers):
    client = _client(monkeypatch)
    assert client.post(URL, json=BODY, headers=headers).status_code == 403
    assert client.post(URL, content=b"{", headers=headers).status_code == 403
    assert svc == []


def test_missing_organization_is_400(monkeypatch, svc):
    r = _client(monkeypatch).post(URL, json=BODY, headers=_h(org=None))
    assert (r.status_code, r.json()) == (400, {"detail": "organization_required"})
    assert svc == []


def test_non_tenant_organization_is_403(monkeypatch, svc):
    r = _client(monkeypatch).post(URL, json=BODY, headers=_h(org="8"))
    assert (r.status_code, r.json()) == (403, {"detail": "tenant_unknown"})
    assert svc == []


@pytest.mark.parametrize(
    "body,code",
    [
        ({**BODY, "until": "2021-11-09T00:15:00Z"}, "window_invalid"),  # 8 days
        ({**BODY, "until": BODY["since"]}, "window_invalid"),
        ({**BODY, "since": "2021-11-01T00:15:00"}, "window_invalid"),  # naive
        ({**BODY, "since": 1635725700}, "query_invalid"),  # not ISO text
        ({**BODY, "since": "yesterday 0912345678"}, "query_invalid"),
        ({**BODY, "codes": ["<script>"]}, "codes_invalid"),
        ({**BODY, "carry_run_ids": list(range(1, 502))}, "carry_invalid"),
        ({**BODY, "carry_run_ids": ["12"]}, "query_invalid"),
        ({**BODY, "carry_run_ids": [0]}, "carry_invalid"),
        ({**BODY, "limit": 51}, "limit_invalid"),
        ({**BODY, "limit": 0}, "limit_invalid"),
        ({**BODY, "limit": "20"}, "query_invalid"),
        ({**BODY, "extra": 1}, "query_invalid"),
        ([1, 2], "query_invalid"),
    ],
)
def test_422_is_a_fixed_code_without_echo(monkeypatch, svc, body, code):
    r = _client(monkeypatch).post(URL, json=body, headers=_h())
    assert r.status_code == 422
    assert r.json() == {"detail": code}
    assert "0912345678" not in r.text
    assert svc == []


def test_non_json_is_422(monkeypatch, svc):
    r = _client(monkeypatch).post(URL, content=b"nope", headers=_h())
    assert (r.status_code, r.json()) == (422, {"detail": "query_invalid"})


@pytest.mark.parametrize(
    "exc,detail",
    [
        (mc.UnsettledOverflow(), "unsettled_overflow"),
        (mc.MissedCallsTimeout(), "timeout"),
        (RuntimeError("row 0912345678"), "unavailable"),
    ],
)
def test_service_failure_is_503(monkeypatch, exc, detail):
    async def boom(*a, **k):
        raise exc

    monkeypatch.setattr(mc, "query_missed_calls", boom)
    r = _client(monkeypatch).post(URL, json=BODY, headers=_h())
    assert (r.status_code, r.json()) == (503, {"detail": detail})
    assert "0912345678" not in r.text
    assert "counts" not in r.text
