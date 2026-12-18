"""Committed test data for the ccp version lifecycle (g2-single-source-console §2).

The transactional ``db_session`` fixture shares one session and one connection,
so it cannot show row locks, rollback of a whole transaction, or two requests
racing. These helpers write **committed** rows through a real session maker on
the test engine (the ``test_call_fact_lock.py`` pattern) and delete them again.
"""

from __future__ import annotations

import copy
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from sqlalchemy import text

from api.db import db_client

TRANSFER_SPEECH = {
    "messageType": "custom",
    "customMessage": "好的，正在為您轉接真人客服，請稍候。",
    "audioRecordingId": None,
    "timeout": 30,
    "schedule": None,
    "afterHoursAction": "back_to_ai",
    "afterHoursMessage": "目前是非營業時間。",
    "transferFailedMessage": "轉接暫時沒有成功。",
    "transferUnavailableMessage": "真人客服目前無法接聽。",
    "unavailableAnnounceLimit": 2,
}
DEPLOYMENT_NULLS = {
    "destination": None,
    "alternateDestination": None,
    "queueHealthUrl": None,
    "queueHealthToken": None,
    "queueHealthTimeoutSeconds": None,
    "queueHealthCacheTtlSeconds": None,
}
#: Tools-table value after W3a: speech layer plus the six deployment keys, null.
DB_TRANSFER_CONFIG = {**TRANSFER_SPEECH, **DEPLOYMENT_NULLS}

KB_FIXED_CONFIG = {
    "url": "http://kb-mcp:8000/mcp",
    "credential_uuid": None,
    "tools_filter": ["search_knowledge"],
    "timeout_secs": 30,
    "sse_read_timeout_secs": 300,
}


