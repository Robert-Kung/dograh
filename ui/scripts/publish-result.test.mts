// customer-center-platform fork（母 repo editor-save-publish-fix 4.1–4.3）：
// 發布／複製的結果依伺服器回應呈現。SDK（hey-api）預設遇錯**不 throw**、回
// `{ error, response }`——上游把那個 promise 交給 `toast.promise`，於是 422
// 也顯示「published successfully」。
//
// 跑法：`npm run test:publish-result`（Node 22，經 scripts/render-loader.mjs
// 解析 `@/` 與編譯 src 的 .ts）。toast 以假物件注入，description 的 React 節點以
// renderToStaticMarkup 轉成字串再斷言。
//
// **檔尾的原始碼文字斷言是取捨**（design D2 R7）：`WorkflowEditorHeader` 依賴整個
// 編輯器 context，渲染測試成本高，所以只以文字比對釘住「handlePublish／
// handleDuplicate 確實呼叫 runPublish／runDuplicate、檔內沒有 sonner 的 promise
// 提示、版本標籤帶 data-ccp-version-label」。它驗不到執行期行為（例如呼叫了但
// 參數接錯），那一軸由實機重拍（tasks 7.3）承擔。

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { isValidElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import * as publishResult from "../src/lib/ccp/publish-result.ts";

const { runDuplicate, runPublish, writeOutcome } = publishResult;

type Call = { kind: string; title: string; opts?: Record<string, unknown> };

function fakeToast() {
    const calls: Call[] = [];
    const toast = {
        promise(p: Promise<unknown>, opts: Record<string, string>) {
            calls.push({ kind: "loading", title: opts.loading });
            p.then(
                () => calls.push({ kind: "success", title: opts.success }),
                () => calls.push({ kind: "error", title: opts.error }),
            );
            return p;
        },
        success(title: string, opts?: Record<string, unknown>) {
            calls.push({ kind: "success", title, opts });
            return title;
        },
        error(title: string, opts?: Record<string, unknown>) {
            calls.push({ kind: "error", title, opts });
            return title;
        },
    };
    return { toast, calls };
}

const tick = () => new Promise((r) => setTimeout(r, 0));

function rendered(call: Call | undefined): string {
    if (!call) return "";
    const d = call.opts?.description;
    const body = isValidElement(d) ? renderToStaticMarkup(d) : String(d ?? "");
    return `${call.title}\n${body}`;
}

/** hey-api 的回應形狀：失敗時 `{ error: <解析後的 body>, response }`、不 throw。 */
function sdkError(status: number, body: unknown) {
    return Promise.resolve({ data: undefined, error: body, response: { status } });
}

const VALIDATION_422 = {
    detail: {
        is_valid: false,
        errors: [
            { kind: "node", id: "1", field: "closed_greeting", message: "播完掛斷需要填打烊開場文字" },
        ],
    },
};

const failures: string[] = [];
async function check(name: string, fn: () => Promise<void>) {
    try {
        await fn();
    } catch (error) {
        failures.push(`${name}: ${(error as Error).message.split("\n")[0]}`);
    }
}

// 4.1：422 驗證錯誤不得報成功
await check("publish 422 is not a success", async () => {
    const { toast, calls } = fakeToast();
    let published = 0;
    await runPublish({
        publish: () => sdkError(422, VALIDATION_422),
        toast: toast as never,
        onPublished: () => { published += 1; },
        onPublishFailed: () => {},
    });
    await tick();
    assert.equal(calls.filter((c) => c.kind === "success").length, 0, "success toast shown");
    assert.equal(published, 0, "onPublished called");
    const errors = calls.filter((c) => c.kind === "error");
    assert.equal(errors.length, 1, `error toasts: ${errors.length}`);
    assert.ok(rendered(errors[0]).includes("播完掛斷需要填打烊開場文字"), rendered(errors[0]));
});

type PublishRun = {
    calls: Call[];
    published: number;
    failedWith: unknown[] | null;
    warnings: string[];
};

async function publishWith(response: () => Promise<unknown>): Promise<PublishRun> {
    const { toast, calls } = fakeToast();
    const run: PublishRun = { calls, published: 0, failedWith: null, warnings: [] };
    const warn = console.warn;
    console.warn = (...args: unknown[]) => { run.warnings.push(args.join(" ")); };
    try {
        await runPublish({
            workflowId: 42,
            publish: response as never,
            toast: toast as never,
            onPublished: () => { run.published += 1; },
            onPublishFailed: (errors) => { run.failedWith = errors; },
        });
        await tick();
    } finally {
        console.warn = warn;
    }
    return run;
}

const only = (run: PublishRun, kind: string) => run.calls.filter((c) => c.kind === kind);
const paragraphs = (call: Call) =>
    [...renderToStaticMarkup(call.opts!.description as never).matchAll(/<p>(.*?)<\/p>/g)].map((m) =>
        m[1].replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">"),
    );

