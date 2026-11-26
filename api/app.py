"""Set up logging before importing anything else"""

import sentry_sdk

from api.constants import (
    CORS_ALLOWED_ORIGINS,
    DEPLOYMENT_MODE,
    ENABLE_TELEMETRY,
    SENTRY_DSN,
)
from api.logging_config import ENVIRONMENT, setup_logging

# Set up logging and get the listener for cleanup
setup_logging()


if SENTRY_DSN and (
    DEPLOYMENT_MODE != "oss" or (DEPLOYMENT_MODE == "oss" and ENABLE_TELEMETRY)
):
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        send_default_pii=True,
        environment=ENVIRONMENT,
    )
    print(f"Sentry initialized in environment: {ENVIRONMENT}")


from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from api.constants import REDIS_URL
from api.mcp_server import mcp
from api.routes.main import router as main_router
from api.services.pipecat.tracing_config import (
    handle_langfuse_sync,
    load_all_org_langfuse_credentials,
)
from api.services.worker_sync.manager import (
    WorkerSyncManager,
    set_worker_sync_manager,
)
from api.services.worker_sync.protocol import WorkerSyncEventType
from api.tasks.arq import get_arq_redis

API_PREFIX = "/api/v1"

mcp_app = mcp.http_app(path="/", stateless_http=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp_app.lifespan(app):
        # warmup arq pool
        await get_arq_redis()

        # Pre-register all org-specific Langfuse exporters so they're ready
        # before any pipeline runs, without per-call DB lookups.
        await load_all_org_langfuse_credentials()

        # Start cross-worker sync manager so config changes propagate to all workers
        sync_manager = WorkerSyncManager(REDIS_URL)
        sync_manager.register(
            WorkerSyncEventType.LANGFUSE_CREDENTIALS, handle_langfuse_sync
        )
        await sync_manager.start()
        set_worker_sync_manager(sync_manager)

        # Loud config-load check of every org's ticket MCP server (S-L4):
        # a broken/missing-tool server must surface now, not on the first
        # transfer. Background task — startup never waits on remote probes.
        from api.services.tickets.startup_check import schedule_startup_check

        schedule_startup_check()

        # kb-service 3.3b/3.5: the restricted kb MCP tool (count, fixed
        # definition, credential shape, tools/list). Probe only, never blocks.
        from api.services.kb_tool.startup_check import (
            schedule_startup_check as schedule_kb_startup_check,
        )

        schedule_kb_startup_check()

        # Fail loudly on malformed safetynet config (S-L3-SAFETYNET, C6): the
        # dispatch face has no call-time validation hook.
        from api.services.pipecat.livekit_safetynet import validate_safetynet_config

        validate_safetynet_config()

        # S-L9-SCALE: capacity gate limits and overflow target must be sane at
        # boot — the overflow path has no call-time validation hook either.
        from api.services.pipecat.capacity_gate import validate_capacity_config

        validate_capacity_config()

        # answer-before-refer D4: load the two L-0 prompts for the answering
        # participant. Never blocks boot — a failure disables answering (the
        # engine-free exits fall back to a bare room delete) and pages.
        from api.services.pipecat.livekit_answer import validate_answer_assets

        validate_answer_assets()

        # W3a: the transfer gate's six deployment-layer values now come from
        # the environment, so "were they supplied, and are they usable" has to
        # be answered here — the write-time required-key rule that used to
        # answer it no longer sees these fields, and the deployment preflight
        # is a one-shot with documented bypasses.
        #
        # **This raises and blocks boot** (W3a §5.2; the migration's warning
        # mode is over, and the transitional database fallback is gone with
        # it). A refusal to start is the loud end of the trade: the quiet end
        # is `queue_is_healthy` returning True on a missing URL — the health
        # gate silently absent while every caller asking for a human is
        # REFERed into a queue that may be dead.
        #
        # A *missing bind mount* does not block boot; the validator keeps that
        # class separate and logs it as unverified (see its docstring).
        from api.services.pipecat.transfer_call_config import validate_transfer_config

        validate_transfer_config()

        # S-L7-OBS: say once whether call alerting is active.
        from api.services.observability.alerts import log_alert_startup_status

        log_alert_startup_status()

        # S-L8-RECORD: recording retention config must be sane at boot.
        from api.services.pipecat.livekit_consent import validate_recording_config

        validate_recording_config()

        # mt-s1-tenant-settings D4/D6: scan stored per-tenant settings (alerts
        # only — one tenant's row MUST NOT block boot) and keep the CCP tenant
        # count in memory for calls whose organization cannot be resolved.
        from api.services.ccp.tenant_settings import (
            scan_tenant_rows,
            start_tenant_count_refresher,
        )

        await scan_tenant_rows()
        tenant_counter = start_tenant_count_refresher()

        # livekit-event-wiring: hand callers left in an agent-less cs- room by
        # a lost dispatch webhook to the safetynet (startup + every 30 s).
        from api.services.pipecat.livekit_safetynet import start_reconciler

        reconciler = start_reconciler()

        yield  # Run app

        if reconciler is not None:
            reconciler.cancel()
        tenant_counter.cancel()

        # Shutdown sequence - this runs when FastAPI is shutting down
        logger.info("Starting graceful shutdown...")
        await sync_manager.stop()


app = FastAPI(
    title="Dograh API",
    description="API for the Dograh app",
    version="1.0.0",
    openapi_url=f"{API_PREFIX}/openapi.json",
    lifespan=lifespan,
    servers=[
        {"url": "https://app.dograh.com", "description": "Production"},
        {"url": "http://localhost:8000", "description": "Local development"},
    ],
)


# Configure CORS.
# OSS is typically deployed with UI and API behind a single reverse proxy
# (same-origin, so CORS does not apply). Keep it permissive without
# credentials — wildcard + credentials is rejected by browsers and unsafe.
# SaaS deployments must set CORS_ALLOWED_ORIGINS to an explicit allowlist.
if DEPLOYMENT_MODE == "oss":
    cors_origins: list[str] = ["*"]
    cors_allow_credentials = False
else:
    if not CORS_ALLOWED_ORIGINS:
        raise RuntimeError(
            "CORS_ALLOWED_ORIGINS must be set to an explicit origin allowlist "
            "when DEPLOYMENT_MODE != 'oss'"
        )
    if "*" in CORS_ALLOWED_ORIGINS:
        raise RuntimeError(
            "CORS_ALLOWED_ORIGINS cannot contain '*' with credentialed requests"
        )
    cors_origins = CORS_ALLOWED_ORIGINS
    cors_allow_credentials = True

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=cors_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _add_public_embed_cors_middleware() -> None:
    from api.routes.public_embed import PublicEmbedCORSMiddleware

    app.add_middleware(PublicEmbedCORSMiddleware, api_prefix=API_PREFIX)


_add_public_embed_cors_middleware()

api_router = APIRouter()

# include subrouters here
api_router.include_router(main_router)

# main router with api prefix
app.include_router(api_router, prefix=API_PREFIX)

# Mount the MCP server — agents reach it at /api/v1/mcp over Streamable HTTP,
# authenticating with the same X-API-Key header used by the REST API.
# Mounted under /api/v1 so existing reverse-proxy rules (nginx etc.) route it
# without any extra configuration.
app.mount(f"{API_PREFIX}/mcp", mcp_app)
