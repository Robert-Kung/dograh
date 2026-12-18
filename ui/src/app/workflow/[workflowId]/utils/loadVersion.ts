// Loading a saved version into the editor store: first load and the
// customer-center-platform fork's reload after a rollback / discard
// (g2-single-source-console review G12／G13) share one normalisation and one
// store reset, so a reload leaves no undo history, validation marks,
// configurations or dictionary of the version it replaced.

import type { NodeSpec } from "@/client/types.gen";
import type { FlowEdge, FlowNode } from "@/components/flow/types";
import { DEFAULT_WORKFLOW_CONFIGURATIONS, type WorkflowConfigurations } from "@/types/workflow-configurations";

import type { useWorkflowStore } from "../stores/workflowStore";

// Look up the spec default for `allow_interrupt`. Used as a load-time
// fallback for older saved workflows whose nodes lack the field.
export function specAllowInterrupt(
    type: string,
    bySpecName: Map<string, NodeSpec>,
): boolean | undefined {
    const prop = bySpecName.get(type)?.properties.find((p) => p.name === "allow_interrupt");
    return prop?.default as boolean | undefined;
}

/** Saved nodes as the editor shows them: no stale `invalid` mark, and
 *  `allow_interrupt` defaulted from the spec when the saved node lacks it. */
export function normalizeLoadedNodes(nodes: FlowNode[], bySpecName: Map<string, NodeSpec>): FlowNode[] {
    return nodes.map((node) => ({
        ...node,
        data: {
            ...node.data,
            invalid: false,
            allow_interrupt:
                node.data.allow_interrupt !== undefined
                    ? node.data.allow_interrupt
                    : (specAllowInterrupt(node.type, bySpecName) ?? false),
        },
    }));
}

/** The parts of a version row the editor loads. */
export interface LoadableVersion {
    workflow_json: { nodes?: unknown[]; edges?: unknown[] };
    workflow_configurations: Record<string, unknown> | null;
    template_context_variables: Record<string, string> | null;
}

type WorkflowStoreState = ReturnType<typeof useWorkflowStore.getState>;

/** Replace the editor's content with `version` in one store reset: history,
 *  dirty flag, validation errors, configurations (defaults when the version has
 *  none), dictionary and template variables all come from that version. */
export function loadVersionIntoStore(
    store: Pick<WorkflowStoreState, "initializeWorkflow" | "workflowName">,
    workflowId: number,
    version: LoadableVersion,
    bySpecName: Map<string, NodeSpec>,
): void {
    const configurations =
        (version.workflow_configurations as WorkflowConfigurations | null) ?? DEFAULT_WORKFLOW_CONFIGURATIONS;
    store.initializeWorkflow(
        workflowId,
        store.workflowName,
        normalizeLoadedNodes((version.workflow_json.nodes ?? []) as FlowNode[], bySpecName),
        (version.workflow_json.edges ?? []) as FlowEdge[],
        version.template_context_variables ?? {},
        configurations,
        configurations.dictionary ?? "",
    );
}
