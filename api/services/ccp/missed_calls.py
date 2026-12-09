"""Missed calls that need a call back, for the daily digest (line-missed-call-push D5).

One window ``(since, until]`` of one organization's AI-reception runs, plus
run ids carried over from the previous digest because they had not settled.
Each settled run falls into at most one reason, in priority order:

1. ``transfer_failed`` — the usage report's "transfer failed" class, or the
   ``transfer_unavailable`` marker unless the call was later transferred or
   ended by the safetynet;
2. ``system_error`` — ``safetynet_terminated``, or the usage report's
   "unrecorded" class (no outcome, a setup-defect marker, ``transfer_unknown``);
   ``transferred:safetynet`` is *not* one (the report counts it as a system
   error; the digest does not — the call was handed off);
3. ``after_hours`` — ``ai_completed`` with an after-hours marker;
4. ``ai_unresolved`` — ``ai_completed`` whose category is in the requested codes.

Everything else (``transferred:*``) needs no call back. A run that has not
settled is returned by id only, never counted or listed. The classification
only combines ``call_scope`` fragments — there is no second outcome mapping.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.db import db_client
from api.services.ccp import call_records as cr
from api.services.ccp import call_scope as cs

MAX_WINDOW = timedelta(days=7)
MAX_CARRY = 500
MAX_UNSETTLED = 500
MAX_LIMIT = 50
MAX_RUN_ID = 2147483647
REASONS = ("transfer_failed", "system_error", "after_hours", "ai_unresolved")


class MissedCallsInvalid(ValueError):
    """Rejected input. ``str(exc)`` is a fixed code, never the value."""


class MissedCallsTimeout(Exception):
    """The statement timeout fired."""


class UnsettledOverflow(Exception):
    """More unsettled runs than one response may carry; no partial result."""


@dataclass(frozen=True)
class MissedQuery:
    since: datetime
    until: datetime
    codes: tuple[str, ...]
    carry_run_ids: tuple[int, ...]
    limit: int


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_query(
    *,
    since: datetime,
    until: datetime,
    codes: list[str],
    carry_run_ids: list[int],
    limit: int,
) -> MissedQuery:
    if not isinstance(since, datetime) or not isinstance(until, datetime):
        raise MissedCallsInvalid("window_invalid")
    if since.tzinfo is None or until.tzinfo is None:
        raise MissedCallsInvalid("window_invalid")
    if not since < until or until - since > MAX_WINDOW:
        raise MissedCallsInvalid("window_invalid")
    try:
        codes_t = cs.validate_codes(codes)
    except cs.ScopeInvalid:
        raise MissedCallsInvalid("codes_invalid") from None
    if not isinstance(carry_run_ids, list) or len(carry_run_ids) > MAX_CARRY:
        raise MissedCallsInvalid("carry_invalid")
    if not all(_is_int(r) and 1 <= r <= MAX_RUN_ID for r in carry_run_ids):
        raise MissedCallsInvalid("carry_invalid")
    if not _is_int(limit) or not 1 <= limit <= MAX_LIMIT:
        raise MissedCallsInvalid("limit_invalid")
    return MissedQuery(
        since=since.astimezone(UTC),
        until=until.astimezone(UTC),
        codes=codes_t,
        carry_run_ids=tuple(sorted(set(carry_run_ids))),
        limit=limit,
    )


def _flag(key: str) -> str:
    return f"wr.annotations->>'{key}' = 'true'"


_O = "COALESCE(wr.annotations->>'call_outcome', '')"

_REASON = f"""CASE
    WHEN {cs.outcome_class_expr(_O)} = 'transfer_failed'
        OR ({_flag("transfer_unavailable")}
            AND NOT starts_with({_O}, 'transferred:')
            AND {_O} <> 'safetynet_terminated')
        THEN 'transfer_failed'
    WHEN {_O} = 'safetynet_terminated'
        OR {cs.outcome_class_expr(_O)} = 'unrecorded'
        THEN 'system_error'
    WHEN {_O} = 'ai_completed'
        AND ({_flag("after_hours_transfer")} OR {_flag("after_hours_hangup")})
        THEN 'after_hours'
    WHEN {_O} = 'ai_completed' AND {cs.category_expr("wr.")} IS NOT NULL
        THEN 'ai_unresolved'
