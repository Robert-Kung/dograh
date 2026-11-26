"""``CCP_`` keys have one writer (mt-s1-tenant-settings 3.6, AC4).

tenant-settings〈設定寫入路徑限實施方〉: no route, task or service other than
``api/services/ccp/tenant_settings.py`` writes a ``CCP_`` key. Two layers:

1. AST scan of ``api/``: a call to ``upsert_configuration`` /
   ``delete_configuration`` whose key argument is a ``CCP_`` literal or a
   ``tenant_settings`` key constant is only allowed in that module.
2. Run time (R31): the shared client refuses ``CCP_`` keys outright, so a
   caller the scan cannot see (computed key) still cannot write one.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from api.db.organization_configuration_client import OrganizationConfigurationClient
from api.services.ccp import tenant_settings as ts

API_ROOT = Path(__file__).resolve().parents[1]
ALLOWED = API_ROOT / "services" / "ccp" / "tenant_settings.py"
WRITERS = {"upsert_configuration", "delete_configuration"}
KEY_CONSTANTS = {
    "TRANSFER",
    "CONSENT",
    "RETENTION",
    "FALLBACK",
    "OVERFLOW",
    "SYSTEM_NAME",
    "KEYS",
}


def _key_arg(call: ast.Call) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == "key":
            return kw.value
    # (organization_id, key, ...) — positional second argument
    return call.args[1] if len(call.args) > 1 else None


def _is_ccp_key(node: ast.AST | None) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.startswith(ts.PREFIX)
    if isinstance(node, ast.JoinedStr):
        first = node.values[0] if node.values else None
        return isinstance(first, ast.Constant) and str(first.value).startswith(
            ts.PREFIX
        )
    # tenant_settings.TRANSFER / ts.KEYS[i] / from-imported constants
    if isinstance(node, ast.Subscript):
        return _is_ccp_key(node.value)
    if isinstance(node, ast.Attribute):
        return node.attr in KEY_CONSTANTS
    if isinstance(node, ast.Name):
        return node.id in KEY_CONSTANTS
    return False


def violations(root: Path) -> list[str]:
    found = []
    for path in sorted(root.rglob("*.py")):
        if "tests" in path.relative_to(root).parts or path == ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, (ast.Attribute, ast.Name))
                and (getattr(node.func, "attr", None) or getattr(node.func, "id", None))
                in WRITERS
                and _is_ccp_key(_key_arg(node))
            ):
                found.append(f"{path.relative_to(root)}:{node.lineno}")
    return found


def test_only_tenant_settings_writes_ccp_keys():
    assert violations(API_ROOT) == []


def test_scan_catches_a_planted_writer(tmp_path):
    """The red run of 3.6, kept as a test: a planted violation is caught."""
    (tmp_path / "routes").mkdir()
    (tmp_path / "routes" / "rogue.py").write_text(
        "from api.services.ccp import tenant_settings as ts\n"
        "async def f(c, org):\n"
        "    await c.upsert_configuration(org, 'CCP_TRANSFER_CONFIG', {})\n"
        "    await c.delete_configuration(organization_id=org, key=ts.FALLBACK)\n"
        "    await c.upsert_configuration(org, 'LANGFUSE_CREDENTIALS', {})\n",
        encoding="utf-8",
    )
    assert violations(tmp_path) == ["routes/rogue.py:3", "routes/rogue.py:4"]


async def test_client_refuses_ccp_keys():
    client = OrganizationConfigurationClient.__new__(OrganizationConfigurationClient)
    with pytest.raises(ValueError, match="tenant_settings"):
        await client.upsert_configuration(1, ts.TRANSFER, {})
    with pytest.raises(ValueError, match="tenant_settings"):
        await client.delete_configuration(1, "CCP_ANYTHING")


async def test_client_still_writes_other_keys(db_session, async_session):
    from api.db.models import OrganizationModel

    org = OrganizationModel(provider_id="single_writer_org")
    async_session.add(org)
    await async_session.flush()
    row = await db_session.upsert_configuration(
        org.id, "LANGFUSE_CREDENTIALS", {"k": 1}
    )
    assert row.value == {"k": 1}
    assert await db_session.delete_configuration(org.id, "LANGFUSE_CREDENTIALS") is True


async def test_tenant_settings_private_writer_can_write(db_session, async_session):
    from api.db.models import OrganizationModel

    org = OrganizationModel(provider_id="single_writer_ts")
    async_session.add(org)
    await async_session.flush()
    await ts._write_row(org.id, ts.SYSTEM_NAME, {"name": "x"})
    assert await ts._delete_row(org.id, ts.SYSTEM_NAME) is True