def reception(transfer: str, kb: str | None = None, *, prompt="你是 AI 接待員。"):
    """Stored shape of the delivered reception graph (bare UUIDs)."""
    tools = [transfer] + ([kb] if kb else [])
    data = {
        "name": "Reception",
        "prompt": prompt,
        "is_start": True,
        "greeting_type": "text",
        "greeting": "您好",
        "allow_interrupt": True,
        "add_global_prompt": False,
        "tool_uuids": tools,
    }
    if kb:
        data["mcp_tool_filters"] = {kb: ["search_knowledge"]}
    return {
        "nodes": [
            {
                "id": "reception",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": data,
            },
            {
                "id": "farewell",
                "type": "endCall",
                "position": {"x": 0, "y": 240},
                "data": {
                    "name": "Farewell",
                    "prompt": "道別",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "e",
                "source": "reception",
                "target": "farewell",
                "data": {"label": "End", "condition": "done"},
            }
        ],
        "template_version": "reception@5",
    }


@dataclass
class Org:
    id: int
    user_id: int
    tools: dict[str, str] = field(default_factory=dict)  # label → tool_uuid


class World:
    """Committed organizations, tools and workflows, deleted on :meth:`cleanup`."""

    def __init__(self, maker):
        self.maker = maker
        self.org_ids: list[int] = []
        self.user_ids: list[int] = []

    async def org(self, *, transfer: bool = True, kb: bool = True) -> Org:
        tag = uuid.uuid4().hex[:10]
        from api.db.models import OrganizationModel, UserModel

        async with self.maker() as s:
            org_row = OrganizationModel(provider_id=f"ccp-ver-{tag}")
            s.add(org_row)
            await s.flush()
            user_row = UserModel(
                provider_id=f"ccp-ver-u-{tag}", selected_organization_id=org_row.id
            )
            s.add(user_row)
            await s.commit()
            org_id, user_id = org_row.id, user_row.id
        self.org_ids.append(org_id)
        self.user_ids.append(user_id)
        org = Org(org_id, user_id)
        if transfer:
            org.tools["transfer"] = await self.tool(
                org, "transfer_call", DB_TRANSFER_CONFIG
            )
        if kb:
            org.tools["kb"] = await self.tool(org, "mcp", KB_FIXED_CONFIG, name="kb")
        return org

    async def tenant(self, org: Org, *, status: str = "active") -> None:
        """Make the organization a CCP tenant (internal routes check it)."""
        async with self.maker() as s:
            await s.execute(
                text(
                    "INSERT INTO ccp_tenants (organization_id, display_name, status)"
                    " VALUES (:o, :n, :s)"
                ),
                {"o": org.id, "n": f"t{org.id}", "s": status},
            )
            await s.commit()

    async def tool(
        self,
        org: Org,
        category: str,
        config: dict,
        *,
        name: str | None = None,
        status: str = "active",
    ) -> str:
        tool_uuid = str(uuid.uuid4())
        async with self.maker() as s:
            await s.execute(
                text(
                    "INSERT INTO tools (tool_uuid, organization_id, name, category,"
                    " status, definition, created_by, created_at, updated_at) VALUES"
                    " (:u, :o, :n, CAST(:c AS tool_category), CAST(:s AS tool_status),"
                    " CAST(:d AS json), :by, now(), now())"
                ),
                {
                    "u": tool_uuid,
                    "o": org.id,
                    "n": name or f"t_{category}",
                    "c": category,
                    "s": status,
                    "d": json.dumps(
                        {"schema_version": 1, "type": category, "config": config},
                        ensure_ascii=False,
                    ),
                    "by": org.user_id,
                },
            )
            await s.commit()
        return tool_uuid

    async def workflow(self, org: Org, graph: dict | None = None, name="接待") -> int:
        graph = graph or reception(org.tools["transfer"], org.tools.get("kb"))
        workflow = await db_client.create_workflow(
            name=name,
            workflow_definition=copy.deepcopy(graph),
            user_id=org.user_id,
            organization_id=org.id,
        )
        return workflow.id

    async def draft(self, workflow_id: int, graph: dict, **kwargs) -> int:
        draft = await db_client.save_workflow_draft(
            workflow_id, workflow_definition=copy.deepcopy(graph), **kwargs
        )
        return draft.id

    async def attach(self, definition_id: int, config: dict, source="import") -> None:
        async with self.maker() as s:
            await s.execute(
                text(
                    "INSERT INTO ccp_draft_tool_configs (definition_id, config, source)"
                    " VALUES (:d, CAST(:c AS jsonb), :s)"
                ),
                {
                    "d": definition_id,
                    "c": json.dumps(config, ensure_ascii=False),
                    "s": source,
                },
            )
            await s.commit()

    async def recording(self, org: Org, recording_id: str) -> int:
        """An active recording of the organization; returns its primary key."""
        async with self.maker() as s:
            pk = (
                await s.execute(
                    text(
                        "INSERT INTO workflow_recordings (recording_id,"
                        " organization_id, transcript, storage_key, created_by,"
                        " created_at, is_active) VALUES (:r, :o, '錄音', :k, :by,"
                        " now(), true) RETURNING id"
                    ),
                    {
                        "r": recording_id,
                        "o": org.id,
                        "k": f"recordings/{org.id}/{recording_id}.wav",
                        "by": org.user_id,
                    },
                )
            ).scalar_one()
            await s.commit()
        return pk

    async def document(self, org: Org, document_uuid: str) -> None:
        """An active knowledge-base document of the organization."""
        async with self.maker() as s:
            await s.execute(
                text(
                    "INSERT INTO knowledge_base_documents (document_uuid,"
                    " organization_id, filename, total_chunks, docling_metadata,"
                    " custom_metadata, created_by, created_at, is_active) VALUES"
                    " (:u, :o, 'faq.pdf', 0, '{}', '{}', :by, now(), true)"
                ),
                {"u": document_uuid, "o": org.id, "by": org.user_id},
            )
            await s.commit()

    async def execute(self, sql: str, **params) -> None:
        async with self.maker() as s:
            await s.execute(text(sql), params)
            await s.commit()

    async def rows(self, sql: str, **params) -> list:
        async with self.maker() as s:
            return list((await s.execute(text(sql), params)).all())

    async def one(self, sql: str, **params):
        rows = await self.rows(sql, **params)
        assert len(rows) == 1, rows
        return rows[0]

    async def tool_config(self, tool_uuid: str) -> dict:
        row = await self.one(
            "SELECT definition FROM tools WHERE tool_uuid = :u", u=tool_uuid
        )
        definition = row.definition
        if isinstance(definition, str):
            definition = json.loads(definition)
        return definition["config"]

    async def cleanup(self) -> None:
        if not self.org_ids:
            return
        orgs = list(self.org_ids)
        async with self.maker() as s:
            for sql in (
                (
                    "DELETE FROM workflow_runs WHERE workflow_id IN"
                    " (SELECT id FROM workflows WHERE organization_id = ANY(:o))"
                ),
                (
                    "UPDATE workflows SET released_definition_id = NULL"
                    " WHERE organization_id = ANY(:o)"
                ),
                (
                    "DELETE FROM workflow_definitions WHERE workflow_id IN"
                    " (SELECT id FROM workflows WHERE organization_id = ANY(:o))"
                ),
                "DELETE FROM workflow_recordings WHERE organization_id = ANY(:o)",
                "DELETE FROM knowledge_base_documents WHERE organization_id = ANY(:o)",
                "DELETE FROM workflows WHERE organization_id = ANY(:o)",
                "DELETE FROM tools WHERE organization_id = ANY(:o)",
                "DELETE FROM ccp_tenants WHERE organization_id = ANY(:o)",
            ):
                await s.execute(text(sql), {"o": orgs})
            await s.execute(
                text("DELETE FROM users WHERE id = ANY(:u)"), {"u": self.user_ids}
            )
            await s.execute(
                text("DELETE FROM organizations WHERE id = ANY(:o)"), {"o": orgs}
            )
            await s.commit()


@asynccontextmanager
async def client_for(user_id: int, organization_id: int):
    """httpx client on the app with ``get_user`` overridden; no db patching."""
    from httpx import ASGITransport, AsyncClient

    from api.app import app
    from api.db.models import UserModel
    from api.services.auth.depends import get_user

    user = UserModel(
        id=user_id, provider_id=f"u{user_id}", selected_organization_id=organization_id
    )

    async def _user():
        return user

    previous = app.dependency_overrides.get(get_user)
    app.dependency_overrides[get_user] = _user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as c:
            yield c
    finally:
        if previous:
            app.dependency_overrides[get_user] = previous
        else:
            app.dependency_overrides.pop(get_user, None)