END"""

# Stricter than ``ended_clause``: a completed run whose outcome is not yet
# written (``ai_completed`` lands after ``is_completed``) is not settled — an
# empty outcome there would read as a system error. COALESCE: the terminal
# clause is NULL for a run without an outcome, and NOT NULL would drop the run
# from the unsettled list instead of carrying it.
_SETTLED = f"""COALESCE(
    (COALESCE(wr.is_completed, false) AND {_O} <> '')
    OR {cs.terminal_outcome_clause("wr.")}
    OR wr.created_at < :stale_before,
    false
)"""

_CLASSIFIED = f"""
    SELECT wr.id, wr.created_at, {_SETTLED} AS settled, {_REASON} AS reason
    FROM workflow_runs wr
    WHERE {cs.population_clause("wr.")}
      AND (
          (wr.created_at > :since AND wr.created_at <= :until)
          OR wr.id = ANY(CAST(:carry AS integer[]))
      )
"""

_PRIORITY = "CASE c.reason " + " ".join(
    f"WHEN '{r}' THEN {i}" for i, r in enumerate(REASONS)
)
_PRIORITY += " END"

# One statement for all three parts (review R1／R10): they must come from the
# same snapshot — three statements under READ COMMITTED each take their own,
# and a run settling in between would be listed beyond its count or counted
# and carried at once. One statement is also bounded by one statement
# timeout, so dograh answers (or fails) well inside the queue's 8 s budget.
_MISSED_SQL = text(
    f"""WITH c AS ({_CLASSIFIED}),
    u AS (
        SELECT id FROM c WHERE NOT settled ORDER BY id LIMIT :unsettled_cap
    ),
    k AS (
        SELECT reason, count(*) AS n FROM c
        WHERE settled AND reason IS NOT NULL GROUP BY reason
    ),
    i AS (
        SELECT c.id, c.created_at, c.reason, m.caller_masked,
               row_number() OVER (
                   ORDER BY {_PRIORITY}, c.created_at DESC, c.id DESC
               ) AS ord
        FROM c LEFT JOIN ccp_call_meta m ON m.workflow_run_id = c.id
        WHERE c.settled AND c.reason IS NOT NULL
    )
    SELECT 'u' AS part, id, NULL::timestamptz AS created_at, NULL::text AS reason,
           NULL::text AS caller_masked, NULL::bigint AS n, id AS ord FROM u
    UNION ALL
    SELECT 'k', NULL, NULL, reason, NULL, n, NULL FROM k
    UNION ALL
    SELECT 'i', id, created_at, reason, caller_masked, NULL, ord FROM i
    WHERE ord <= :limit
    ORDER BY part, ord"""
)


async def query_missed_calls(
    query: MissedQuery, *, organization_id: int, now: datetime | None = None
) -> dict:
    params = {
        **cs.scope_params(organization_id, now),
        **cs.category_params(query.codes),
        "since": query.since,
        "until": query.until,
        "carry": list(query.carry_run_ids),
        "unsettled_cap": MAX_UNSETTLED + 1,
        "limit": query.limit,
    }
    try:
        # The autobegun transaction carries SET LOCAL and is rolled back when
        # the session closes. Same timeout and detection as call records.
        async with db_client.async_session() as session:
            await session.execute(
                text(f"SET LOCAL statement_timeout = '{cr.STATEMENT_TIMEOUT}'")
            )
            result = (await session.execute(_MISSED_SQL, params)).all()
    except DBAPIError as exc:
        if cr._is_statement_timeout(exc):
            raise MissedCallsTimeout() from None
        raise
    unsettled = [row.id for row in result if row.part == "u"]
    if len(unsettled) > MAX_UNSETTLED:
        raise UnsettledOverflow()
    counts = {r: 0 for r in REASONS}
    for row in result:
        if row.part == "k":
            counts[row.reason] = int(row.n)
    rows = [
        (row.id, row.created_at, row.reason, row.caller_masked)
        for row in result
        if row.part == "i"
    ]
    return {
        "counts": counts,
        "items": [
            {
                "run_id": run_id,
                "started_at": created_at.astimezone(UTC).isoformat(),
                "caller_masked": caller_masked,
                "reason": reason,
            }
            for run_id, created_at, reason, caller_masked in rows
        ],
        "unsettled_run_ids": unsettled,
    }
