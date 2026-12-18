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
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel

from api.db.models import UserModel
from api.routes.workflow import _publish_validation, _validation_errors_http_exception
from api.services.auth.depends import get_user
from api.services.ccp import admission as adm
from api.services.ccp import tenant_header as th
from api.services.ccp import tenants
from api.services.ccp import versioning as ver

VERSIONS_SECRET_HEADER = "X-Dograh-Ccp-Versions-Secret"
VERSIONS_SECRET_ENV = "CCP_VERSIONS_SECRET"

internal_router = APIRouter(prefix="/internal/ccp-versions", tags=["internal"])
router = APIRouter(prefix="/ccp/workflows", tags=["ccp"])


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
    tenant — or an organization that is no tenant at all (S8) — gets 404, like
    any workflow it does not own. A malformed header stays 400.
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
        if exc.status == status.HTTP_403_FORBIDDEN:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="not found") from None
        raise HTTPException(status_code=exc.status, detail=exc.code) from None
    if organization_id != first:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="not found")
    return organization_id


FirstTenant = Annotated[int, Depends(_first_tenant)]


async def _read_capped(request: Request) -> bytes:
    """The request body, refused with 413 past :data:`ver.IMPORT_MAX_BYTES`
    without reading the rest (S7): a declared length is checked first, a
    chunked body is cut off once the cap is passed."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit():
        if int(declared) > ver.IMPORT_MAX_BYTES:
            raise ver.TooLarge(ver.IMPORT_TOO_LARGE)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > ver.IMPORT_MAX_BYTES:
            raise ver.TooLarge(ver.IMPORT_TOO_LARGE)
    return bytes(body)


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
    definition_id: Annotated[int | None, Query()] = None,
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


class ImportResponse(BaseModel):
    definition_id: int
    version_number: int
    status: Literal["draft"] = "draft"
    discarded_draft_id: int | None
    #: Attached transfer config vs the live tool: field, current, imported
    #: (value summaries). Applied only when the draft is published.
    tool_diff: list[dict[str, str]]
    #: Full-text unified diff of each prompt / spoken text vs the released one.
    prompt_diff: list[dict[str, str]]
    notice: str = ver.IMPORT_NOTICE


@internal_router.post(
    "/workflows/{workflow_id}/import", status_code=status.HTTP_201_CREATED
)
async def import_version(
    workflow_id: int,
    request: Request,
    organization_id: FirstTenant,
    discard_draft: Annotated[bool, Query()] = False,
    expected_draft_id: Annotated[int | None, Query()] = None,
    source: Annotated[Literal["import", "template"], Query()] = "import",
    x_ccp_actor: Annotated[str | None, Header(alias=ver.ACTOR_HEADER)] = None,
) -> ImportResponse:
    """Import an export file (the raw body) as a draft (D5 steps 1–8).

    ``source=template`` is ``workflow-version.sh load-template``: same checks,
    the event says ``load_template``. 413 over the gateway caps; 422 for a
    tampered or foreign file, forbidden keys, unmappable tools, host-bound
    references; 409 when a draft exists and ``discard_draft`` does not name it.
    """
    try:
        document = ver.parse_import(await _read_capped(request))
        result = await ver.import_version(
            workflow_id,
            organization_id,
            ver.cli_actor(x_ccp_actor),
            document,
            discard_draft=discard_draft,
            expected_draft_id=expected_draft_id,
            source=source,
        )
    except ver.VersionError as exc:
        raise _http(exc) from None
    except adm.ValidatorUnavailable:
        raise _unavailable() from None
    return ImportResponse(
        definition_id=result.definition_id,
        version_number=result.version_number,
        discarded_draft_id=result.discarded_draft_id,
        tool_diff=result.tool_diff,
        prompt_diff=result.prompt_diff,
    )


@internal_router.get("/workflows/{workflow_id}/released")
async def released_version(workflow_id: int, organization_id: FirstTenant):
    """Released ``workflow_json`` + tool snapshots + latest event (D9); 404
    when the workflow has no released version (drift invariant 5)."""
    try:
        return await ver.released(workflow_id, organization_id)
    except ver.VersionError as exc:
        raise _http(exc) from None


# ── editor routes (behind the gateway; organization = the caller's) ─────────


class VersionMetaItem(BaseModel):
    definition_id: int
    version_number: int
    status: str
    snapshot_origin: Literal["publish", "rollback", "backfill", "none"]
    snapshot_tool_uuid: str | None
    differing_fields: list[str] | None


class VersionMetaResponse(BaseModel):
    draft_id: int | None
    transfer_tool_uuid: str | None
    transfer_tool_workflow_count: int | None
    versions: list[VersionMetaItem]
    #: G11: publishing the draft also applies a transfer config; field names.
    draft_has_attached_tool_config: bool
    draft_attached_tool_fields: list[str]


@router.get("/{workflow_id}/version-meta")
async def get_version_meta(
    workflow_id: int,
    user: Annotated[UserModel, Depends(get_user)],
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> VersionMetaResponse:
    """Snapshot metadata per version, paged like ``/workflow/{id}/versions``
    (D10): snapshot origin, the current draft, the speech-layer field names
    where a snapshot differs from the live transfer tool, how many
    workflows share that tool, and whether publishing the draft also applies
    an attached transfer config (G11). Names only, never values."""
    try:
        meta = await ver.version_meta(
            workflow_id, user.selected_organization_id, limit=limit, offset=offset
        )
    except ver.VersionError as exc:
        raise _http(exc) from None
    return VersionMetaResponse(
        draft_id=meta.draft_id,
        transfer_tool_uuid=meta.transfer_tool_uuid,
        transfer_tool_workflow_count=meta.transfer_tool_workflow_count,
        versions=[VersionMetaItem(**vars(row)) for row in meta.versions],
        draft_has_attached_tool_config=meta.draft_has_attached_tool_config,
        draft_attached_tool_fields=meta.draft_attached_tool_fields,
    )


class RollbackResponse(BaseModel):
    id: int
    version_number: int
    status: Literal["published"] = "published"
    tools_restored: bool
    #: Why the transfer tool kept its live value (no snapshot, tool replaced).
    tools_not_restored_reason: str | None
    overwritten_tool_fields: list[str]
    discarded_draft_id: int | None


@router.post("/{workflow_id}/versions/{definition_id}/rollback")
async def rollback_version(
    workflow_id: int,
    definition_id: int,
    user: Annotated[UserModel, Depends(get_user)],
    expected_draft_id: Annotated[int | None, Query()] = None,
    discard_draft: Annotated[bool, Query()] = False,
    x_ccp_actor: Annotated[str | None, Header(alias=ver.ACTOR_HEADER)] = None,
) -> RollbackResponse:
    """Publish a new version with an earlier published version's graph (D3).

    Settings stay the released version's; the managed transfer tool returns to
    the target's snapshot when that tool is still the organization's single
    active one (``tools_restored``). A draft is discarded only with
    ``discard_draft=true`` and its id in ``expected_draft_id``.
    """
    try:
        result = await ver.rollback(
            workflow_id,
            definition_id,
            user.selected_organization_id,
            ver.editor_actor(x_ccp_actor),
            _publish_validation,
            discard_draft=discard_draft,
            expected_draft_id=expected_draft_id,
        )
    except ver.PublishValidationFailed as exc:
        raise _validation_errors_http_exception(exc.errors) from None
    except ver.VersionError as exc:
        raise _http(exc) from None
    except adm.ValidatorUnavailable:
        raise _unavailable() from None
    return RollbackResponse(
        id=result.id,
        version_number=result.version_number,
        tools_restored=result.tools_restored,
        tools_not_restored_reason=result.tools_reason,
        overwritten_tool_fields=result.overwritten_tool_fields,
        discarded_draft_id=result.discarded_draft_id,
    )


@router.post("/{workflow_id}/draft/discard", status_code=status.HTTP_204_NO_CONTENT)
async def discard_draft(
    workflow_id: int,
    user: Annotated[UserModel, Depends(get_user)],
    expected_draft_id: Annotated[int, Query()],
    x_ccp_actor: Annotated[str | None, Header(alias=ver.ACTOR_HEADER)] = None,
) -> Response:
    """Mark the draft ``discarded`` (never deleted: a text-chat run may point
    at it), drop its attached tool config, restore the workflows table's three
    columns to the released version (D4). 404 without a draft; 409 when the
    draft is not ``expected_draft_id``. Irreversible."""
    try:
        await ver.discard_draft(
            workflow_id,
            user.selected_organization_id,
            ver.editor_actor(x_ccp_actor),
            expected_draft_id,
        )
    except ver.VersionError as exc:
        raise _http(exc) from None
    except adm.ValidatorUnavailable:
        raise _unavailable() from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)
