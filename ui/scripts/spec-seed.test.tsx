// editor-save-publish-fix 3.1／3.2：排除欄位（閘門在節點規格目錄標了
// `extra.ccp_excluded` 的屬性）不得被 seed 進表單值或新節點預設，節點表單在
// 原位置畫唯讀說明。fixture 是閘門對真節點規格的實際輸出
// （scripts/fixtures/node-types-gateway.json，產生方式見檔內 `_source`）。
//
// Run via `npm run test:spec-seed` from ui/.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { renderToStaticMarkup } from "react-dom/server";

import type { NodeSpec } from "../src/client/types.gen.ts";
import { NodeEditForm } from "../src/components/flow/renderer/NodeEditForm.tsx";
import { buildDataFromSpec, seedValues } from "../src/components/flow/renderer/specSeed.ts";
import type { FlowNodeData } from "../src/components/flow/types.ts";

const fixture = JSON.parse(
    readFileSync(new URL("./fixtures/node-types-gateway.json", import.meta.url), "utf8"),
) as Record<"implementer" | "supervisor", { node_types: NodeSpec[] }>;

const startCall = (role: "implementer" | "supervisor") =>
    fixture[role].node_types.find((s) => s.name === "startCall") as NodeSpec;

const EXCLUDED = [
    "pre_call_fetch_enabled",
    "pre_call_fetch_url",
    "pre_call_fetch_credential_uuid",
] as const;

const context = { tools: [], documents: [], recordings: [] };

/** The node data the editor reads back from the DB: no excluded key. */
const dbNode = {
    name: "Start",
    prompt: "Greet",
    add_global_prompt: false,
    closed_greeting: "今日公休",
    closed_action: "answer",
} as unknown as FlowNodeData;

function render(
    spec: NodeSpec,
    nodeData: Record<string, unknown>,
    values: Record<string, unknown> = seedValues(nodeData as unknown as FlowNodeData, spec),
): string {
    return renderToStaticMarkup(
        <NodeEditForm
            spec={spec}
            values={values}
            onChange={() => {}}
            context={context}
            nodeData={nodeData}
        />,
    );
}

/** Outer HTML of the first element whose opening tag carries every attribute. */
function element(html: string, attrs: Record<string, string>): string | null {
    const tags = html.matchAll(/<([a-zA-Z][\w-]*)\b[^>]*>/g);
    for (const m of tags) {
        const open = m[0];
        if (!Object.entries(attrs).every(([k, v]) => open.includes(` ${k}="${v}"`))) continue;
        const tag = m[1];
        const re = new RegExp(`<${tag}\\b[^>]*>|</${tag}>`, "g");
        re.lastIndex = m.index! + open.length;
        let depth = 1;
        for (let t = re.exec(html); t; t = re.exec(html)) {
            depth += t[0].startsWith("</") ? -1 : 1;
            if (depth === 0) return html.slice(m.index!, t.index + t[0].length);
        }
        return null;
    }
    return null;
}

const text = (html: string) =>
    html.replace(/<[^>]+>/g, "").replace(/&quot;/g, '"').replace(/&amp;/g, "&");

const note = (html: string, name: string) =>
    element(html, { role: "note", "data-ccp-excluded-field": name });

const failures: string[] = [];
function check(name: string, fn: () => void) {
    try {
        fn();
    } catch (error) {
        failures.push(`${name}: ${(error as Error).message.split("\n")[0]}`);
    }
}

const implSpec = startCall("implementer");
const supSpec = startCall("supervisor");
const marker = (spec: NodeSpec, name: string) =>
    (spec.properties.find((p) => p.name === name)!.extra as Record<string, Record<string, string>>)
        .ccp_excluded;

// Ⓐ seed and new-node defaults carry no excluded key — not even an undefined one.
check("A seedValues", () => {
    const seeded = seedValues(dbNode, implSpec);
    for (const key of EXCLUDED) {
        assert.equal(Object.hasOwn(seeded, key), false, `seedValues kept ${key}`);
    }
    assert.equal(seeded.closed_greeting, "今日公休");
});
check("A buildDataFromSpec", () => {
    const fresh = buildDataFromSpec(implSpec);
    for (const key of EXCLUDED) {
        assert.equal(Object.hasOwn(fresh, key), false, `buildDataFromSpec kept ${key}`);
    }
    assert.equal(fresh.name, "Start Call");
});

// Ⓑ the form shows a read-only note in place of the switch, and no control.
check("B note in place of the control", () => {
    const html = render(implSpec, dbNode as unknown as Record<string, unknown>);
    const n = note(html, "pre_call_fetch_enabled");
    assert.ok(n, "no [role=note][data-ccp-excluded-field=pre_call_fetch_enabled]");
    assert.ok(text(n).includes(marker(implSpec, "pre_call_fetch_enabled").message));
    assert.equal(/\s(?:id|name|for)="[^"]*pre_call_fetch/.test(html), false, "a pre_call_fetch control is rendered");
});