await check("422: title, id, duration, node errors handed back", async () => {
    const run = await publishWith(() => sdkError(422, VALIDATION_422));
    const [err] = only(run, "error");
    assert.equal(err.title, "發布失敗");
    assert.equal(err.opts?.id, "ccp-publish-failed:42");
    assert.equal(err.opts?.duration, 8000);
    assert.deepEqual(paragraphs(err), ["播完掛斷需要填打烊開場文字"]);
    assert.deepEqual(run.failedWith, VALIDATION_422.detail.errors);
});

await check("7 errors / 250 chars are capped", async () => {
    const long = "長".repeat(250);
    const errors = Array.from({ length: 7 }, (_, i) => ({
        kind: "node", id: String(i), field: "f", message: i === 0 ? long : `錯誤 ${i}`,
    }));
    const run = await publishWith(() => sdkError(422, { detail: { is_valid: false, errors } }));
    const ps = paragraphs(only(run, "error")[0]);
    assert.equal(ps.length, 6, ps.join(" | "));
    assert.equal([...ps[0]].length, 200);
    assert.ok(ps[0].endsWith("…"));
    assert.deepEqual(ps.slice(1, 5), ["錯誤 1", "錯誤 2", "錯誤 3", "錯誤 4"]);
    assert.equal(ps[5], "另有 2 項，請看頁首的錯誤清單");
    assert.equal((run.failedWith ?? []).length, 7, "the full list goes to the header");
});

await check("gateway 403: no toast at all, a console line", async () => {
    const run = await publishWith(() =>
        sdkError(403, {
            detail: "role not permitted to write",
            ccp_notice: { kind: "role-not-permitted-write", title: "此帳號沒有變更權限", message: "…" },
        }),
    );
    assert.equal(run.calls.length, 0, JSON.stringify(run.calls));
    assert.equal(run.published, 0);
    assert.equal(run.warnings.length, 1);
});

await check("string detail gets the prefix", async () => {
    const run = await publishWith(() => sdkError(400, { detail: "No draft to publish" }));
    assert.deepEqual(paragraphs(only(run, "error")[0]), ["伺服器訊息：No draft to publish"]);
    assert.equal(run.failedWith, null, "no node errors to mark");
    assert.equal(only(run, "success").length, 0);
});

await check("urls and @ fragments are masked", async () => {
    const run = await publishWith(() =>
        sdkError(500, { detail: "failed https://u:p@h/x mail a@b" }),
    );
    const [p] = paragraphs(only(run, "error")[0]);
    assert.equal(p, "伺服器訊息：failed 〔網址已遮蔽〕 mail 〔已遮蔽〕");
    assert.ok(!p.includes("://") && !p.includes("@"));
});

await check("newlines and control characters are flattened", async () => {
    const run = await publishWith(() =>
        sdkError(500, { detail: "line one\nline two\u001b[31m red\ttab" }),
    );
    const [p] = paragraphs(only(run, "error")[0]);
    assert.equal(p, "伺服器訊息：line one line two [31m red tab");
});

await check("known upstream strings are kept verbatim", async () => {
    for (const detail of [
        "Workflow with id 42 not found",
        "No draft to publish",
        "No draft exists for workflow 42",
    ]) {
        const run = await publishWith(() => sdkError(404, { detail }));
        assert.deepEqual(paragraphs(only(run, "error")[0]), [`伺服器訊息：${detail}`]);
    }
});

await check("no reason at all / network failure", async () => {
    const run = await publishWith(() => sdkError(502, {}));
    assert.equal(paragraphs(only(run, "error")[0]).length, 1);
    const thrown = await publishWith(() => Promise.reject(new TypeError("Failed to fetch")));
    assert.equal(only(thrown, "error").length, 1);
    assert.equal(only(thrown, "success").length, 0);
    assert.equal(thrown.published, 0);
});

