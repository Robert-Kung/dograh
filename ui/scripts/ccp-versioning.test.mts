// customer-center-platform fork（母 repo g2-single-source-console task 3.1）：版本回退與
// 捨棄草稿的結果呈現與確認框文案。
//
// 跑法：`npm run test:ccp-versioning`（經 scripts/render-loader.mjs 解析 `@/` 與編譯 src 的 .ts）。
// SDK 回應以 hey-api 的形狀注入（失敗時 `{ error, response }`、不 throw）；toast 是假物件。

import assert from "node:assert/strict";

import { isValidElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { resolveAccess } from "../src/lib/ccp/access-rules.ts";
import * as versioning from "../src/lib/ccp/versioning.ts";

const {
    canRollbackTo,
    discardConfirmCopy,
    isBackfilled,
    isDiscardableDraft,
    loadVersionMeta,
    mergeVersionMeta,
    rollbackConfirmCopy,
    rollbackQuery,
    runDiscard,
    runRollback,
    versionActionsVisible,
} = versioning;

type Call = { kind: string; title: string; opts?: Record<string, unknown> };

function fakeToast() {
    const calls: Call[] = [];
    const push = (kind: string) => (title: string, opts?: Record<string, unknown>) => {
        calls.push({ kind, title, opts });
        return title;
    };
    return { toast: { success: push("success"), error: push("error"), warning: push("warning") }, calls };
}

function text(call: Call | undefined): string {
    if (!call) return "";
    const d = call.opts?.description;
    const body = isValidElement(d) ? renderToStaticMarkup(d) : String(d ?? "");
    return `${call.title}\n${body}`;
}

const ok = (data: unknown, status = 200) => () => Promise.resolve({ data, error: undefined, response: { status } });
const fail = (status: number, body: unknown) => () =>
    Promise.resolve({ data: undefined, error: body, response: { status } });

const GATEWAY_403 = {
    detail: "role not permitted",
    ccp_notice: { kind: "role-not-permitted-write", title: "此帳號沒有變更權限", message: "…" },
};
const VALIDATION_422 = {
    detail: {
        is_valid: false,
        errors: [{ kind: "node", id: "1", field: "closed_greeting", message: "播完掛斷需要填打烊開場文字" }],
    },
};
const ROLLBACK_OK = {
    id: 41,
    version_number: 7,
    status: "published",
    tools_restored: true,
    tools_not_restored_reason: null,
    overwritten_tool_fields: ["schedule", "afterHoursMessage"],
    discarded_draft_id: null,
};

const failures: string[] = [];
let passed = 0;
async function check(name: string, fn: () => Promise<void> | void) {
    try {
        await fn();
        passed += 1;
    } catch (error) {
        failures.push(`${name}: ${(error as Error).message.split("\n")[0]}`);
    }
}

async function rollbackWith(response: () => Promise<unknown>) {
    const { toast, calls } = fakeToast();
    const run = { calls, rolledBack: [] as unknown[], failed: 0, warnings: [] as string[] };
    const warn = console.warn;
    console.warn = (...args: unknown[]) => { run.warnings.push(args.join(" ")); };
    try {
        await runRollback({
            workflowId: 3,
            targetVersionNumber: 2,
            rollback: response as never,
            toast: toast as never,
            onRolledBack: (r) => { run.rolledBack.push(r); },
            onFailed: () => { run.failed += 1; },
        });
    } finally {
        console.warn = warn;
    }
    return run;
}

async function discardWith(response: () => Promise<unknown>) {
    const { toast, calls } = fakeToast();
    const run = { calls, discarded: 0, failed: 0, warnings: [] as string[] };
    const warn = console.warn;
    console.warn = (...args: unknown[]) => { run.warnings.push(args.join(" ")); };
    try {
        await runDiscard({
            workflowId: 3,
            discard: response as never,
            toast: toast as never,
            onDiscarded: () => { run.discarded += 1; },
            onFailed: () => { run.failed += 1; },
        });
    } finally {
        console.warn = warn;
    }
    return run;
}

const kinds = (calls: Call[], kind: string) => calls.filter((c) => c.kind === kind);

// ── 回退：五種回應 ──────────────────────────────────────────────────────────

await check("rollback 200: one success with the new version number, no failure", async () => {
    const run = await rollbackWith(ok(ROLLBACK_OK));
    assert.equal(kinds(run.calls, "error").length, 0);
    assert.equal(kinds(run.calls, "warning").length, 0, "tools were restored: no reminder");
    const s = kinds(run.calls, "success");
    assert.equal(s.length, 1);
    assert.match(text(s[0]), /已回退到 v2，新版本 v7 已發布/);
    assert.match(text(s[0]), /營業時間表、非營業時間的說明/);
    assert.equal(run.rolledBack.length, 1);
    assert.equal(run.failed, 0);
});

await check("rollback 200 with tools_restored:false also shows a reminder with the reason", async () => {
    const run = await rollbackWith(ok({
        ...ROLLBACK_OK,
        tools_restored: false,
        tools_not_restored_reason: "快照的轉接工具已不是組織內唯一的 active 工具",
        overwritten_tool_fields: [],
        discarded_draft_id: 40,
    }));
    assert.equal(kinds(run.calls, "success").length, 1);
    assert.match(text(kinds(run.calls, "success")[0]), /未發布的草稿已捨棄/);
    const w = kinds(run.calls, "warning");
    assert.equal(w.length, 1);
    assert.match(text(w[0]), /轉接工具設定未還原/);
    assert.match(text(w[0]), /已不是組織內唯一的 active 工具/);
    assert.equal(kinds(run.calls, "error").length, 0);
});

await check("rollback 409: one failure with the server reason and the stale hint, no success", async () => {
    const run = await rollbackWith(fail(409, { detail: "草稿編號不符" }));
    assert.equal(kinds(run.calls, "success").length, 0);
    const e = kinds(run.calls, "error");
    assert.equal(e.length, 1);
    assert.match(text(e[0]), /^回退失敗/);
    assert.match(text(e[0]), /伺服器訊息：草稿編號不符/);
    assert.match(text(e[0]), /版本清單已重新整理/);
    assert.equal(run.rolledBack.length, 0);
    assert.equal(run.failed, 1);
});

await check("rollback 422 validation: one failure listing the reason, no success", async () => {
    const run = await rollbackWith(fail(422, VALIDATION_422));
    assert.equal(kinds(run.calls, "success").length, 0);
    const e = kinds(run.calls, "error");
    assert.equal(e.length, 1);
    assert.match(text(e[0]), /播完掛斷需要填打烊開場文字/);
    assert.doesNotMatch(text(e[0]), /重新整理/, "the stale hint is only for 409");
    assert.equal(run.rolledBack.length, 0);
});

await check("rollback 422 with a string detail (recording gone) shows it as a server message", async () => {
    const run = await rollbackWith(fail(422, { detail: "greeting_recording_id 指向的錄音已不存在" }));
    const e = kinds(run.calls, "error");
    assert.equal(e.length, 1);
    assert.match(text(e[0]), /伺服器訊息：greeting_recording_id 指向的錄音已不存在/);
});

await check("rollback 503: one failure, no success", async () => {
    const run = await rollbackWith(fail(503, { detail: "欄位驗證器暫時無法使用" }));
    assert.equal(kinds(run.calls, "success").length, 0);
    const e = kinds(run.calls, "error");
    assert.equal(e.length, 1);
    assert.match(text(e[0]), /欄位驗證器暫時無法使用/);
    assert.equal(run.failed, 1);
});

await check("rollback refused by the gateway: no toast at all (the 403 fallback speaks), a console line", async () => {
    const run = await rollbackWith(fail(403, GATEWAY_403));
    assert.equal(run.calls.length, 0, `toasts: ${run.calls.map((c) => c.title)}`);
    assert.equal(run.warnings.length, 1);
    assert.match(run.warnings[0], /回退失敗：閘門拒絕/);
    assert.equal(run.rolledBack.length, 0);
    assert.equal(run.failed, 1);
});

await check("rollback network failure is a failure, not an unhandled rejection", async () => {
    const run = await rollbackWith(() => Promise.reject(new TypeError("Failed to fetch")));
    assert.equal(kinds(run.calls, "success").length, 0);
    assert.equal(kinds(run.calls, "error").length, 1);
    assert.doesNotMatch(text(kinds(run.calls, "error")[0]), /Failed to fetch/);
});

// ── 捨棄：五種回應 ──────────────────────────────────────────────────────────

await check("discard 204: one success", async () => {
    const run = await discardWith(ok(undefined, 204));
    assert.equal(kinds(run.calls, "success").length, 1);
    assert.equal(text(kinds(run.calls, "success")[0]).split("\n")[0], "草稿已捨棄");
    assert.equal(kinds(run.calls, "error").length, 0);
    assert.equal(run.discarded, 1);
});

for (const [status, body, pattern] of [
    [409, { detail: "草稿編號不符" }, /草稿編號不符[\s\S]*重新整理/],
    [422, VALIDATION_422, /播完掛斷需要填打烊開場文字/],
    [503, { detail: "欄位驗證器暫時無法使用" }, /欄位驗證器暫時無法使用/],
] as const) {
    await check(`discard ${status}: one failure, no success`, async () => {
        const run = await discardWith(fail(status, body));
        assert.equal(kinds(run.calls, "success").length, 0);
        const e = kinds(run.calls, "error");
        assert.equal(e.length, 1);
        assert.match(text(e[0]), /^捨棄草稿失敗/);
        assert.match(text(e[0]), pattern);
        assert.equal(run.discarded, 0);
        assert.equal(run.failed, 1);
    });
}

await check("discard refused by the gateway: no toast, a console line", async () => {
    const run = await discardWith(fail(403, GATEWAY_403));
    assert.equal(run.calls.length, 0);
    assert.equal(run.warnings.length, 1);
    assert.equal(run.discarded, 0);
});

// ── 查詢參數 ────────────────────────────────────────────────────────────────

await check("rollback names the draft only when there is one", () => {
    assert.deepEqual(rollbackQuery(null), {});
    assert.deepEqual(rollbackQuery(40), { expected_draft_id: 40, discard_draft: true });
});

// ── 確認框文案 ──────────────────────────────────────────────────────────────

await check("rollback confirm with a draft: target, call impact, tool count, fields, draft discarded", () => {
    const copy = rollbackConfirmCopy({
        targetVersionNumber: 2,
        draft: { id: 40, versionNumber: 6 },
        toolWorkflowCount: 3,
        differingFields: ["schedule", "transferFailedMessage", "someNewKey"],
    });
    const all = [copy.title, ...copy.lines].join("\n");
    assert.match(copy.title, /v2/);
    assert.match(all, /節點圖與 prompt 只影響之後建立的通話/);
    assert.match(all, /轉接話術與週表會立即套用到所有通話（含進行中）/);
    assert.match(all, /引用此轉接工具的 3 個工作流/);
    assert.match(all, /將被還原的欄位：營業時間表、轉接失敗時的說明、someNewKey/);
    assert.match(all, /未發布的草稿 v6會被捨棄/);
});

await check("rollback confirm without a draft says nothing about discarding", () => {
    const copy = rollbackConfirmCopy({
        targetVersionNumber: 2, draft: null, toolWorkflowCount: null, differingFields: null,
    });
    const all = copy.lines.join("\n");
    assert.doesNotMatch(all, /捨棄/);
    assert.match(all, /立即套用到所有通話（含進行中）/, "the call impact is stated even when not comparable");
    assert.match(all, /數量無法取得/);
    assert.match(all, /沒有可比對的轉接工具快照/);
    const same = rollbackConfirmCopy({ targetVersionNumber: 2, draft: null, toolWorkflowCount: 1, differingFields: [] });
    assert.match(same.lines.join("\n"), /不會變更任何欄位/);
});

await check("discard confirm says it cannot be undone", () => {
    const copy = discardConfirmCopy(6);
    const all = [copy.title, ...copy.lines].join("\n");
    assert.match(all, /草稿 v6/);
    assert.match(all, /此操作無法復原/);
});

// ── 入口判定 ────────────────────────────────────────────────────────────────

const META = {
    draft_id: 40,
    transfer_tool_uuid: "t-1",
    transfer_tool_workflow_count: 2,
    versions: [
        { definition_id: 40, version_number: 6, status: "draft", snapshot_origin: "none", snapshot_tool_uuid: null, differing_fields: null },
        { definition_id: 39, version_number: 5, status: "published", snapshot_origin: "publish", snapshot_tool_uuid: "t-1", differing_fields: [] },
        { definition_id: 30, version_number: 1, status: "archived", snapshot_origin: "backfill", snapshot_tool_uuid: "t-1", differing_fields: ["schedule"] },
    ],
} as const;
const meta = META as unknown as versioning.VersionMeta;
const row = (id: number, status: string, published_at: string | null) => ({ id, version_number: id, status, published_at });

await check("rollback only on once-published, non-current rows", () => {
    assert.equal(canRollbackTo(row(30, "archived", "2026-12-01T00:00:00Z")), true);
    assert.equal(canRollbackTo(row(39, "published", "2026-12-10T00:00:00Z")), false);
    assert.equal(canRollbackTo(row(40, "draft", null)), false);
    assert.equal(canRollbackTo(row(35, "archived", null)), false, "never published");
});

await check("discard only on the server's draft row", () => {
    assert.equal(isDiscardableDraft(row(40, "draft", null), meta), true);
    assert.equal(isDiscardableDraft(row(41, "draft", null), meta), false);
    assert.equal(isDiscardableDraft(row(40, "draft", null), null), false);
});

await check("actions are visible only to a confirmed implementer with meta loaded", () => {
    const implementer = resolveAccess({ loading: false, isAuthenticated: true, user: { provider: "local", role: "implementer" } });
    const supervisor = resolveAccess({ loading: false, isAuthenticated: true, user: { provider: "local", role: "supervisor" } });
    const loading = resolveAccess({ loading: true, isAuthenticated: false, user: null });
    const unknownRole = resolveAccess({ loading: false, isAuthenticated: true, user: { provider: "local", role: "admin" } });
    assert.equal(versionActionsVisible(implementer, meta), true);
    assert.equal(versionActionsVisible(implementer, null), false);
    assert.equal(versionActionsVisible(supervisor, meta), false);
    assert.equal(versionActionsVisible(loading, meta), false);
    assert.equal(versionActionsVisible(unknownRole, meta), false);
});

await check("backfill mark comes from the snapshot origin", () => {
    assert.equal(isBackfilled(meta, 30), true);
    assert.equal(isBackfilled(meta, 39), false);
    assert.equal(isBackfilled(null, 30), false);
});

await check("version meta: failures read as null; pages merge by definition id", async () => {
    assert.equal(await loadVersionMeta(fail(404, { detail: "工作流不存在" }) as never), null);
    assert.equal(await loadVersionMeta(fail(403, GATEWAY_403) as never), null);
    assert.equal(await loadVersionMeta(() => Promise.reject(new Error("x"))), null);
    const first = await loadVersionMeta(ok(META) as never);
    assert.equal(first?.draft_id, 40);
    const second = await loadVersionMeta(ok({
        draft_id: 40, transfer_tool_uuid: "t-1", transfer_tool_workflow_count: 2,
        versions: [{ definition_id: 20, version_number: 0, status: "archived", snapshot_origin: "none", snapshot_tool_uuid: null, differing_fields: null }],
    }) as never);
    const merged = mergeVersionMeta(first, second);
    assert.deepEqual(merged?.versions.map((v) => v.definition_id).sort(), [20, 30, 39, 40]);
    assert.equal(mergeVersionMeta(first, null), first);
});

if (failures.length > 0) {
    console.error(`ccp-versioning: ${failures.length} failed, ${passed} passed`);
    for (const f of failures) console.error(`  ✗ ${f}`);
    process.exit(1);
}
console.log(`ccp-versioning: ok (${passed} passed)`);
