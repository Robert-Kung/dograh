// r3b-closed-greeting review IU2/IU5/IU6: render the start node's form the way
// the editor does and check what a screen reader and the DOM rely on.
//
// Run via `npm run test:node-edit-form` from ui/ (scripts/render-hooks.mjs compiles
// the TSX with the project TypeScript and resolves the @/ alias).

import assert from "node:assert/strict";

import { renderToStaticMarkup } from "react-dom/server";

import type { NodeSpec, PropertySpec } from "../src/client/types.gen.ts";
import { closedActionHint } from "../src/components/flow/renderer/closedGreeting.ts";
import { NodeEditForm } from "../src/components/flow/renderer/NodeEditForm.tsx";

const prop = (p: Partial<PropertySpec> & Pick<PropertySpec, "name" | "type">) =>
    ({ display_name: p.name, description: `${p.name} help`, ...p }) as PropertySpec;

// The start node shape that collided: the node's own name/prompt and the
// extraction_variables rows' name/type/prompt.
const spec = {
    name: "startCall",
    display_name: "Start Call",
    properties: [
        prop({ name: "name", type: "string" }),
        prop({ name: "prompt", type: "string", editor: "textarea" }),
        prop({ name: "extraction_enabled", type: "boolean" }),
        prop({
            name: "extraction_variables",
            type: "fixed_collection",
            properties: [
                prop({ name: "name", type: "string" }),
                prop({
                    name: "type",
                    type: "options",
                    options: [
                        { value: "string", label: "String" },
                        { value: "number", label: "Number" },
                    ],
                }),
                prop({ name: "prompt", type: "string", editor: "textarea" }),
            ],
        }),
        prop({ name: "closed_greeting", type: "string", editor: "textarea", max_length: 200 }),
        prop({
            name: "closed_action",
            type: "options",
            placeholder: "（未選：照常答）",
            options: [
                { value: "answer", label: "Answer as usual（照常答 FAQ）" },
                { value: "hangup", label: "Play then hang up（播完掛斷）" },
            ],
        }),
    ],
} as unknown as NodeSpec;

const context = { tools: [], documents: [], recordings: [] };

function render(values: Record<string, unknown>): string {
    return renderToStaticMarkup(
        <NodeEditForm spec={spec} values={values} onChange={() => {}} context={context} />,
    );
}

const html = render({
    name: "Start",
    prompt: "Greet",
    extraction_enabled: true,
    extraction_variables: [
        { name: "a", type: "string", prompt: "p1" },
        { name: "b", type: "number", prompt: "p2" },
    ],
    closed_action: "hangup",
});

// IU2: every id on the page is unique, and every reference points at one.
const ids = [...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]);
assert.ok(ids.length >= 12, `expected the form's ids, got ${ids.length}`);
assert.equal(new Set(ids).size, ids.length, `duplicate ids: ${ids}`);
const refs = [...html.matchAll(/\s(?:for|aria-describedby)="([^"]+)"/g)].flatMap((m) =>
    m[1].split(" "),
);
for (const ref of refs) assert.ok(ids.includes(ref), `dangling reference ${ref}`);

// IU5: the unset choice is offered (and only where the spec names it).
assert.equal((html.match(/<option value="">/g) ?? []).length, 1);
assert.ok(html.includes("（未選：照常答）"));

// IU6: hang-up without a text says so while editing; with a text it does not.
assert.ok(html.includes("播完掛斷需要填打烊開場文字"));
// …and in the error colour (editor-save-publish-fix review R2: tasks 7.3 07a judges it red).
assert.match(html, /<p role="status" class="[^"]*\btext-destructive\b[^"]*">播完掛斷需要填打烊開場文字/);
assert.ok(!render({ closed_action: "hangup", closed_greeting: "今日公休" }).includes("播完掛斷需要"));
assert.equal(closedActionHint({ closed_action: "answer" }), null);
assert.equal(closedActionHint({ closed_action: "hangup", closed_greeting: "  " }) !== null, true);

console.log(`node-edit-form: ok (${ids.length} unique ids, ${refs.length} references)`);
