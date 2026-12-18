// customer-center-platform fork（母 repo g2-single-source-console task 3.2）：版本面板的
// 「回退到此版」「捨棄草稿」只對已確認的實施方呈現；主管、載入中、角色訊號不可得
// 都不呈現（fail-closed）；回填快照的版本對所有角色加標記。
//
// 跑法：`npm run test:version-panel`（scripts/render-hooks.mjs 編譯 TSX、解析 @/）。
// 靜態渲染驗的是「入口有無」；按下後的確認框文案由 scripts/ccp-versioning.test.mts 驗。

import assert from "node:assert/strict";

import { renderToStaticMarkup } from "react-dom/server";

import {
    VersionHistoryPanel,
    type WorkflowVersion,
} from "../src/app/workflow/[workflowId]/components/VersionHistoryPanel.tsx";
import { type CcpAccess, resolveAccess } from "../src/lib/ccp/access-rules.ts";
import {
    BACKFILL_SNAPSHOT_MARK,
    DISCARD_LABEL,
    ROLLBACK_LABEL,
    type VersionMeta,
} from "../src/lib/ccp/versioning.ts";

const v = (id: number, status: string, published_at: string | null): WorkflowVersion => ({
    id,
    version_number: id - 30,
    status,
    created_at: "2026-12-01T00:00:00Z",
    published_at,
    workflow_json: { nodes: [], edges: [] },
    workflow_configurations: null,
    template_context_variables: null,
});

// v6 草稿、v5 目前已發布、v2 曾發布（回填）、v1 曾發布、v0 從未發布的封存列。
const versions = [
    v(36, "draft", null),
    v(35, "published", "2026-12-10T00:00:00Z"),
    v(32, "archived", "2026-12-05T00:00:00Z"),
    v(31, "archived", "2026-12-02T00:00:00Z"),
    v(30, "archived", null),
];

const meta: VersionMeta = {
    draft_id: 36,
    transfer_tool_uuid: "t-1",
    transfer_tool_workflow_count: 2,
    versions: [
        { definition_id: 36, version_number: 6, status: "draft", snapshot_origin: "none", snapshot_tool_uuid: null, differing_fields: null },
        { definition_id: 35, version_number: 5, status: "published", snapshot_origin: "publish", snapshot_tool_uuid: "t-1", differing_fields: [] },
        { definition_id: 32, version_number: 2, status: "archived", snapshot_origin: "backfill", snapshot_tool_uuid: "t-1", differing_fields: ["schedule"] },
        { definition_id: 31, version_number: 1, status: "archived", snapshot_origin: "rollback", snapshot_tool_uuid: "t-1", differing_fields: [] },
        { definition_id: 30, version_number: 0, status: "archived", snapshot_origin: "none", snapshot_tool_uuid: null, differing_fields: null },
    ],
    draft_has_attached_tool_config: false,
    draft_attached_tool_fields: [],
};

const access = {
    implementer: resolveAccess({ loading: false, isAuthenticated: true, user: { provider: "local", role: "implementer" } }),
    supervisor: resolveAccess({ loading: false, isAuthenticated: true, user: { provider: "local", role: "supervisor" } }),
    loading: resolveAccess({ loading: true, isAuthenticated: false, user: null }),
    unavailable: resolveAccess({ loading: false, isAuthenticated: false, user: null }),
};

function render(a: CcpAccess, m: VersionMeta | null = meta): string {
    return renderToStaticMarkup(
        <VersionHistoryPanel
            isOpen
            onClose={() => {}}
            versions={versions}
            loading={false}
            activeVersionId={36}
            onSelectVersion={() => {}}
            hasMore={false}
            loadingMore={false}
            onLoadMore={() => {}}
            access={a}
            meta={m}
            isDirty={false}
            onRollback={async () => {}}
            onDiscardDraft={async () => {}}
        />,
    );
}

