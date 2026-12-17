"use client";

import { formatDistanceToNow } from "date-fns";
import { FileText, LoaderCircle, X } from "lucide-react";
import { useEffect, useState } from "react";

import {
    AlertDialog,
    AlertDialogCancel,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import type { CcpAccess } from "@/lib/ccp/access-rules";
import {
    BACKFILL_SNAPSHOT_MARK,
    canRollbackTo,
    type ConfirmCopy,
    DISCARD_LABEL,
    discardConfirmCopy,
    isBackfilled,
    isDiscardableDraft,
    metaFor,
    ROLLBACK_LABEL,
    rollbackConfirmCopy,
    versionActionsVisible,
    type VersionMeta,
} from "@/lib/ccp/versioning";

export interface WorkflowVersion {
    id: number;
    version_number: number;
    status: string;
    created_at: string;
    published_at: string | null;
    workflow_json: { nodes?: unknown[]; edges?: unknown[]; viewport?: unknown };
    workflow_configurations: Record<string, unknown> | null;
    template_context_variables: Record<string, string> | null;
}

interface VersionHistoryPanelProps {
    isOpen: boolean;
    onClose: () => void;
    versions: WorkflowVersion[];
    loading: boolean;
    activeVersionId: number | null;
    onSelectVersion: (version: WorkflowVersion) => void;
    hasMore: boolean;
    loadingMore: boolean;
    onLoadMore: () => void;
    // customer-center-platform fork（g2-single-source-console D10）：回退與捨棄草稿。
    // 入口只對已確認的實施方、且版本中繼資料已載入時呈現（`versionActionsVisible`）。
    access: CcpAccess;
    meta: VersionMeta | null;
    onRollback: (version: WorkflowVersion) => Promise<void>;
    onDiscardDraft: (draft: WorkflowVersion) => Promise<void>;
}

type PendingAction =
    | { kind: "rollback"; version: WorkflowVersion; copy: ConfirmCopy }
    | { kind: "discard"; version: WorkflowVersion; copy: ConfirmCopy };

const statusLabel: Record<string, string> = {
    draft: "Draft",
    published: "Published",
    archived: "Archived",
};

const statusColor: Record<string, string> = {
    draft: "bg-yellow-500/20 text-yellow-400 border-yellow-500/30",
    published: "bg-green-500/20 text-green-400 border-green-500/30",
    archived: "bg-gray-500/20 text-gray-400 border-gray-500/30",
};

export const VersionHistoryPanel = ({
    isOpen,
    onClose,
    versions,
    loading,
    activeVersionId,
    onSelectVersion,
    hasMore,
    loadingMore,
    onLoadMore,
    access,
    meta,
    onRollback,
    onDiscardDraft,
}: VersionHistoryPanelProps) => {
    const [pending, setPending] = useState<PendingAction | null>(null);
    const [busy, setBusy] = useState(false);
    const actionsVisible = versionActionsVisible(access, meta);
    const draftRow = versions.find((v) => v.id === meta?.draft_id && v.status === "draft") ?? null;

    const askRollback = (version: WorkflowVersion) => {
        const draftId = meta?.draft_id ?? null;
        setPending({
            kind: "rollback",
            version,
            copy: rollbackConfirmCopy({
                targetVersionNumber: version.version_number,
                draft: draftId === null ? null : { id: draftId, versionNumber: draftRow?.version_number ?? null },
                toolWorkflowCount: meta?.transfer_tool_workflow_count ?? null,
                differingFields: metaFor(meta, version.id)?.differing_fields ?? null,
            }),
        });
    };

    const askDiscard = (version: WorkflowVersion) => {
        setPending({ kind: "discard", version, copy: discardConfirmCopy(version.version_number) });
    };

    const confirmPending = async () => {
        if (!pending || busy) return;
        const action = pending;
        setBusy(true);
        setPending(null);
        try {
            if (action.kind === "rollback") await onRollback(action.version);
            else await onDiscardDraft(action.version);
        } finally {
            setBusy(false);
        }
    };

    useEffect(() => {
        const handleKeyDown = (event: KeyboardEvent) => {
            if (event.key === "Escape" && isOpen) {
                onClose();
            }
        };
        document.addEventListener("keydown", handleKeyDown);
        return () => document.removeEventListener("keydown", handleKeyDown);
    }, [isOpen, onClose]);

    return (
        <div
            className={`fixed z-51 right-0 top-0 h-full w-80 bg-[#1a1a1a] border-l border-[#2a2a2a] shadow-lg transform transition-transform duration-300 ease-in-out ${
                isOpen ? "translate-x-0" : "translate-x-full"
            }`}
        >
            <div className="p-4 h-full overflow-y-auto">
                <div className="flex justify-between items-center mb-6">
                    <h2 className="text-lg font-semibold text-white">
                        Version History
                    </h2>
                    <Button
                        variant="ghost"
                        size="icon"
                        onClick={onClose}
                        className="text-gray-400 hover:text-white hover:bg-[#2a2a2a]"
                    >
                        <X className="w-5 h-5" />
                    </Button>
                </div>

                {loading ? (
                    <div className="flex items-center justify-center py-12">
                        <LoaderCircle className="w-6 h-6 text-gray-400 animate-spin" />
                    </div>
                ) : versions.length === 0 ? (
                    <p className="text-sm text-gray-500 text-center py-8">
                        No versions found.
                    </p>
                ) : (
                    <div className="space-y-2">
                        {versions.map((version) => {
                            const isActive = version.id === activeVersionId;
                            const date = version.published_at || version.created_at;
                            const showRollback = actionsVisible && canRollbackTo(version);
                            const showDiscard = actionsVisible && isDiscardableDraft(version, meta);
                            return (
                                <div
                                    key={version.id}
                                    data-ccp-version-row={version.version_number}
                                    className={`rounded-lg border transition-colors ${
                                        isActive
                                            ? "border-teal-500/50 bg-teal-500/10"
                                            : "border-[#2a2a2a] bg-[#222] hover:bg-[#2a2a2a]"
                                    }`}
                                >
                                    <button
                                        onClick={() => onSelectVersion(version)}
                                        className="w-full text-left p-3 cursor-pointer"
                                    >
                                        <div className="flex items-center justify-between mb-1.5">
                                            <div className="flex items-center gap-2">
                                                <FileText className="w-4 h-4 text-gray-400" />
                                                <span className="text-sm font-medium text-white">
                                                    v{version.version_number}
                                                </span>
                                            </div>
                                            {version.status !== "archived" && (
                                                <span
                                                    className={`text-xs px-2 py-0.5 rounded-full border ${
                                                        statusColor[version.status] ?? ""
                                                    }`}
                                                >
                                                    {statusLabel[version.status] ?? version.status}
                                                </span>
                                            )}
                                        </div>
                                        <p className="text-xs text-gray-500">
                                            {formatDistanceToNow(new Date(date), {
                                                addSuffix: true,
                                            })}
                                        </p>
                                        {isBackfilled(meta, version.id) && (
                                            <p className="mt-1 text-xs text-amber-400" data-ccp-backfill-mark="true">
                                                {BACKFILL_SNAPSHOT_MARK}
                                            </p>
                                        )}
                                    </button>
                                    {(showRollback || showDiscard) && (
                                        <div className="flex justify-end gap-2 px-3 pb-3">
                                            {showRollback && (
                                                <Button
                                                    size="sm"
                                                    variant="outline"
                                                    disabled={busy}
                                                    data-ccp-version-action="rollback"
                                                    onClick={() => askRollback(version)}
                                                >
                                                    {ROLLBACK_LABEL}
                                                </Button>
                                            )}
                                            {showDiscard && (
                                                <Button
                                                    size="sm"
                                                    variant="destructive"
                                                    disabled={busy}
                                                    data-ccp-version-action="discard"
                                                    onClick={() => askDiscard(version)}
                                                >
                                                    {DISCARD_LABEL}
                                                </Button>
                                            )}
                                        </div>
                                    )}
                                </div>
                            );
                        })}
                        {hasMore && (
                            <Button
                                variant="ghost"
                                onClick={onLoadMore}
                                disabled={loadingMore}
                                className="w-full text-sm text-gray-300 hover:text-white hover:bg-[#2a2a2a]"
                            >
                                {loadingMore ? (
                                    <LoaderCircle className="w-4 h-4 animate-spin" />
                                ) : (
                                    "Load more"
                                )}
                            </Button>
                        )}
                    </div>
                )}
            </div>
            <AlertDialog open={pending !== null} onOpenChange={(open) => { if (!open) setPending(null); }}>
                {/* 面板是 z-51，確認框要在它之上。 */}
                <AlertDialogContent className="z-[60]">
                    <AlertDialogHeader>
                        <AlertDialogTitle>{pending?.copy.title}</AlertDialogTitle>
                        <AlertDialogDescription asChild>
                            <div className="space-y-2">
                                {pending?.copy.lines.map((line) => <p key={line}>{line}</p>)}
                            </div>
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>取消</AlertDialogCancel>
                        <Button
                            variant={pending?.kind === "discard" ? "destructive" : "default"}
                            onClick={confirmPending}
                        >
                            {pending?.copy.confirmLabel}
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </div>
    );
};
