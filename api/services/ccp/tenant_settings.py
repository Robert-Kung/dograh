"""Per-tenant settings (mt-s1-tenant-settings, capability ``tenant-settings``).

Six ``CCP_`` keys in ``organization_configurations``, one JSON object each,
written and resolved **as a whole group** (design D1). Resolution order per key
(D2): the tenant's own row → the first tenant's env defaults → absent. Other
tenants never inherit env: env is the first tenant's default, not a platform
default — inheriting it hands a second tenant's callers to the first tenant's
human queue.

This module is the **only writer** of ``CCP_`` keys (task 3.6): the upstream
``OrganizationConfigurationClient`` refuses them, and a scan test pins that no
other module calls a writer with one.

Write-time and boot-time checks share one implementation with the env
validators (``_check_transfer_values``, ``destination_problem``); messages
leaving this module name fields only, never values.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from api.db import db_client
from api.db.models import OrganizationConfigurationModel
from api.services.ccp import tenants

TRANSFER = "CCP_TRANSFER_CONFIG"
CONSENT = "CCP_RECORDING_CONSENT"
RETENTION = "CCP_RETENTION"
FALLBACK = "CCP_SAFETYNET_FALLBACK_QUEUE"
OVERFLOW = "CCP_OVERFLOW_TRANSFER_TO"
SYSTEM_NAME = "CCP_SYSTEM_NAME"

#: The key table (tenant-settings〈每租戶設定鍵表〉) — exactly these six.
KEYS: tuple[str, ...] = (TRANSFER, CONSENT, RETENTION, FALLBACK, OVERFLOW, SYSTEM_NAME)
PREFIX = "CCP_"

SOURCE_TENANT = "tenant"
SOURCE_ENV = "env_default"
SOURCE_ABSENT = "absent"

_TRANSFER_FIELDS = (
    "destination",
    "alternateDestination",
    "queueHealthUrl",
    "queueHealthToken",
    "queueHealthTimeoutSeconds",
    "queueHealthCacheTtlSeconds",
)
_TRANSFER_STRING_FIELDS = frozenset(_TRANSFER_FIELDS[:4])
_TRANSFER_NUMERIC_FIELDS = frozenset(_TRANSFER_FIELDS[4:])
TOKEN_FIELD = "queueHealthToken"

#: Upper bounds of free-text values (small decision, recorded in tasks 2.5).
CONSENT_TEXT_MAX_CODE_POINTS = 1000
CONSENT_VERSION_MAX_CODE_POINTS = 64
#: Same code-point cap as queue's ``SYSTEM_NAME_MAX_CODE_POINTS``; the full
#: brand-name rule (graphemes, rejected categories) runs in queue (D2/D11).
SYSTEM_NAME_MAX_CODE_POINTS = 128
NEVER = "never"
#: Audio retention when ``CCP_RETENTION`` is absent (same as the env default).
DEFAULT_AUDIO_RETENTION_DAYS = 180

#: Tenant-count refresh interval (design D6 ②).
TENANT_COUNT_REFRESH_SECONDS = 60


# ── snapshot ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Setting:
    value: Mapping[str, Any] | None
    source: str


def _frozen(groups: dict[str, Setting]) -> Mapping[str, Setting]:
    return MappingProxyType({key: groups.get(key, _ABSENT) for key in KEYS})


_ABSENT = Setting(None, SOURCE_ABSENT)


@dataclass(frozen=True)
class TenantSettings:
    """One call's immutable view of a tenant's six settings (design D6)."""

    organization_id: int | None
    groups: Mapping[str, Setting] = field(default_factory=lambda: _frozen({}))

    def get(self, key: str) -> Setting:
        return self.groups[key]

    def transfer_platform_layer(self) -> dict:
        """The platform layer handed to the transfer merge point (design D3);
        ``{}`` when the tenant has none — every deployment key then absent."""
        return dict(self.groups[TRANSFER].value or {})

    def fallback_queue(self) -> str | None:
        value = self.groups[FALLBACK].value
        return value["destination"] if value else None

    def consent_notice(self) -> tuple[str, str] | None:
        """``(text, script_version)`` of the recording notice, or None when
        the tenant has none — no notice, no recording (fail-safe)."""
        value = self.groups[CONSENT].value
        return (value["text"], value["script_version"]) if value else None

    def audio_retention_days(self) -> int:
        """Audio retention; the code default (180) when the group is absent
        (tenant-settings〈設定值的解析優先序〉)."""
        value = self.groups[RETENTION].value
        return value["audio_days"] if value else DEFAULT_AUDIO_RETENTION_DAYS

    def transcript_retention(self) -> int | str | None:
        """Days, ``"never"``, or None when absent (the sweep skips it)."""
        value = self.groups[RETENTION].value
        return value["transcript_days"] if value else None

    def overflow_transfer_to(self) -> str | None:
        """Explicit overflow target, else this tenant's fallback queue — the
        rule of ``capacity_gate.env_overflow_transfer_to``, scoped to one tenant."""
        value = self.groups[OVERFLOW].value
        return value["destination"] if value else self.fallback_queue()


def empty_settings(organization_id: int | None) -> TenantSettings:
    return TenantSettings(organization_id, _frozen({}))


def env_settings(organization_id: int | None) -> TenantSettings:
    """The first tenant's env defaults, read through today's env readers so
    the values are identical to the pre-change behaviour (AC1). ``CCP_SYSTEM_NAME``
    is never filled here: its env layer lives in queue (D2)."""
    from api.services.pipecat.livekit_consent import (
        audio_retention_days,
        consent_notice_text,
        consent_script_version,
        transcript_retention,
    )
    from api.services.pipecat.livekit_safetynet import env_fallback_queue
    from api.services.pipecat.transfer_call_config import deployment_transfer_config

    groups: dict[str, Setting] = {}
    transfer = deployment_transfer_config()
    if transfer:
        groups[TRANSFER] = Setting(MappingProxyType(transfer), SOURCE_ENV)
    text = consent_notice_text()
    if text is not None:
        groups[CONSENT] = Setting(
            MappingProxyType(
                {"text": text, "script_version": consent_script_version()}
            ),
            SOURCE_ENV,
        )
    groups[RETENTION] = Setting(
        MappingProxyType(
            {
                "audio_days": audio_retention_days(),
                "transcript_days": transcript_retention(),
            }
        ),
        SOURCE_ENV,
    )
    queue = env_fallback_queue()
    if queue is not None:
        groups[FALLBACK] = Setting(MappingProxyType({"destination": queue}), SOURCE_ENV)
    # The explicit env value only: the fallback-queue default of
    # ``capacity_gate.env_overflow_transfer_to`` is applied by the accessor.
    overflow = (os.environ.get("CAPACITY_OVERFLOW_TRANSFER_TO") or "").strip()
    if overflow:
        groups[OVERFLOW] = Setting(
            MappingProxyType({"destination": overflow}), SOURCE_ENV
        )
    return TenantSettings(organization_id, _frozen(groups))


# ── events ───────────────────────────────────────────────────────────────


def _event(event: str, message: str, *, organization_id=None, key=None) -> None:
    """Structured log + alert channel; never carries a setting value."""
    fields = {
        "room_name": None,
        "field": key,
        "reason": message
        if organization_id is None
        else f"organization={organization_id} {message}",
    }
    logger.bind(call_event=event, organization_id=organization_id, key=key).error(
        f"{event}: {fields['reason']}"
    )
    try:
        from api.services.observability import alerts

        alerts.notify(event, fields)
    except Exception as exc:  # noqa: BLE001 - alerting MUST NOT affect calls (C4)
        logger.warning(f"tenant settings alert dispatch failed: {exc!r}")


# ── first tenant & tenant-count memory ─────────────────────────────────────


async def first_tenant_organization_id() -> int | None:
    """The first tenant (env-default heir), or None — fail-closed (D2).

    Read on every call (``CCP_FIRST_TENANT_ORGANIZATION_ID``). Unset, or naming
    an organization that is not a CCP tenant → nobody inherits env, alert;
    never blocks anything. A DB failure while checking trusts the env value:
    the caller is about to fall back to the env snapshot anyway (D6).
    """
    org = tenants.first_tenant_organization_id()
    if org is None:
        _event(
            "tenant_settings.first_tenant_unset",
            f"{tenants.FIRST_TENANT_ENV} is not set; no tenant inherits the env "
            "defaults",
        )
        return None
    try:
        if not await tenants.is_tenant(org):
            _event(
                "tenant_settings.first_tenant_unset",
                f"{tenants.FIRST_TENANT_ENV} names an organization that is not a "
                "CCP tenant; no tenant inherits the env defaults",
                organization_id=org,
            )
            return None
    except Exception as exc:  # noqa: BLE001 - DB down: env value stands (D6)
        logger.warning(f"first tenant check failed, trusting env: {exc!r}")
    return org


_tenant_count: int | None = None


def known_tenant_count() -> int | None:
    """Last successfully read ``ccp_tenants`` row count (suspended included);
    None when no read has succeeded in this process."""
    return _tenant_count


async def refresh_tenant_count() -> None:
    global _tenant_count
    try:
        _tenant_count = await tenants.count_tenants()
    except Exception as exc:  # noqa: BLE001 - keep the last good value
        logger.warning(f"tenant count refresh failed: {exc!r}")


async def _tenant_count_loop() -> None:
    while True:
        await refresh_tenant_count()
        await asyncio.sleep(TENANT_COUNT_REFRESH_SECONDS)


def start_tenant_count_refresher() -> asyncio.Task:
    """Boot + every 60 s (D6 ②). The caller cancels it on shutdown."""
    return asyncio.create_task(_tenant_count_loop(), name="ccp-tenant-count")


# ── resolution ───────────────────────────────────────────────────────────


async def _tenant_rows(organization_id: int) -> dict[str, Any]:
    """One query: every ``CCP_`` row of the organization."""
    model = OrganizationConfigurationModel
    async with db_client.async_session() as session:
        result = await session.execute(
            select(model.key, model.value).where(
                model.organization_id == organization_id,
                model.key.like("CCP\\_%", escape="\\"),
            )
        )
        return {key: value for key, value in result.all()}


def _read_time_value(organization_id: int, key: str, value: Any) -> Setting:
    """Re-validate a stored row (it may predate today's rules or bypass the API).

    Same degrade as call-time revalidation, never aborting the call: a group
    that fails becomes absent, except ``CCP_TRANSFER_CONFIG`` whose per-field
    degrade is the transfer merge point's job (call-time revalidation) — only a broken
    existence rule (destination without health keys) strips the destinations
    here, so the health gate cannot fail open.
    """
    problems = check_group(key, value)
    if not problems:
        return Setting(MappingProxyType(dict(value)), SOURCE_TENANT)
    _event(
        "tenant_settings.invalid",
        f"stored {key} fails validation (fields: {', '.join(problems)})",
        organization_id=organization_id,
        key=key,
    )
    if key == TRANSFER and isinstance(value, Mapping):
        kept = {k: v for k, v in value.items() if k in _TRANSFER_FIELDS}
        if _existence_problems(kept):
            kept.pop("destination", None)
            kept.pop("alternateDestination", None)
        return Setting(MappingProxyType(kept), SOURCE_TENANT)
    return _ABSENT


async def load_tenant_settings(
    organization_id: int, *, strict: bool = False
) -> TenantSettings:
    """The call's snapshot for ``organization_id`` (D2, D6).

    Load failure (DB unavailable) never raises (C4): the first tenant gets the
    env snapshot — dispatch_error safetynet still REFERs to a human, as before
    this change — and any other tenant an empty snapshot. Both alert.
    ``strict`` re-raises instead: the retention sweep must not delete on a
    stand-in period (an empty snapshot reads as the 180-day code default).
    """
    try:
        rows = await _tenant_rows(organization_id)
        first = await first_tenant_organization_id()
    except Exception as exc:  # noqa: BLE001 - C4: settings never abort a call
        if strict:
            raise
        is_first = organization_id == tenants.first_tenant_organization_id()
        _event(
            "tenant_settings.load_failed",
            "settings could not be loaded; using "
            + ("env defaults" if is_first else "no settings")
            + f" ({type(exc).__name__})",
            organization_id=organization_id,
        )
        if is_first:
            return env_settings(organization_id)
        return empty_settings(organization_id)

    base = env_settings(organization_id) if organization_id == first else None
    groups: dict[str, Setting] = {}
    for key in KEYS:
        if key in rows:
            groups[key] = _read_time_value(organization_id, key, rows[key])
        elif base is not None:
            groups[key] = base.get(key)
    return TenantSettings(organization_id, _frozen(groups))


async def load_unattributed_settings() -> TenantSettings:
    """A call with no number row or no DID (``ResolvedDid`` is None): the first
    tenant's settings, as today (D7). No first tenant → empty snapshot; a
    suspended first tenant → empty snapshot too (the call is not that
    tenant's, so it ends with the end prompt rather than the "suspended" one).
    A failed status lookup counts as active (D8)."""
    first_env = tenants.first_tenant_organization_id()
    if first_env is None:
        await first_tenant_organization_id()  # alerts
        return empty_settings(None)
    try:
        tenant = await tenants.get_tenant(first_env)
    except Exception as exc:  # noqa: BLE001 - status unknown counts as active
        logger.warning(f"first tenant status lookup failed: {exc!r}")
        tenant = None
    if tenant is not None and tenant.status == tenants.SUSPENDED:
        return empty_settings(first_env)
    return await load_tenant_settings(first_env)


async def settings_for_resolved(resolved) -> TenantSettings:
    """Dispatch-face snapshot (D7): the number row's organization whenever a
    row matched — mapped or not, so an unmapped number of another tenant
    never inherits env — and the first tenant only when ``resolved`` is None."""
    if resolved is None:
        return await load_unattributed_settings()
    return await load_tenant_settings(resolved.organization_id)


async def snapshot_for_unresolved(known_org: int | None) -> TenantSettings | None:
    """Settings when re-resolving the DID itself failed (D6, order fixed):

    ① the organization this process already knows for the call (``ResolvedDid``
    or the engine's snapshot) → its load rule; ② else the tenant-count memory
    is exactly 1 → env snapshot (single-tenant deployments keep REFERing to a
    human); ③ else None — the caller plays the closing prompt and BYEs.
    """
    if known_org is not None:
        _event(
            "tenant_settings.unresolved",
            "DID could not be resolved; using the organization already known "
            "for this call",
            organization_id=known_org,
        )
        return await load_tenant_settings(known_org)
    if _tenant_count == 1:
        _event(
            "tenant_settings.unresolved",
            "call organization unknown; single-tenant deployment, using env defaults",
        )
        return env_settings(tenants.first_tenant_organization_id())
    _event(
        "tenant_settings.unresolved",
        "call organization unknown and tenant count is "
        + ("unknown" if _tenant_count is None else str(_tenant_count))
        + "; no settings apply",
    )
    return None


# ── validation (write time, read time, boot scan) ──────────────────────────


class UnknownSettingKey(ValueError):
    """The key is not in the key table."""


class SettingInvalid(ValueError):
    """Validation failed; ``fields`` names the offending fields (no values)."""

    def __init__(self, key: str, fields: list[str]):
        self.key = key
        self.fields = sorted(set(fields))
        super().__init__(f"{key} invalid: {', '.join(self.fields)}")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonblank_str(value: Any, max_code_points: int) -> bool:
    return (
        isinstance(value, str) and bool(value.strip()) and len(value) <= max_code_points
    )


def _existence_problems(value: Mapping) -> list[str]:
    """A destination needs both health keys, or ``queue_is_healthy`` fails open."""
    if "destination" not in value:
        return []
    return [f for f in ("queueHealthUrl", TOKEN_FIELD) if f not in value]


def _transfer_problems(value: Mapping) -> list[str]:
    from api.services.pipecat.transfer_call_config import _check_transfer_values

    problems = [k for k in value if k not in _TRANSFER_FIELDS]
    supplied: dict[str, Any] = {}
    for key in _TRANSFER_FIELDS:
        if key not in value:
            continue
        item = value[key]
        if key in _TRANSFER_STRING_FIELDS:
            if not isinstance(item, str) or not item.strip():
                problems.append(key)
                continue
            supplied[key] = item.strip()
        else:
            if not _is_number(item):
                problems.append(key)
                continue
            supplied[key] = float(item)
    problems.extend(_existence_problems(value))
    checked, unchecked = _check_transfer_values(supplied)
    problems.extend(key for key, _message in checked)
    problems.extend(key for key, _message in unchecked)
    return problems


def _destination_group_problems(value: Mapping) -> list[str]:
    from api.services.pipecat.capacity_gate import destination_problem

    problems = [k for k in value if k != "destination"]
    destination = value.get("destination")
    if not isinstance(destination, str) or not destination.strip():
        return problems + ["destination"]
    if destination_problem(destination.strip()) is not None:
        problems.append("destination")
    return problems


def _consent_problems(value: Mapping, current: Mapping | None) -> list[str]:
    problems = [k for k in value if k not in ("text", "script_version")]
    text = value.get("text")
    version = value.get("script_version")
    if not _nonblank_str(text, CONSENT_TEXT_MAX_CODE_POINTS):
        problems.append("text")
    if not _nonblank_str(version, CONSENT_VERSION_MAX_CODE_POINTS):
        problems.append("script_version")
    elif (
        current is not None
        and isinstance(text, str)
        and text.strip() != (current.get("text") or "").strip()
        and version == current.get("script_version")
    ):
        # The consent record proves which notice was read by its version.
        problems.append("script_version")
    return problems


def _retention_problems(value: Mapping) -> list[str]:
    problems = [k for k in value if k not in ("audio_days", "transcript_days")]
    if not _is_positive_int(value.get("audio_days")):
        problems.append("audio_days")
    transcript = value.get("transcript_days")
    if not (_is_positive_int(transcript) or transcript == NEVER):
        problems.append("transcript_days")
    return problems


def _system_name_problems(value: Mapping) -> list[str]:
    problems = [k for k in value if k != "name"]
    name = value.get("name")
    if not isinstance(name, str) or len(name) > SYSTEM_NAME_MAX_CODE_POINTS:
        problems.append("name")
    return problems


def check_group(key: str, value: Any, current: Mapping | None = None) -> list[str]:
    """Field names that fail ``key``'s validator (empty == valid).

    ``current`` is the group's present effective value, used only by the
    consent rule "changed text needs a new version".
    """
    if key not in KEYS:
        raise UnknownSettingKey(key)
    if not isinstance(value, Mapping):
        return ["value"]
    if key == TRANSFER:
        return _transfer_problems(value)
    if key in (FALLBACK, OVERFLOW):
        return _destination_group_problems(value)
    if key == CONSENT:
        return _consent_problems(value, current)
    if key == RETENTION:
        return _retention_problems(value)
    return _system_name_problems(value)


def validate_group(key: str, value: Any, current: Mapping | None = None) -> None:
    """Write-time validation: raise ``UnknownSettingKey``/``SettingInvalid``."""
    problems = check_group(key, value, current)
    if problems:
        raise SettingInvalid(key, problems)


async def scan_tenant_rows() -> int:
    """Boot scan of every stored ``CCP_`` row (D4): invalid rows alert
    ``tenant_settings.invalid`` (organization + key, no value) and **never
    block boot** — one tenant's row must not take the platform off the air.
    Returns the number of invalid rows. A DB failure is logged, not raised."""
    model = OrganizationConfigurationModel
    try:
        async with db_client.async_session() as session:
            result = await session.execute(
                select(model.organization_id, model.key, model.value).where(
                    model.key.like("CCP\\_%", escape="\\")
                )
            )
            rows = result.all()
    except Exception as exc:  # noqa: BLE001 - boot continues (D4)
        logger.warning(f"tenant settings boot scan skipped: {exc!r}")
        return 0
    invalid = 0
    for organization_id, key, value in rows:
        try:
            problems = check_group(key, value)
        except UnknownSettingKey:
            problems = ["key"]
        if problems:
            invalid += 1
            _event(
                "tenant_settings.invalid",
                f"stored {key} fails validation (fields: {', '.join(sorted(set(problems)))})",
                organization_id=organization_id,
                key=key,
            )
    return invalid


# ── write path (the only CCP_ writer) ──────────────────────────────────────


async def _write_row(organization_id: int, key: str, value: Mapping) -> None:
    """Private: the one place a ``CCP_`` row is written (task 3.6)."""
    model = OrganizationConfigurationModel
    now = datetime.now(UTC)
    async with db_client.async_session() as session:
        await session.execute(
            insert(model.__table__)
            .values(
                organization_id=organization_id,
                key=key,
                value=dict(value),
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["organization_id", "key"],
                set_={"value": dict(value), "updated_at": now},
            )
        )
        await session.commit()


async def _delete_row(organization_id: int, key: str) -> bool:
    """Private: the one place a ``CCP_`` row is deleted (task 3.6)."""
    model = OrganizationConfigurationModel
    async with db_client.async_session() as session:
        result = await session.execute(
            delete(model).where(
                model.organization_id == organization_id, model.key == key
            )
        )
        await session.commit()
        return result.rowcount > 0


# ── service API for the internal settings endpoint (tasks 3.1–3.2) ─────────


def _public_value(key: str, value: Mapping | None) -> dict | None:
    """A group as it may leave dograh: the health token never does (only
    ``queueHealthTokenConfigured``)."""
    if value is None:
        return None
    out = dict(value)
    if key == TRANSFER:
        out["queueHealthTokenConfigured"] = bool(out.pop(TOKEN_FIELD, None))
    return out


async def settings_view(organization_id: int) -> dict:
    """Six effective values + sources + read-only tenant status (GET)."""
    snapshot = await load_tenant_settings(organization_id)
    tenant = await tenants.get_tenant(organization_id)
    return {
        "organizationId": organization_id,
        "status": tenant.status if tenant is not None else None,
        "settings": {
            key: {
                "source": snapshot.get(key).source,
                "value": _public_value(key, snapshot.get(key).value),
            }
            for key in KEYS
        },
    }


async def put_setting(organization_id: int, key: str, value: Any) -> None:
    """Validate the whole group and write it (PUT).

    Omitting ``queueHealthToken`` keeps the stored one (write-only secret):
    the merge happens before validation so the existence rule judges the
    value that will actually be stored.
    """
    if key not in KEYS:
        raise UnknownSettingKey(key)
    effective = (await load_tenant_settings(organization_id)).get(key)
    current = effective.value
    if (
        key == TRANSFER
        and isinstance(value, Mapping)
        and TOKEN_FIELD not in value
        and effective.source == SOURCE_TENANT
        and current is not None
        and TOKEN_FIELD in current
    ):
        # Only a token already stored for this tenant is kept. The first
        # tenant's env token is not copied into the database: that would pin
        # a rotatable env secret into a row (and its backups).
        value = {**value, TOKEN_FIELD: current[TOKEN_FIELD]}
    validate_group(key, value, current)
    await _write_row(organization_id, key, value)


async def delete_setting(organization_id: int, key: str) -> bool:
    """Back to the next layer of the resolution order (DELETE)."""
    if key not in KEYS:
        raise UnknownSettingKey(key)
    return await _delete_row(organization_id, key)