await check("success", async () => {
    const run = await publishWith(() =>
        Promise.resolve({ data: { id: 1 }, error: undefined, response: { status: 200 } }),
    );
    assert.deepEqual(run.calls.map((c) => [c.kind, c.title]), [["success", "工作流已發布"]]);
    assert.equal(run.published, 1);
    assert.equal(run.failedWith, null);
});

await check("writeOutcome is pure and total", async () => {
    assert.deepEqual(writeOutcome({ data: 1 }), { ok: true, data: 1 });
    const o = writeOutcome({ error: "plain string body" });
    assert.equal(o.ok, false);
    assert.deepEqual(!o.ok && o.items, ["伺服器訊息：plain string body"]);
});

// 4.3：複製
async function duplicateWith(response: () => Promise<unknown>) {
    const { toast, calls } = fakeToast();
    const went: number[] = [];
    const warn = console.warn;
    console.warn = () => {};
    try {
        await runDuplicate({
            workflowId: 42,
            duplicate: response as never,
            toast: toast as never,
            onDuplicated: (id) => { went.push(id); },
        });
        await tick();
    } finally {
        console.warn = warn;
    }
    return { calls, went };
}

await check("duplicate failure: no success, no navigation", async () => {
    for (const body of [
        { detail: "boom" },
        { detail: "path not allowed", ccp_notice: { kind: "path-not-allowed", title: "t", message: "m" } },
    ]) {
        const { calls, went } = await duplicateWith(() => sdkError(403, body));
        assert.equal(calls.filter((c) => c.kind === "success").length, 0);
        assert.deepEqual(went, []);
    }
    const { calls } = await duplicateWith(() => sdkError(500, { detail: "boom" }));
    assert.equal(calls[0].title, "複製失敗");
    assert.equal(calls[0].opts?.id, "ccp-duplicate-failed:42");
});

await check("duplicate success navigates", async () => {
    const { calls, went } = await duplicateWith(() =>
        Promise.resolve({ data: { id: 77 }, error: undefined }),
    );
    assert.deepEqual(calls.map((c) => [c.kind, c.title]), [["success", "已複製工作流"]]);
    assert.deepEqual(went, [77]);
});

// review R1：閘門的 502／503 也帶說明信封，但 403 兜底只對 403 出提示——
// 只有 403 才交給兜底，其餘照失敗提示呈現。
await check("gateway 502/503 with an envelope still get a failure toast", async () => {
    for (const status of [502, 503]) {
        const body = {
            detail: status === 502 ? "upstream unreachable" : "session verification unavailable",
            ccp_notice: { kind: `status-${status}`, title: "上游回應異常", message: "請稍後再試。" },
        };
        const run = await publishWith(() => sdkError(status, body));
        const errors = only(run, "error");
        assert.equal(errors.length, 1, `${status}: error toasts ${errors.length}`);
        assert.equal(errors[0].title, "發布失敗");
        assert.equal(only(run, "success").length, 0);
        const dup = await duplicateWith(() => sdkError(status, body));
        assert.equal(dup.calls.filter((c) => c.kind === "error").length, 1, `duplicate ${status}`);
    }
});

// review S3：NFKC、零寬字元、全形 ＠／﹫／：//
await check("masking survives full-width and zero-width tricks", async () => {
    const run = await publishWith(() =>
        sdkError(500, { detail: "a ｈｔｔｐｓ：／／u:p＠h b x﹫y c h\u200b:/\u200b/z d u\u200b@v e x：//y" }),
    );
    const [p] = paragraphs(only(run, "error")[0]);
    for (const bad of ["://", "@", "＠", "﹫", "：//", "\u200b"]) {
        assert.ok(!p.includes(bad), `${JSON.stringify(bad)} left in ${p}`);
    }
    assert.equal(p, "伺服器訊息：a 〔網址已遮蔽〕 b 〔已遮蔽〕 c 〔網址已遮蔽〕 d 〔已遮蔽〕 e 〔網址已遮蔽〕");
});

// review S4：驗證錯誤的 message 也遮罩
await check("validation messages are masked too", async () => {
    const run = await publishWith(() =>
        sdkError(422, { detail: { is_valid: false, errors: [
            { kind: "node", id: "1", field: "f", message: "請改用 https://u:p@h/x 或 a@b" },
        ] } }),
    );
    assert.deepEqual(paragraphs(only(run, "error")[0]), ["請改用 〔網址已遮蔽〕 或 〔已遮蔽〕"]);
});

