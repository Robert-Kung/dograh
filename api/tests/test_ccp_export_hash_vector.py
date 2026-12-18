"""g2-single-source-console G7: the export hash rule as a fixed vector.

The parent repo's ``workflow_version.py`` (canonical_bytes) asserts the same
document and the same digest, so the two implementations of design D5's hash
rule cannot drift apart while each test only checks itself.
"""

from __future__ import annotations

import json

from api.services.ccp import versioning as ver

VECTOR = json.loads(
    '{"format": "ccp-workflow-export/1", "sha256": "ignored", '
    '"workflow_name": "接待 reception", "workflow_json": {"nodes": [{"id": "n1", '
    '"data": {"prompt": "您好，歡迎來電。\\n請問有什麼需要協助？", "n": 2.5, '
    '"flag": true, "none": null, "list": [3, 1, 2]}}], "edges": []}, '
    '"tool_refs": {"b": {"category": "transfer"}, "a": {"category": "end_call"}}}'
)
DIGEST = "9be4004e53c1b171e710db4253a96679626c2e9940bef10c54510afaea503c95"


def test_export_hash_of_the_shared_vector():
    assert ver.export_sha256(VECTOR) == DIGEST


def test_the_sha256_field_is_outside_the_hash():
    assert ver.export_sha256({**VECTOR, "sha256": "anything else"}) == DIGEST
