"""PDPA retention sweeps for call recordings and transcripts (S-L8-RECORD, ccp W4c).

Daily cron mirroring :mod:`api.tasks.ticket_retention`, run per organization
with that tenant's ``CCP_RETENTION`` (the first tenant's env defaults when it
has not written the key; mt-s1-tenant-settings D10). Two sweeps on separate
settings:

- audio — ``audio_days``: mixed and per-track recordings;
- transcript — ``transcript_days`` (days or ``never``): the transcript object,
  its DB copy, the caller number's derived data and the extracted values.

A suspended tenant is swept as usual (retention is a legal ceiling). An
organization that is not a CCP tenant is swept on the first tenant's periods,
with an event every day. One organization's failure never stops the others.

Each deletion leaves an insert-only audit row with its scope and organization.
Idempotent — a cleared row never matches again; per-run failures are logged
and re-picked on the next sweep. The consent record in workflow_run
annotations is compliance evidence and is never touched here.
"""

from loguru import logger

from api.db import db_client
from api.services.ccp import tenant_settings, tenants
from api.services.observability.call_events import emit
from api.services.storage import get_storage_for_backend
from api.utils.recording_artifacts import get_recording_storage_key


def log_retention_event(
    workflow_run_id: int,
    object_keys: list[str],
    days: int,
    scope: str,
    organization_id: int,
) -> None:
    """Structured ``retention.recording_deleted`` event via the unified path."""
    emit(
        "retention.recording_deleted",
        room_name="",
        reason=f"scope={scope} retention_days={days}",
        workflow_run_id=workflow_run_id,
        object_keys=object_keys,
        organization_id=organization_id,
    )


def _org_event(event: str, organization_id: int, reason: str) -> None:
    logger.error(f"{event}: organization={organization_id} {reason}")
    emit(event, room_name="", reason=reason, organization_id=organization_id)


def _audio_keys(run) -> list[str]:
    keys = [run.recording_url]
    for track in ("user", "bot"):
        keys.append(get_recording_storage_key(run.extra, track))
    return [k for k in keys if k]


def _transcript_keys(run) -> list[str]:
    return [run.transcript_url] if run.transcript_url else []


BATCH = 500
# A day's sweep stops after this many batches (500 000 runs) and resumes the
# next day; failed runs are passed over by id so they cannot hold a batch.
MAX_BATCHES = 1000


async def _sweep(org: int, scope: str, days: int, fetch, keys_of, clear) -> int:
    deleted, after_id = 0, 0
    for _ in range(MAX_BATCHES):
        runs = await fetch(days, organization_id=org, limit=BATCH, after_id=after_id)
        for run in runs:
            if await _expire(org, scope, days, run, keys_of(run), clear):
                deleted += 1
        if len(runs) < BATCH:
            break
        after_id = runs[-1].id
    if deleted:
        logger.info(
            f"recording_retention: organization={org} {scope} deleted for "
            f"{deleted} runs (retention_days={days})"
        )
    return deleted


async def _expire(org: int, scope: str, days: int, run, keys: list[str], clear) -> bool:
    try:
        # nothing in storage (DB copy, number, extracted values only): no
        # backend to resolve
        if keys:
            fs = get_storage_for_backend(run.storage_backend)
            failures = [key for key in keys if not await fs.adelete_file(key)]
            if failures:
                raise RuntimeError(f"storage delete failed for {len(failures)} objects")
        await clear(run.id)
        await db_client.create_recording_retention_audit(
            run.id,
            object_keys=keys,
            retention_days=days,
            result="ok",
            scope=scope,
            organization_id=org,
        )
        log_retention_event(run.id, keys, days, scope, org)
        return True
    except Exception as e:
        # Leave the row intact — still pending means the next sweep retries.
        # Type only: a DB error's text quotes bound parameters (logs,
        # gathered_context) into an insert-only table no retention reaches.
        reason = type(e).__name__
        logger.error(f"{scope} retention failed for run {run.id}: {reason}")
        await db_client.create_recording_retention_audit(
            run.id,
            object_keys=keys,
            retention_days=days,
            result=f"failed: {reason}",
            scope=scope,
            organization_id=org,
        )
        return False


async def retention_settings(org: int) -> tenant_settings.TenantSettings | None:
    """The periods ``org``'s runs are swept on; None skips the organization.

    A CCP tenant (suspended included) → its own snapshot. Any other
    organization → the first tenant's effective periods, with a daily event so
    unowned data is not kept forever; no first tenant → skipped, alerted.
    A settings read failure raises (never a stand-in period).
    """
    if await tenants.is_tenant(org):
        return await tenant_settings.load_tenant_settings(org, strict=True)
    first = await tenant_settings.first_tenant_organization_id()
    if first is None:
        _org_event(
            "retention.organization_skipped",
            org,
            "organization is not a CCP tenant and no first tenant is set; "
            "its recordings are not swept",
        )
        return None
    _org_event(
        "retention.non_tenant_organization",
        org,
        f"organization is not a CCP tenant; swept on the first tenant's "
        f"({first}) retention",
    )
    return await tenant_settings.load_tenant_settings(first, strict=True)


async def _enforce_organization(org: int) -> None:
    settings = await retention_settings(org)
    if settings is None:
        return
    await _sweep(
        org,
        "audio",
        settings.audio_retention_days(),
        db_client.get_expired_audio_runs,
        _audio_keys,
        db_client.clear_audio_artifacts,
    )

    setting = settings.transcript_retention()
    if setting is None:
        # preflight enforces the first tenant's env; at runtime dograh keeps
        # running (C4) and only this tenant's transcripts wait
        _org_event(
            "retention.transcript_setting_missing",
            org,
            "transcript retention unset or invalid (CCP_RETENTION / "
            "RECORD_TRANSCRIPT_RETENTION_DAYS); transcript retention skipped",
        )
        return
    if setting == tenant_settings.NEVER:
        return
    await _sweep(
        org,
        "transcript",
        setting,
        db_client.get_expired_transcript_runs,
        _transcript_keys,
        db_client.clear_transcript_artifacts,
    )


async def enforce_recording_retention(_ctx) -> None:
    for org in await db_client.get_run_organization_ids():
        try:
            await _enforce_organization(org)
        except Exception as e:  # noqa: BLE001 - one tenant never stops the rest
            _org_event(
                "retention.organization_failed",
                org,
                f"retention sweep failed ({type(e).__name__}); retried next run",
            )
