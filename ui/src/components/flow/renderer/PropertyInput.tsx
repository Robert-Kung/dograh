import { PlusIcon, Trash2Icon } from "lucide-react";
import { useId } from "react";

import type {
    DocumentResponseSchema,
    PropertySpec,
    RecordingResponseSchema,
    ToolResponse,
} from "@/client/types.gen";
import { DocumentSelector } from "@/components/flow/DocumentSelector";
import { MentionTextarea } from "@/components/flow/MentionTextarea";
import { RecordingSelect } from "@/components/flow/TextOrAudioInput";
import { ToolSelector } from "@/components/flow/ToolSelector";
import { CredentialSelector, UrlInput } from "@/components/http";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";

import { evaluateDisplayOptions } from "./displayOptions";

export interface RendererContext {
    tools: ToolResponse[];
    documents: DocumentResponseSchema[];
    recordings: RecordingResponseSchema[];
    /** Per-node MCP function allowlist (sibling of tool_uuids on node data). */
    mcpToolFilters?: Record<string, string[]>;
    /** Persist a new mcp_tool_filters object onto the node form values. */
    onMcpToolFiltersChange?: (next: Record<string, string[]>) => void;
}

export interface PropertyInputProps {
    spec: PropertySpec;
    value: unknown;
    onChange: (value: unknown) => void;
    context: RendererContext;
}

/**
 * Generic property dispatcher. Renders the right widget based on
 * `spec.type` and the standard label/description layout. Widgets that
 * already own their own label structure (Tool/DocumentSelector) are told
 * to suppress it via `showLabel={false}`.
 *
 * Caller is responsible for evaluating `display_options` — `PropertyInput`
 * always renders. NodeEditForm filters out hidden properties before
 * mounting them.
 */
export function PropertyInput({ spec, value, onChange, context }: PropertyInputProps) {
    switch (spec.type) {
        case "string":
            return <StringWidget spec={spec} value={value} onChange={onChange} />;
        case "number":
            return <NumberWidget spec={spec} value={value} onChange={onChange} />;
        case "boolean":
            return <BooleanWidget spec={spec} value={value} onChange={onChange} />;
        case "options":
            return <OptionsWidget spec={spec} value={value} onChange={onChange} />;
        case "multi_options":
            return <MultiOptionsWidget spec={spec} value={value} onChange={onChange} />;
        case "fixed_collection":
            return (
                <FixedCollectionWidget
                    spec={spec}
                    value={value}
                    onChange={onChange}
                    context={context}
                />
            );
        case "json":
            return <JsonWidget spec={spec} value={value} onChange={onChange} />;
        case "url":
            return <UrlWidget spec={spec} value={value} onChange={onChange} />;
        case "mention_textarea":
            return (
                <MentionWidget
                    spec={spec}
                    value={value}
                    onChange={onChange}
                    recordings={context.recordings}
                />
            );
        case "tool_refs":
            return (
                <ToolRefsWidget
                    spec={spec}
                    value={value}
                    onChange={onChange}
                    tools={context.tools}
                    mcpToolFilters={context.mcpToolFilters ?? {}}
                    onMcpToolFiltersChange={
                        context.onMcpToolFiltersChange ?? (() => {})
                    }
                />
            );
        case "document_refs":
            return (
                <DocumentRefsWidget
                    spec={spec}
                    value={value}
                    onChange={onChange}
                    documents={context.documents}
                />
            );
        case "recording_ref":
            return (
                <RecordingRefWidget
                    spec={spec}
                    value={value}
                    onChange={onChange}
                    recordings={context.recordings}
                />
            );
        case "credential_ref":
            return <CredentialRefWidget spec={spec} value={value} onChange={onChange} />;
        default: {
            const exhaustiveCheck: never = spec.type;
            return (
                <div className="text-xs text-destructive">
                    Unknown property type: {String(exhaustiveCheck)}
                </div>
            );
        }
    }
}

// ─── Layout helpers ──────────────────────────────────────────────────────

function StackedLabel({
    spec,
    htmlFor,
    descriptionId,
}: {
    spec: PropertySpec;
    /** id of the control this label names (clicking the label focuses it). */
    htmlFor?: string;
    /** id given to the description, for the control's aria-describedby. */
    descriptionId?: string;
}) {
    return (
        <>
            <Label htmlFor={htmlFor}>
                {spec.display_name}
                {spec.required && <span className="text-destructive ml-1">*</span>}
            </Label>
            {spec.description && (
                <Label id={descriptionId} className="text-xs text-muted-foreground">
                    {spec.description}
                </Label>
            )}
        </>
    );
}

/**
 * ids tying a control to its label, description and (optional) counter.
 * From useId(), not the property name: a fixed_collection repeats the same
 * sub-property names on every row (and they can match the node's own
 * fields), so name-based ids would collide.
 */
function useControlIds(spec: PropertySpec) {
    const id = `prop-${spec.name}-${useId()}`;
    return {
        id,
        descriptionId: spec.description ? `${id}-description` : undefined,
        counterId: `${id}-count`,
    };
}

