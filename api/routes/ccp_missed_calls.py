"""Internal missed-call query for the daily LINE digest (line-missed-call-push D5).

Service-to-service only: the call-records secret (the result is a subset of
call-records data, same trust) and the organization header, both checked
before the body; the editor gateway denies the path. Thin wrapper — the
validation and the query live in api.services.ccp.missed_calls.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from loguru import logger
from pydantic import BaseModel, BeforeValidator, ConfigDict, StrictInt

from api.routes.ccp_call_records import TenantOrganization, _require_secret
from api.services.ccp import missed_calls as mc

router = APIRouter(prefix="/internal", tags=["internal"])

Reason = Literal["transfer_failed", "system_error", "after_hours", "ai_unresolved"]


def _iso_text(value):
    # ISO 8601 text only: pydantic would also take a number as a timestamp.
    if not isinstance(value, str):
        raise ValueError("not text")
    return value


IsoInstant = Annotated[datetime, BeforeValidator(_iso_text)]


class MissedCallsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: IsoInstant
    until: IsoInstant
    codes: list[str] = []
    carry_run_ids: list[StrictInt] = []
    limit: StrictInt = 20


class MissedCounts(BaseModel):
    transfer_failed: int
    system_error: int
    after_hours: int
    ai_unresolved: int


class MissedItem(BaseModel):
    run_id: int
    started_at: datetime
    caller_masked: str | None
    reason: Reason


class MissedCallsResponse(BaseModel):
    counts: MissedCounts
    items: list[MissedItem]
    unsettled_run_ids: list[int]


def _invalid(code: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=code)


@router.post(
    "/missed-calls",
    response_model=MissedCallsResponse,
    dependencies=[Depends(_require_secret)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": MissedCallsBody.model_json_schema()}
            },
        }
    },
)
async def missed_calls(
    request: Request, organization_id: TenantOrganization
) -> MissedCallsResponse:
    # Parsed by hand so a malformed body is a fixed code, not pydantic's echo.
    try:
        body = MissedCallsBody.model_validate(await request.json())
    except Exception:
        raise _invalid("query_invalid") from None
    try:
        query = mc.validate_query(
            since=body.since,
            until=body.until,
            codes=body.codes,
            carry_run_ids=body.carry_run_ids,
            limit=body.limit,
        )
    except mc.MissedCallsInvalid as exc:
        raise _invalid(str(exc)) from None
    try:
        result = await mc.query_missed_calls(query, organization_id=organization_id)
    except mc.UnsettledOverflow:
        logger.warning("missed calls: unsettled runs over the cap")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="unsettled_overflow"
        ) from None
    except mc.MissedCallsTimeout:
        logger.warning("missed calls: statement timeout")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="timeout"
        ) from None
    except Exception as exc:
        # Type only: a DB error message could quote row values.
        logger.error(f"missed calls failed: {type(exc).__name__}")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="unavailable"
        ) from None
    return MissedCallsResponse.model_validate(result)
