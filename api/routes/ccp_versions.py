"""ccp workflow version routes (g2-single-source-console D3–D5, D9, D10).

Two routers, thin wrappers over ``api.services.ccp.versioning``:

- ``internal_router`` — ``/api/v1/internal/ccp-versions/…``: deployment tools
  only (``workflow-version.sh``, bootstrap, the drift check). A dedicated
  secret, then the first-tenant organization header; the editor gateway denies
  these paths (design D5〈密鑰〉〈組織範圍〉).
- ``router`` — ``/api/v1/ccp/workflows/…``: editor routes behind the gateway
  (rollback, discard, version-meta), organization = the caller's.
"""

from __future__ import annotations

import os
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status

from api.services.ccp import admission as adm
from api.services.ccp import tenant_header as th
from api.services.ccp import tenants
from api.services.ccp import versioning as ver

VERSIONS_SECRET_HEADER = "X-Dograh-Ccp-Versions-Secret"
VERSIONS_SECRET_ENV = "CCP_VERSIONS_SECRET"

internal_router = APIRouter(prefix="/internal/ccp-versions", tags=["internal"])


def _require_secret(
    provided: Annotated[str | None, Header(alias=VERSIONS_SECRET_HEADER)] = None,
) -> None:
    # Read at call time. Same order as ccp_call_records: unset → 503, then 403.
    configured = os.environ.get(VERSIONS_SECRET_ENV) or None
    if not configured:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ccp versions secret is not configured",
        )
    if not provided or not secrets.compare_digest(
        provided.encode("utf-8"), configured.encode("utf-8")
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Forbidden")


async def _first_tenant(
    _: Annotated[None, Depends(_require_secret)],
    raw: Annotated[str | None, Header(alias=th.ORGANIZATION_HEADER)] = None,
) -> int:
    """The first tenant's organization; the internal routes act on it alone (r2 G8).

    Unset first tenant → 503 (fail-closed; bootstrap reads it as a fresh install,
    r3 H4). The header must name a tenant and equal the first tenant; another
    tenant gets 404, like any workflow it does not own.
    """
    first = tenants.first_tenant_organization_id()
    if first is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="first tenant organization is not configured",
        )
    try:
        organization_id = await th.resolve_tenant_organization(raw)
    except th.TenantHeaderError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None
    if organization_id != first:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="not found")
    return organization_id


FirstTenant = Annotated[int, Depends(_first_tenant)]


def _http(exc: ver.VersionError) -> HTTPException:
    return HTTPException(exc.status, detail=ver.error_detail(exc))


def _unavailable() -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE, detail="shared validator unavailable"
    )


@internal_router.post("/workflows/{workflow_id}/backfill")
async def backfill_snapshot(workflow_id: int, organization_id: FirstTenant):
    try:
        result = await ver.backfill(workflow_id, organization_id)
    except ver.VersionError as exc:
        raise _http(exc) from None
    except adm.ValidatorUnavailable:
        raise _unavailable() from None
    if not result.needed:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return {
        "definition_id": result.definition_id,
        "backfilled": result.tool_uuid is not None,
        "tool_uuid": result.tool_uuid,
        "reason": result.reason,
    }


@internal_router.get("/workflows/{workflow_id}/export")
async def export_version(
    workflow_id: int,
    organization_id: FirstTenant,
    definition_id: int | None = Query(None),
    x_ccp_actor: Annotated[str | None, Header(alias=ver.ACTOR_HEADER)] = None,
):
    try:
        return await ver.export_version(
            workflow_id,
            organization_id,
            ver.cli_actor(x_ccp_actor),
            definition_id=definition_id,
        )
    except ver.VersionError as exc:
        raise _http(exc) from None
    except adm.ValidatorUnavailable:
        raise _unavailable() from None
