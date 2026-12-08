import { Fragment, useCallback } from "react";

import type { NodeSpec, PropertySpec } from "@/client/types.gen";
import { plainText } from "@/lib/ccp/denial";
import {
    CCP_EXCLUDED_GENERIC,
    type CcpExcludedNotice,
    ccpExcludedNotice,
} from "@/lib/ccp/excluded-field";

import { closedActionHint } from "./closedGreeting";
import { evaluateDisplayOptions } from "./displayOptions";
import { PropertyInput, type RendererContext } from "./PropertyInput";

export interface NodeEditFormProps {
    spec: NodeSpec;
    /** Current form values keyed by property name. */
    values: Record<string, unknown>;
    onChange: (next: Record<string, unknown>) => void;
    context: RendererContext;
    /**
     * The node's data as read back (customer-center-platform fork,
     * editor-save-publish-fix D1): an excluded property is shown — and
     * marked "this node already has it" — whenever the node carries the key,
     * whatever its value, even if its display_options say otherwise.
     */
    nodeData?: Record<string, unknown>;
}

/**
 * Generic node-edit form. Walks `spec.properties` once, evaluates each
 * property's `display_options` against current values, and renders the
 * visible properties through `<PropertyInput>`.
 *
 * Wire format compatibility: form `values` are flat (matching the wire
 * format), so `display_options` references work directly. Sub-objects from
 * grouped fields (e.g. `pre_call_fetch`) live as separate flat fields here.
 *
 * customer-center-platform fork: a property the gateway marks as excluded
 * (`extra.ccp_excluded`) is drawn in place as a read-only note — no input,
 * no value — with the gateway's role-specific copy.
 */
export function NodeEditForm({
    spec,
    values,
    onChange,
    context,
    nodeData = {},
}: NodeEditFormProps) {
    const setProp = useCallback(
        (propName: string, propValue: unknown) => {
            onChange({ ...values, [propName]: propValue });
        },
        [values, onChange],
    );

    const hint = closedActionHint(values);
    const merged = { ...nodeData, ...values };
    // Neighbouring excluded properties (the three pre_call_fetch_* fields) would
    // otherwise stack identical notes: only the first visible one carries the
    // gateway's message, and only the first one marked present carries the full
    // "already has it" copy; later ones get the short line (review U5).
    let messageShown = false;
    let fullPresentShown = false;

    return (
        <div className="grid gap-3">
            {spec.properties.map((p) => {
                const notice = ccpExcludedNotice(p);
                if (notice) {
                    const present = Object.hasOwn(nodeData, p.name);
                    if (!present && !evaluateDisplayOptions(p.display_options, merged)) {
                        return null;
                    }
                    const showMessage = !messageShown;
                    const fullPresent = present && !fullPresentShown;
                    messageShown = true;
                    fullPresentShown ||= present;
                    return (
                        <ExcludedFieldNote
                            key={p.name}
                            spec={p}
                            notice={notice}
                            showMessage={showMessage}
                            present={present ? (fullPresent ? "full" : "short") : null}
                        />
                    );
                }
                if (!evaluateDisplayOptions(p.display_options, values)) return null;
                return (
                    <Fragment key={p.name}>
                        <PropertyInput
                            spec={p}
                            value={values[p.name]}
                            onChange={(v) => setProp(p.name, v)}
                            context={context}
                        />
                        {p.name === "closed_action" && hint && (
                            <p role="status" className="text-xs text-destructive">
                                {hint}
                            </p>
                        )}
                    </Fragment>
                );
            })}
        </div>
    );
}

/**
 * Read-only note for an excluded property. Same look as the deployment-layer
 * block in TransferCallToolConfig: neither role can change it, so it is not
 * styled as an error or a warning, and nothing in it looks like an input.
 * The title row is the upstream display_name (plain text); everything else
 * is the gateway's copy, already plain-texted and capped.
 */
function ExcludedFieldNote({
    spec,
    notice,
    showMessage,
    present,
}: {
    spec: PropertySpec;
    notice: CcpExcludedNotice;
    /** False for a later neighbour: the gateway's message is already on screen. */
    showMessage: boolean;
    /** The node carries the key: full copy on the first such note, short line after. */
    present: "full" | "short" | null;
}) {
    return (
        <div
            role="note"
            data-ccp-excluded-field={spec.name}
            className="grid gap-1 rounded-lg border px-3 py-2"
        >
            <div className="flex items-center justify-between gap-2">
                <span className="text-sm">{plainText(spec.display_name, 80)}</span>
                <span className="text-xs text-muted-foreground">{notice.title}</span>
            </div>
            {showMessage && <p className="text-xs text-muted-foreground">{notice.message}</p>}
            {present && (
                <p className="text-sm font-medium">
                    {present === "full" ? notice.presentMessage : CCP_EXCLUDED_GENERIC.presentMessage}
                </p>
            )}
        </div>
    );
}
