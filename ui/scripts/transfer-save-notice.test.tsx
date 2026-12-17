// customer-center-platform fork（母 repo g2-single-source-console task 3.3）：轉接工具不走
// 草稿，表單存檔處（卡片最下方，緊接頁面的 Save 鈕）固定顯示「存檔即生效…」，
// 實施方與主管都看得到。
//
// 跑法：`npm run test:transfer-save-notice`（scripts/render-hooks.mjs 編譯 TSX、解析 @/）。

import assert from "node:assert/strict";

import { renderToStaticMarkup } from "react-dom/server";

import { TransferCallToolConfig } from "../src/app/tools/[toolUuid]/components/TransferCallToolConfig.tsx";
import { formStateFromConfig } from "../src/lib/ccp/transfer-call-config.ts";
import { TRANSFER_SAVE_NOTICE } from "../src/lib/ccp/versioning.ts";

assert.equal(TRANSFER_SAVE_NOTICE, "存檔即生效，不經草稿；下次發布時會一併記入版本");

function render(role: "implementer" | "supervisor" | null): string {
    return renderToStaticMarkup(
        <TransferCallToolConfig
            name="transfer_to_human"
            onNameChange={() => {}}
            description=""
            onDescriptionChange={() => {}}
            form={formStateFromConfig(null)}
            onFormChange={() => {}}
            readOnly={role !== "implementer"}
            role={role}
        />,
    );
}

let passed = 0;
for (const role of ["implementer", "supervisor", null] as const) {
    const html = render(role);
    const notice = html.match(/<p role="note"[^>]*data-ccp-transfer-save-notice="true"[^>]*>([^<]*)<\/p>/);
    assert.ok(notice, `notice missing for role=${role}`);
    assert.equal(notice[1], TRANSFER_SAVE_NOTICE);
    // 存檔處：說明在部署層區塊之後、卡片最末。
    assert.ok(
        html.indexOf("data-ccp-transfer-save-notice") > html.indexOf('data-ccp-deployment-layer="true"'),
        "notice is not after the deployment block",
    );
    passed += 1;
}

console.log(`transfer-save-notice: ok (${passed} roles)`);
