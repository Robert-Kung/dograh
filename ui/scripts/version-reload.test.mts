// customer-center-platform fork（母 repo g2-single-source-console review G12／G13）：回退或
// 捨棄草稿後，編輯器以 `loadVersionIntoStore` 一次重設 store——Ctrl+Z 不能叫回已捨棄的
// 草稿，舊版本的錯誤標示、設定、字典、範本變數都不得留下；節點正規化與首次載入相同。
//
// 跑法：`npm run test:version-reload`（scripts/render-hooks.mjs 解析 @/ 與編譯 src 的 .ts）。

import assert from "node:assert/strict";

import { useWorkflowStore } from "../src/app/workflow/[workflowId]/stores/workflowStore.ts";
import { loadVersionIntoStore, normalizeLoadedNodes } from "../src/app/workflow/[workflowId]/utils/loadVersion.ts";
import { DEFAULT_WORKFLOW_CONFIGURATIONS } from "../src/types/workflow-configurations.ts";

const node = (id: string, data: Record<string, unknown> = {}) =>
    ({ id, type: "agentNode", position: { x: 0, y: 0 }, data: { prompt: id, ...data } }) as never;

const specs = new Map([
    ["agentNode", { name: "agentNode", properties: [{ name: "allow_interrupt", default: true }] }],
]) as never;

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

function editedDraft() {
    const store = useWorkflowStore.getState();
    store.initializeWorkflow(7, "接待", [node("draft-a")], [], { caller: "x" },
        { ...DEFAULT_WORKFLOW_CONFIGURATIONS, dictionary: "舊字典" }, "舊字典");
    // An edit that lands in the undo history, plus a validation mark.
    store.addNode(node("draft-b"));
    store.setWorkflowValidationErrors([{ kind: "node", id: "draft-a", field: "prompt", message: "x" } as never]);
    assert.equal(useWorkflowStore.getState().canUndo(), true, "setup: an undoable edit");
}

const published = {
    workflow_json: { nodes: [node("pub-a", { invalid: true })], edges: [] },
    workflow_configurations: null,
    template_context_variables: null,
};

check("reload leaves nothing to undo and is not dirty (G12)", () => {
    editedDraft();
    loadVersionIntoStore(useWorkflowStore.getState(), 7, published, specs);
    const s = useWorkflowStore.getState();
    assert.equal(s.canUndo(), false);
    assert.equal(s.canRedo(), false);
    assert.equal(s.isDirty, false);
    assert.deepEqual(s.nodes.map((n) => n.id), ["pub-a"]);
    s.undo();
    assert.deepEqual(useWorkflowStore.getState().nodes.map((n) => n.id), ["pub-a"], "undo brought the discarded draft back");
});

check("reload without configurations resets them, the dictionary and template variables (G13)", () => {
    editedDraft();
    loadVersionIntoStore(useWorkflowStore.getState(), 7, published, specs);
    const s = useWorkflowStore.getState();
    assert.deepEqual(s.workflowConfigurations, DEFAULT_WORKFLOW_CONFIGURATIONS);
    assert.equal(s.dictionary, "");
    assert.deepEqual(s.templateContextVariables, {});
    assert.deepEqual(s.workflowValidationErrors, []);
    assert.equal(s.workflowId, 7);
    assert.equal(s.workflowName, "接待");
});

check("reload with configurations takes them and their dictionary", () => {
    editedDraft();
    loadVersionIntoStore(useWorkflowStore.getState(), 7, {
        ...published,
        workflow_configurations: { ...DEFAULT_WORKFLOW_CONFIGURATIONS, dictionary: "新字典" },
        template_context_variables: { agent: "y" },
    }, specs);
    const s = useWorkflowStore.getState();
    assert.equal(s.dictionary, "新字典");
    assert.deepEqual(s.templateContextVariables, { agent: "y" });
});

check("reload normalises nodes like the first load", () => {
    editedDraft();
    loadVersionIntoStore(useWorkflowStore.getState(), 7, published, specs);
    const [n] = useWorkflowStore.getState().nodes;
    assert.equal(n.data.invalid, false);
    assert.equal(n.data.allow_interrupt, true, "spec default applied");
    const [kept] = normalizeLoadedNodes([node("k", { allow_interrupt: false })], specs);
    assert.equal(kept.data.allow_interrupt, false, "saved value wins");
});

if (failures.length > 0) {
    console.error(`version-reload: ${failures.length} failed, ${passed} passed`);
    for (const f of failures) console.error(`  ✗ ${f}`);
    process.exit(1);
}
console.log(`version-reload: ok (${passed} passed)`);