// review R5／U2：網路錯誤用連線失敗的固定句；通用句不叫實施方找建置窗口；
// 驗證錯誤不說「請稍後再試」
await check("network failure, no-reason and empty validation copy", async () => {
    const thrown = await publishWith(() => Promise.reject(new TypeError("Failed to fetch")));
    const [net] = paragraphs(only(thrown, "error")[0]);
    assert.ok(!net.startsWith("伺服器訊息："), net);
    assert.ok(!net.includes("Failed to fetch"), net);
    assert.ok(net.includes("連線"), net);
    const none = paragraphs(only(await publishWith(() => sdkError(502, {})), "error")[0]);
    assert.ok(!none.join("").includes("負責建置的窗口"), none.join(""));
    const empty = await publishWith(() =>
        sdkError(422, { detail: { is_valid: false, errors: [{ kind: "node", id: "1", field: "f", message: "" }] } }),
    );
    const [e] = paragraphs(only(empty, "error")[0]);
    assert.ok(!e.includes("稍後再試"), e);
    assert.ok(e.includes("頁首的錯誤清單"), e);
});

// g2 review G4：409（帶的草稿已不是伺服器的草稿）附重新整理提示並請呼叫端重讀
await check("409 with onStale: stale hint and a re-read", async () => {
    const { toast, calls } = fakeToast();
    let stale = 0;
    await runPublish({
        workflowId: 42,
        publish: () => sdkError(409, { detail: "草稿已變更，請重新載入" }) as never,
        toast: toast as never,
        onPublished: () => {},
        onStale: () => { stale += 1; },
    });
    const errors = calls.filter((c) => c.kind === "error");
    assert.equal(errors.length, 1);
    assert.match(rendered(errors[0]), /草稿已變更/);
    assert.match(rendered(errors[0]), /版本清單已重新整理/);
    assert.equal(stale, 1);
});

// g2 review G11：成功提示列出發布一併套用的轉接工具欄位
await check("success description comes from the caller", async () => {
    const { toast, calls } = fakeToast();
    await runPublish({
        workflowId: 42,
        publish: () => Promise.resolve({ data: { id: 1, overwritten_tool_fields: ["timeout"] }, error: undefined }) as never,
        toast: toast as never,
        onPublished: () => {},
        successDescription: (data) => `fields=${(data as { overwritten_tool_fields: string[] }).overwritten_tool_fields}`,
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].opts?.description, "fields=timeout");
});

// 原始碼文字斷言（限制見檔頭）
await check("header source wiring", async () => {
    const src = readFileSync(
        new URL("../src/app/workflow/[workflowId]/components/WorkflowEditorHeader.tsx", import.meta.url),
        "utf8",
    );
    const body = (name: string) => {
        const start = src.indexOf(`const ${name} = async () => {`);
        assert.ok(start >= 0, `${name} not found`);
        return src.slice(start, src.indexOf("\n    };\n", start));
    };
    // g2 review G4：發布經 publishPlan 決定草稿，publishDraft 以 expected_draft_id 呼叫 runPublish。
    assert.ok(body("handlePublish").includes("publishPlan("), "handlePublish does not plan the draft");
    const publishDraft = src.slice(src.indexOf("const publishDraft = "), src.indexOf("\n        });\n", src.indexOf("const publishDraft = ")));
    assert.ok(publishDraft.includes("runPublish("), "publishDraft does not call runPublish");
    assert.ok(publishDraft.includes("expected_draft_id: draftId"), "publish does not send expected_draft_id");
    assert.ok(publishDraft.includes("onStale"), "publish 409 does not re-read");
    assert.ok(body("handleDuplicate").includes("runDuplicate("), "handleDuplicate does not call runDuplicate");
    assert.equal(src.includes("toast.promise"), false, "sonner promise toast still used");
    assert.match(src, /<span[^>]*data-ccp-version-label[^>]*>\{activeVersionLabel\}<\/span>/);
});

if (failures.length) {
    console.error(`publish-result: ${failures.length} failed\n  ${failures.join("\n  ")}`);
    process.exit(1);
}
console.log("publish-result: ok");
