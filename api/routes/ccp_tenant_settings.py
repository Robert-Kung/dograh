"""Internal per-tenant settings endpoint (mt-s1-tenant-settings, design D5).

Service-to-service only: queue's implementer settings API calls it with a
dedicated secret (not the devops or call-records secret); the editor gateway
denies ``/api/v1/internal/*``. The target tenant is the path parameter
(foundation D7 path form, same meaning as ``X-CCP-Organization-Id``). Thin
wrapper — key table, resolution, validation and the only ``CCP_`` writer live
in ``api.services.ccp.tenant_settings``.
"""

import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, status
from loguru import logger

from api.services.ccp import tenant_header as th
from api.services.ccp import tenant_settings as ts

router = APIRouter(prefix="/internal/ccp/tenants", tags=["internal"])

TENANT_SETTINGS_SECRET_HEADER = "X-Dograh-Tenant-Settings-Secret"


def _require_secret(
    provided: Annotated[str | None, Header(alias=TENANT_SETTINGS_SECRET_HEADER)] = None,
) -> None:
    # Read at call time (tests patch it); runs before path/body validation.
    from api import constants

    configured = constants.DOGRAH_TENANT_SETTINGS_SECRET
    if not configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant settings secret is not configured",
        )
    if not provided or not secrets.compare_digest(
        provided.encode("utf-8"), configured.encode("utf-8")
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


async def _tenant_organization(
    organization_id: str,
    _: Annotated[None, Depends(_require_secret)],
) -> int:
    # After the secret, before any read or write.
    try:
        return await th.resolve_tenant_organization(organization_id)
    except th.TenantHeaderError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None


TenantOrganization = Annotated[int, Depends(_tenant_organization)]


def _known_key(key: str) -> str:
    if key not in ts.KEYS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="unknown_key"
        )
    return key


@router.get("/{organization_id}/settings")
async def get_tenant_settings(organization: TenantOrganization) -> dict:
    return await ts.settings_view(organization)


@router.put("/{organization_id}/settings/{key}")
async def put_tenant_setting(
    organization: TenantOrganization,
    key: str,
    value: Annotated[Any, Body()],
) -> dict:
    _known_key(key)
    try:
        await ts.put_setting(organization, key, value)
    except ts.SettingInvalid as exc:
        # Field names only — never the submitted value.
        logger.info(
            f"tenant setting rejected: org={organization} key={key} fields={exc.fields}"
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid", "fields": exc.fields},
        ) from None
    return {"ok": True}


@router.delete("/{organization_id}/settings/{key}")
async def delete_tenant_setting(organization: TenantOrganization, key: str) -> dict:
    _known_key(key)
    deleted = await ts.delete_setting(organization, key)
    return {"ok": True, "deleted": deleted}