/** 每一列（`data-ccp-version-row`）裡出現的動作。 */
function actionsByRow(html: string): Record<string, string[]> {
    const out: Record<string, string[]> = {};
    const parts = html.split(/data-ccp-version-row="/).slice(1);
    for (const part of parts) {
        const n = part.slice(0, part.indexOf('"'));
        out[`v${n}`] = [...part.matchAll(/data-ccp-version-action="([a-z]+)"/g)].map((x) => x[1]);
    }
    return out;
}

const failures: string[] = [];
let passed = 0;
function check(name: string, fn: () => void) {
    try {
        fn();
        passed += 1;
    } catch (error) {
        failures.push(`${name}: ${(error as Error).message.split("\n")[0]}`);
    }
}

check("implementer: rollback on once-published non-current rows, discard on the draft row", () => {
    const html = render(access.implementer);
    assert.deepEqual(actionsByRow(html), {
        v6: ["discard"],
        v5: [],
        v2: ["rollback"],
        v1: ["rollback"],
        v0: [],
    });
    assert.ok(html.includes(ROLLBACK_LABEL));
    assert.ok(html.includes(DISCARD_LABEL));
});

check("supervisor: the list is there, neither button is", () => {
    const html = render(access.supervisor);
    assert.equal(Object.keys(actionsByRow(html)).length, versions.length);
    assert.ok(!html.includes(ROLLBACK_LABEL), "rollback shown to a supervisor");
    assert.ok(!html.includes(DISCARD_LABEL), "discard shown to a supervisor");
});

check("loading: neither button (fail-closed)", () => {
    const html = render(access.loading);
    assert.ok(!html.includes("data-ccp-version-action"));
});

check("role signal unavailable: neither button", () => {
    const html = render(access.unavailable);
    assert.ok(!html.includes("data-ccp-version-action"));
});

check("implementer without version meta: neither button (the confirm could not disclose the impact)", () => {
    const html = render(access.implementer, null);
    assert.ok(!html.includes("data-ccp-version-action"));
});

check("backfill mark only on the backfilled version, for every role", () => {
    for (const a of [access.implementer, access.supervisor, access.loading]) {
        const html = render(a);
        assert.equal((html.match(/data-ccp-backfill-mark="true"/g) ?? []).length, 1);
        const v2 = html.split('data-ccp-version-row="2"')[1].split("data-ccp-version-row=")[0];
        assert.ok(v2.includes(BACKFILL_SNAPSHOT_MARK), "mark not on v2");
    }
});

check("rollback is not offered on a row whose meta did not load (U9)", () => {
    const partial: VersionMeta = { ...meta, versions: meta.versions.filter((r) => r.definition_id !== 31) };
    assert.deepEqual(actionsByRow(render(access.implementer, partial)).v1, []);
});

check("action buttons name their version; the active row is aria-current (U12)", () => {
    const html = render(access.implementer);
    assert.ok(html.includes(`aria-label="${ROLLBACK_LABEL} v2"`), "rollback label without version");
    assert.ok(html.includes(`aria-label="${DISCARD_LABEL} v6"`), "discard label without version");
    assert.equal((html.match(/aria-current="true"/g) ?? []).length, 1);
    const v6 = html.split('data-ccp-version-row="6"')[1].split("data-ccp-version-row=")[0];
    assert.ok(v6.includes('aria-current="true"'), "aria-current not on the active v6 row");
});

check("no button nested inside the row's select button", () => {
    const html = render(access.implementer);
    const selectButtons = [...html.matchAll(/<button[^>]*>([\s\S]*?)<\/button>/g)].map((m) => m[1]);
    for (const inner of selectButtons) assert.ok(!inner.includes("<button"), "nested <button>");
});

if (failures.length > 0) {
    console.error(`version-history-panel: ${failures.length} failed, ${passed} passed`);
    for (const f of failures) console.error(`  ✗ ${f}`);
    process.exit(1);
}
console.log(`version-history-panel: ok (${passed} passed)`);