// ─── Widgets ─────────────────────────────────────────────────────────────

interface WidgetProps {
    spec: PropertySpec;
    value: unknown;
    onChange: (v: unknown) => void;
}

function StringWidget({ spec, value, onChange }: WidgetProps) {
    const v = (value as string | undefined) ?? "";
    const isMultiline = spec.editor === "textarea";
    const { id, descriptionId, counterId } = useControlIds(spec);
    // Counted in code points ([...v]), the way the server's len() counts —
    // .length would count an emoji as two. Over the limit is shown, never
    // cut: the server refuses the save and says why.
    const limit = spec.max_length ?? null;
    const count = [...v].length;
    const over = limit !== null && count > limit;
    const describedBy =
        [descriptionId, limit !== null ? counterId : undefined]
            .filter(Boolean)
            .join(" ") || undefined;
    const controlProps = {
        id,
        value: v,
        placeholder: spec.placeholder ?? undefined,
        "aria-describedby": describedBy,
        "aria-invalid": over || undefined,
    };
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} htmlFor={id} descriptionId={descriptionId} />
            {isMultiline ? (
                <Textarea
                    {...controlProps}
                    onChange={(e) => onChange(e.target.value)}
                    className="min-h-[80px] max-h-[200px] resize-none"
                    style={{ overflowY: "auto" }}
                />
            ) : (
                <Input {...controlProps} onChange={(e) => onChange(e.target.value)} />
            )}
            {limit !== null && (
                <p
                    id={counterId}
                    className={`text-xs text-right ${
                        over ? "text-destructive font-medium" : "text-muted-foreground"
                    }`}
                >
                    {count} / {limit}
                    {over && ` — 超過 ${count - limit} 字`}
                </p>
            )}
            {limit !== null && (
                // Announced only when crossing the limit, not on every keystroke.
                <span className="sr-only" aria-live="polite">
                    {over ? `超過 ${limit} 字上限` : ""}
                </span>
            )}
        </div>
    );
}

function NumberWidget({ spec, value, onChange }: WidgetProps) {
    const v = (value as number | undefined) ?? "";
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <Input
                type="number"
                value={v as number | string}
                step={spec.min_value && spec.min_value < 1 ? 0.1 : 1}
                min={spec.min_value ?? undefined}
                max={spec.max_value ?? undefined}
                onChange={(e) => {
                    const next = e.target.value;
                    onChange(next === "" ? undefined : parseFloat(next));
                }}
                placeholder={spec.placeholder ?? undefined}
                className="w-32"
            />
        </div>
    );
}

function BooleanWidget({ spec, value, onChange }: WidgetProps) {
    const v = !!value;
    const { id } = useControlIds(spec);
    return (
        <div className="flex items-center space-x-2">
            <Switch id={id} checked={v} onCheckedChange={onChange} />
            <Label htmlFor={id}>{spec.display_name}</Label>
            {spec.description && (
                <Label className="text-xs text-muted-foreground ml-2">
                    {spec.description}
                </Label>
            )}
        </div>
    );
}

function OptionsWidget({ spec, value, onChange }: WidgetProps) {
    const { id, descriptionId } = useControlIds(spec);
    // An optional field with no default whose spec names the unset choice
    // (placeholder) offers it, so a value once picked can be taken back to
    // null. Opt-in: other option fields render as before.
    const unsettable = !spec.required && spec.default == null && !!spec.placeholder;
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} htmlFor={id} descriptionId={descriptionId} />
            <select
                id={id}
                aria-describedby={descriptionId}
                className="border rounded-md p-2 text-sm bg-background"
                value={(value as string | number | undefined) ?? ""}
                onChange={(e) => {
                    const raw = e.target.value;
                    if (unsettable && raw === "") {
                        onChange(null);
                        return;
                    }
                    const opt = spec.options?.find((o) => String(o.value) === raw);
                    onChange(opt?.value ?? raw);
                }}
            >
                {unsettable && <option value="">{spec.placeholder}</option>}
                {spec.options?.map((o) => (
                    <option key={String(o.value)} value={String(o.value)}>
                        {o.label}
                    </option>
                ))}
            </select>
        </div>
    );
}

function MultiOptionsWidget({ spec, value, onChange }: WidgetProps) {
    const selected = new Set(((value as unknown[]) ?? []).map((v) => String(v)));
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <div className="flex flex-col gap-1 border rounded-md p-2">
                {spec.options?.map((o) => {
                    const key = String(o.value);
                    return (
                        <label key={key} className="flex items-center gap-2 text-sm">
                            <input
                                type="checkbox"
                                checked={selected.has(key)}
                                onChange={(e) => {
                                    const next = new Set(selected);
                                    if (e.target.checked) next.add(key);
                                    else next.delete(key);
                                    onChange(
                                        spec.options
                                            ?.filter((opt) => next.has(String(opt.value)))
                                            .map((opt) => opt.value) ?? [],
                                    );
                                }}
                            />
                            {o.label}
                        </label>
                    );
                })}
            </div>
        </div>
    );
}