// ② only the secondary key is present → its note shows anyway, marked "already has it".
check("2 secondary key present", () => {
    const node = { ...dbNode, pre_call_fetch_url: "https://example.invalid/x" };
    const html = render(implSpec, node as unknown as Record<string, unknown>);
    const n = note(html, "pre_call_fetch_url");
    assert.ok(n, "url note hidden by display_options");
    assert.ok(text(n).includes(marker(implSpec, "pre_call_fetch_url").present_message));
    // the enabled note is there too (no display_options), but not marked present
    const e = note(html, "pre_call_fetch_enabled");
    assert.ok(e && !text(e).includes("此節點已含這個欄位"));
    // credential: neither present nor shown by display_options
    assert.equal(note(html, "pre_call_fetch_credential_uuid"), null);
});

// ③ role copy comes from the gateway marker; the fork does not pick by role.
check("3 implementer vs supervisor copy", () => {
    const node = { ...dbNode, pre_call_fetch_enabled: false };
    const impl = text(note(render(implSpec, node), "pre_call_fetch_enabled")!);
    assert.ok(impl.includes("存檔會被閘門拒絕"));
    assert.ok(impl.includes("本部署不開放經編輯器設定這個欄位"));
    const sup = text(note(render(supSpec, node), "pre_call_fetch_enabled")!);
    assert.ok(sup.includes("如需調整請聯絡實施方"));
    assert.ok(!sup.includes("存檔會被閘門拒絕"));
    assert.ok(!sup.includes("維運手冊"));
});

// ④ the existing value itself never reaches the page.
check("4 value not shown", () => {
    const node = {
        ...dbNode,
        pre_call_fetch_enabled: true,
        pre_call_fetch_url: "https://example.invalid/x",
        pre_call_fetch_credential_uuid: "55555555-5555-4555-8555-555555555555",
    };
    for (const spec of [implSpec, supSpec]) {
        const html = render(spec, node);
        assert.ok(!html.includes("example.invalid"), "url value rendered");
        assert.ok(!html.includes("55555555-5555"), "credential value rendered");
        for (const key of EXCLUDED) assert.ok(note(html, key), `${key} note missing`);
    }
});

// ⑤ nothing in a note is an input or styled as an error/warning.
check("5 no input, no alarm colours", () => {
    const node = {
        ...dbNode,
        pre_call_fetch_enabled: true,
        pre_call_fetch_url: "https://example.invalid/x",
        pre_call_fetch_credential_uuid: "55555555-5555-4555-8555-555555555555",
    };
    for (const spec of [implSpec, supSpec]) {
        const html = render(spec, node);
        for (const key of EXCLUDED) {
            const n = note(html, key)!;
            assert.equal(/<(?:input|textarea|select)\b/.test(n), false, `${key}: form control`);
            assert.equal(/role="(?:switch|checkbox)"/.test(n), false, `${key}: switch/checkbox`);
            const classes = [...n.matchAll(/class="([^"]*)"/g)].map((m) => m[1]).join(" ");
            assert.equal(/destructive|red-|amber-|cursor-pointer|hover:|focus:/.test(classes), false, `${key}: ${classes}`);
        }
    }
});

// ⑥ an incomplete marker falls back to the generic copy (no role, no procedure).
check("6 incomplete marker", () => {
    const spec = structuredClone(implSpec);
    const p = spec.properties.find((x) => x.name === "pre_call_fetch_enabled")!;
    p.extra = { ccp_excluded: { kind: "field-excluded", title: "", message: 42 } };
    const n = text(note(render(spec, { ...dbNode, pre_call_fetch_enabled: false }), "pre_call_fetch_enabled")!);
    assert.ok(n.includes("本部署不開放經編輯器設定這個欄位。"));
    assert.ok(n.includes("此節點已含這個欄位（值不顯示）。"));
    assert.ok(!n.includes("存檔會被閘門拒絕") && !n.includes("聯絡實施方"));
    // and the seed still skips it — the marker being an object is what counts
    assert.equal(Object.hasOwn(seedValues(dbNode, spec), "pre_call_fetch_enabled"), false);
});

// ⑦ review U5: three excluded neighbours do not stack three identical notes —
// the gateway's message shows once, later notes keep only the title row and a
// short "already has it" line.
check("7 neighbours share one message", () => {
    const node = {
        ...dbNode,
        pre_call_fetch_enabled: true,
        pre_call_fetch_url: "https://example.invalid/x",
        pre_call_fetch_credential_uuid: "55555555-5555-4555-8555-555555555555",
    };
    const html = render(implSpec, node);
    const all = text(html);
    const count = (needle: string) => all.split(needle).length - 1;
    assert.equal(count("本部署不開放經編輯器設定這個欄位"), 1, "message repeated");
    assert.equal(count("存檔會被閘門拒絕"), 1, "present_message repeated");
    assert.equal(count("此節點已含這個欄位"), 3, "each note still says it is present");
    for (const key of EXCLUDED) assert.ok(note(html, key), `${key} note missing`);
});

if (failures.length) {
    console.error(`spec-seed: ${failures.length} failed\n  ${failures.join("\n  ")}`);
    process.exit(1);
}
console.log("spec-seed: ok");
