import type { NodeSpec } from "@/client/types.gen";
import type { FlowNodeData } from "@/components/flow/types";
import { isCcpExcluded } from "@/lib/ccp/excluded-field";

// customer-center-platform fork（母 repo editor-save-publish-fix D1）：
// properties the gateway marks as excluded (`extra.ccp_excluded`) are never
// seeded — not even as an undefined-valued key. The form then only ever sends
// an excluded key the node's data already had when read back from the DB
// (and the gateway refuses that save, as it should); it never makes one up.

// Seed the node-edit form from the node's data, falling back to each spec
// property's default. Moved from GenericNode.tsx.
export function seedValues(
    data: FlowNodeData,
    spec: NodeSpec,
): Record<string, unknown> {
    const d = data as unknown as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const prop of spec.properties) {
        if (isCcpExcluded(prop)) continue;
        out[prop.name] = d[prop.name] ?? prop.default ?? undefined;
    }
    return out;
}

// Build initial node data from spec defaults. Moved from useWorkflowState.ts.
export function buildDataFromSpec(spec: NodeSpec): Record<string, unknown> {
    const data: Record<string, unknown> = {};
    for (const prop of spec.properties) {
        if (isCcpExcluded(prop)) continue;
        if (prop.default !== undefined && prop.default !== null) {
            data[prop.name] = prop.default;
        }
    }
    return data;
}

/** Names of the properties the form edits (excluded ones are read-only notes). */
export function editablePropertyNames(spec: NodeSpec): string[] {
    return spec.properties.filter((p) => !isCcpExcluded(p)).map((p) => p.name);
}