function FixedCollectionWidget({
    spec,
    value,
    onChange,
    context,
}: WidgetProps & { context: RendererContext }) {
    const rows = (value as Array<Record<string, unknown>> | undefined) ?? [];
    const subProps = spec.properties ?? [];

    const handleRowChange = (idx: number, propName: string, propValue: unknown) => {
        const next = rows.map((row, i) =>
            i === idx ? { ...row, [propName]: propValue } : row,
        );
        onChange(next);
    };

    const handleRemove = (idx: number) => {
        onChange(rows.filter((_, i) => i !== idx));
    };

    const handleAdd = () => {
        const blank: Record<string, unknown> = {};
        for (const p of subProps) blank[p.name] = p.default ?? undefined;
        onChange([...rows, blank]);
    };

    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <div className="space-y-2">
                {rows.map((row, idx) => (
                    <div key={idx} className="border rounded-md p-2 bg-background space-y-2">
                        <div className="flex items-start gap-2">
                            <div className="flex-1 space-y-2">
                                {subProps
                                    .filter((sub) =>
                                        evaluateDisplayOptions(sub.display_options, row),
                                    )
                                    .map((sub) => (
                                        <PropertyInput
                                            key={sub.name}
                                            spec={sub}
                                            value={row[sub.name]}
                                            onChange={(v) =>
                                                handleRowChange(idx, sub.name, v)
                                            }
                                            context={context}
                                        />
                                    ))}
                            </div>
                            <Button
                                variant="outline"
                                size="icon"
                                onClick={() => handleRemove(idx)}
                                aria-label={`Remove row ${idx + 1}`}
                            >
                                <Trash2Icon className="w-4 h-4" />
                            </Button>
                        </div>
                    </div>
                ))}
                <Button variant="outline" size="sm" className="w-fit" onClick={handleAdd}>
                    <PlusIcon className="w-4 h-4 mr-1" /> Add
                </Button>
            </div>
        </div>
    );
}

function JsonWidget({ spec, value, onChange }: WidgetProps) {
    // Render as a textarea with JSON serialization. Invalid JSON keeps the
    // raw text so the user can finish editing without losing input.
    const text = (() => {
        if (value === undefined || value === null) return "";
        if (typeof value === "string") return value;
        try {
            return JSON.stringify(value, null, 2);
        } catch {
            return String(value);
        }
    })();

    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <Textarea
                value={text}
                onChange={(e) => {
                    const raw = e.target.value;
                    try {
                        onChange(raw === "" ? undefined : JSON.parse(raw));
                    } catch {
                        // Keep raw string in state until it parses; downstream
                        // serialization picks it up as-is.
                        onChange(raw);
                    }
                }}
                placeholder={spec.placeholder ?? "{ }"}
                className="font-mono text-xs min-h-[120px]"
            />
        </div>
    );
}

function UrlWidget({ spec, value, onChange }: WidgetProps) {
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <UrlInput
                value={(value as string | undefined) ?? ""}
                onChange={onChange}
                placeholder={spec.placeholder ?? undefined}
                showValidation
            />
        </div>
    );
}

function MentionWidget({
    spec,
    value,
    onChange,
    recordings,
}: WidgetProps & { recordings: RecordingResponseSchema[] }) {
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <MentionTextarea
                value={(value as string | undefined) ?? ""}
                onChange={onChange}
                placeholder={spec.placeholder ?? undefined}
                className="min-h-[100px] max-h-[300px] resize-none overflow-y-auto"
                recordings={recordings}
            />
        </div>
    );
}

function ToolRefsWidget({
    spec,
    value,
    onChange,
    tools,
    mcpToolFilters,
    onMcpToolFiltersChange,
}: WidgetProps & {
    tools: ToolResponse[];
    mcpToolFilters: Record<string, string[]>;
    onMcpToolFiltersChange: (next: Record<string, string[]>) => void;
}) {
    return (
        <ToolSelector
            value={(value as string[] | undefined) ?? []}
            onChange={onChange}
            tools={tools}
            label={spec.display_name}
            description={spec.description}
            mcpToolFilters={mcpToolFilters}
            onMcpToolFiltersChange={onMcpToolFiltersChange}
        />
    );
}

function DocumentRefsWidget({
    spec,
    value,
    onChange,
    documents,
}: WidgetProps & { documents: DocumentResponseSchema[] }) {
    return (
        <DocumentSelector
            value={(value as string[] | undefined) ?? []}
            onChange={onChange}
            documents={documents}
            label={spec.display_name}
            description={spec.description}
        />
    );
}

function RecordingRefWidget({
    spec,
    value,
    onChange,
    recordings,
}: WidgetProps & { recordings: RecordingResponseSchema[] }) {
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <RecordingSelect
                value={(value as string | undefined) ?? ""}
                onChange={onChange}
                recordings={recordings}
            />
        </div>
    );
}

function CredentialRefWidget({ spec, value, onChange }: WidgetProps) {
    return (
        <div className="grid gap-2">
            <StackedLabel spec={spec} />
            <CredentialSelector
                value={(value as string | undefined) ?? ""}
                onChange={onChange}
                showLabel={false}
            />
        </div>
    );
}
