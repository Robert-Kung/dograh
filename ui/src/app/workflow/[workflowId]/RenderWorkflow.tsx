import '@xyflow/react/dist/style.css';

import {
    Background,
    BackgroundVariant,
    Panel,
    ReactFlow,
} from "@xyflow/react";
import { BrushCleaning, Maximize2, Minus, Plus, Settings } from 'lucide-react';
import { useRouter } from 'next/navigation';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';

import { createWorkflowDraftApiV1WorkflowWorkflowIdCreateDraftPost, discardDraftApiV1CcpWorkflowsWorkflowIdDraftDiscardPost, getVersionMetaApiV1CcpWorkflowsWorkflowIdVersionMetaGet, getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet, listDocumentsApiV1KnowledgeBaseDocumentsGet, listRecordingsApiV1WorkflowRecordingsGet, listToolsApiV1ToolsGet, rollbackVersionApiV1CcpWorkflowsWorkflowIdVersionsDefinitionIdRollbackPost } from '@/client';
import type { DocumentResponseSchema, RecordingResponseSchema, ToolResponse } from '@/client/types.gen';
import { useNodeSpecs } from "@/components/flow/renderer";
import { FlowEdge, FlowNode, NodeType } from "@/components/flow/types";
import { Button } from '@/components/ui/button';
import { Sheet, SheetContent } from '@/components/ui/sheet';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';
import { useOnboarding } from '@/context/OnboardingContext';
// customer-center-platform fork（母 repo W2d task 2.2）：app 層唯讀訊號。
import { useCcpAccess, useCcpReadOnly } from '@/lib/ccp/access';
// customer-center-platform fork（g2-single-source-console D10）：版本回退與捨棄草稿。
import { loadVersionMeta, mergeVersionMeta, type PublishTarget, RELOAD_FAILED_NOTICE, rollbackQuery, runDiscard, runRollback, type VersionMeta } from '@/lib/ccp/versioning';
import { WorkflowConfigurations } from '@/types/workflow-configurations';

import AddNodePanel from "../../../components/flow/AddNodePanel";
import CustomEdge from "../../../components/flow/edges/CustomEdge";
import { GenericNode } from "../../../components/flow/nodes/GenericNode";
import { PhoneCallDialog } from './components/PhoneCallDialog';
import { VersionHistoryPanel, WorkflowVersion } from './components/VersionHistoryPanel';
import type { WorkflowRuntimeNodeTransition } from './components/workflow-tester/types';
import { WorkflowEditorHeader } from "./components/WorkflowEditorHeader";
import { WorkflowTesterPanel } from './components/WorkflowTesterPanel';
import { WorkflowProvider } from "./contexts/WorkflowContext";
import { useWorkflowState } from "./hooks/useWorkflowState";
import { useWorkflowStore } from './stores/workflowStore';
import { layoutNodes } from './utils/layoutNodes';
import { loadVersionIntoStore } from './utils/loadVersion';

const edgeTypes = {
    custom: CustomEdge,
};

const VERSIONS_PAGE_SIZE = 10;

/** 版本清單第一頁的讀取結果：`ok:false`＝清單或連線失敗（g2 review U3）。 */
type FetchVersionsResult =
    | { ok: true; current: WorkflowVersion | undefined; meta: VersionMeta | null }
    | { ok: false };

interface RenderWorkflowProps {
    initialWorkflowName: string;
    workflowId: number;
    workflowUuid?: string;
    initialTotalRuns?: number | null;
    openTesterOnLoad?: boolean;
    initialFlow?: {
        nodes: FlowNode[];
        edges: FlowEdge[];
        viewport: {
            x: number;
            y: number;
            zoom: number;
        };
    };
    initialTemplateContextVariables?: Record<string, string>;
    initialWorkflowConfigurations?: WorkflowConfigurations;
    initialVersionNumber?: number | null;
    initialVersionStatus?: string | null;
    user: { id: string; email?: string };
}

function RenderWorkflow({
    initialWorkflowName,
    workflowId,
    workflowUuid,
    initialTotalRuns,
    openTesterOnLoad = false,
    initialFlow,
    initialTemplateContextVariables,
    initialWorkflowConfigurations,
    initialVersionNumber,
    initialVersionStatus,
    user,
}: RenderWorkflowProps) {
    const router = useRouter();
    const { specs, bySpecName } = useNodeSpecs();
    const { hasCompletedAction } = useOnboarding();
    const [isPhoneCallDialogOpen, setIsPhoneCallDialogOpen] = useState(false);
    const [isVersionPanelOpen, setIsVersionPanelOpen] = useState(false);
    const [isTesterRailOpen, setIsTesterRailOpen] = useState(true);
    const [isTesterSheetOpen, setIsTesterSheetOpen] = useState(false);
    const [isDesktopViewport, setIsDesktopViewport] = useState(false);
    const [versions, setVersions] = useState<WorkflowVersion[]>([]);
    const [versionsLoading, setVersionsLoading] = useState(false);
    const [versionsLoadingMore, setVersionsLoadingMore] = useState(false);
    const [versionsHasMore, setVersionsHasMore] = useState(false);
    const [activeVersionId, setActiveVersionId] = useState<number | null>(null);
    const [versionMeta, setVersionMeta] = useState<VersionMeta | null>(null);
    const hasAutoOpenedTester = useRef(false);
    // Version info that updates immediately from the GET/save/publish responses.
    const [currentVersionNumber, setCurrentVersionNumber] = useState<number | null>(initialVersionNumber ?? null);
    const [currentVersionStatus, setCurrentVersionStatus] = useState<string | null>(initialVersionStatus ?? null);
    const versionsFetched = useRef(false);
    const [documents, setDocuments] = useState<DocumentResponseSchema[] | undefined>(undefined);
    const [tools, setTools] = useState<ToolResponse[] | undefined>(undefined);
    const [recordings, setRecordings] = useState<RecordingResponseSchema[]>([]);
    const [activeRuntimeNodeId, setActiveRuntimeNodeId] = useState<string | null>(null);
    // customer-center-platform fork（g2 review U3）：回退／捨棄後未能載入新版本——
    // 編輯器內容已不是伺服器的目前版本，所有存檔路徑停用，直到重新整理頁面。
    const [editorStale, setEditorStale] = useState(false);

    const {
        rfInstance,
        nodes,
        edges,
        isAddNodePanelOpen,
        workflowName,
        isDirty,
        workflowValidationErrors,
        ccpValidationUnavailable,
        templateContextVariables,
        setNodes,
        setEdges,
        setIsDirty,
        setIsAddNodePanelOpen,
        handleNodeSelect,
        saveWorkflow,
        workflowConfigurations,
        saveWorkflowConfigurations,
        onConnect,
        onEdgesChange,
        onNodesChange,
        applyWorkflowErrors,
    } = useWorkflowState({
        initialWorkflowName,
        workflowId,
        initialFlow,
        initialTemplateContextVariables,
        initialWorkflowConfigurations,
        user,
        saveBlocked: editorStale,
    });

    // Single generic component for every node type. Seed with core node types
    // so the initial render is stable before specs load, then merge in any
    // spec-defined or already-present node types so plugin integrations like
    // Tuner render without extra React registrations.
    const nodeTypes = useMemo(() => {
        const typeNames = new Set<string>([
            ...Object.values(NodeType),
            ...specs.map((spec) => spec.name),
            ...nodes.map((node) => node.type),
            ...(initialFlow?.nodes ?? []).map((node) => node.type),
        ]);
        return Object.fromEntries(
            Array.from(typeNames).map((typeName) => [typeName, GenericNode]),
        );
    }, [initialFlow?.nodes, nodes, specs]);

    // Derive hasDraft from the current version status
    const hasDraft = currentVersionStatus === "draft";

    // Fetch the first page of workflow versions, optionally forcing a refresh.
    // Pagination keeps the panel snappy when a workflow has accumulated a long
    // history — `workflow_json` is shipped per row, so loading hundreds at once
    // is expensive on the wire.
    const fetchVersionMeta = useCallback((offset: number) => loadVersionMeta(() =>
        getVersionMetaApiV1CcpWorkflowsWorkflowIdVersionMetaGet({
            path: { workflow_id: workflowId },
            query: { limit: VERSIONS_PAGE_SIZE, offset },
        })), [workflowId]);

    const fetchVersions = useCallback(async (force = false): Promise<FetchVersionsResult> => {
        if (versionsFetched.current && !force) return { ok: true, current: undefined, meta: null };
        setVersionsLoading(true);
        try {
            const [response, meta] = await Promise.all([
                getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet({
                    path: { workflow_id: workflowId },
                    query: { limit: VERSIONS_PAGE_SIZE, offset: 0 },
                }),
                fetchVersionMeta(0),
            ]);
            setVersionMeta(meta);
            const data = response.data as WorkflowVersion[] | undefined;
            // customer-center-platform fork（g2 review U3）：SDK 遇錯不 throw，清單
            // 取不到要回報失敗，不能當成「沒有目前版本」。
            if (response.error || !data) return { ok: false };
            setVersions(data);
            setVersionsHasMore(data.length === VERSIONS_PAGE_SIZE);
            // Set active version to draft if exists, else published.
            // Both live on the newest page so the first fetch always sees them.
            const current = data.find((v) => v.status === "draft") ?? data.find((v) => v.status === "published");
            if (current) {
                setActiveVersionId(current.id);
                setCurrentVersionNumber(current.version_number);
                setCurrentVersionStatus(current.status);
            }
            versionsFetched.current = true;
            return { ok: true, current, meta };
        } catch (error) {
            console.error('Failed to fetch workflow versions:', error);
            return { ok: false };
        } finally {
            setVersionsLoading(false);
        }
    }, [workflowId, fetchVersionMeta]);

    const handleLoadMoreVersions = useCallback(async () => {
        if (versionsLoadingMore || !versionsHasMore) return;
        setVersionsLoadingMore(true);
        try {
            const [response, meta] = await Promise.all([
                getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet({
                    path: { workflow_id: workflowId },
                    query: { limit: VERSIONS_PAGE_SIZE, offset: versions.length },
                }),
                fetchVersionMeta(versions.length),
            ]);
            setVersionMeta((prev) => mergeVersionMeta(prev, meta));
            const data = response.data as WorkflowVersion[] | undefined;
            if (data) {
                setVersions((prev) => [...prev, ...data]);
                setVersionsHasMore(data.length === VERSIONS_PAGE_SIZE);
            }
        } finally {
            setVersionsLoadingMore(false);
        }
    }, [workflowId, versions.length, versionsLoadingMore, versionsHasMore, fetchVersionMeta]);

    const handleOpenVersionPanel = useCallback(() => {
        setIsVersionPanelOpen(true);
        void fetchVersions().then((result) => {
            if (!result.ok) {
                toast.error('版本清單載入失敗', {
                    id: `ccp-versions-load-failed:${workflowId}`,
                    description: '請稍後再開一次版本面板。',
                });
            }
        });
    }, [fetchVersions, workflowId]);

    const handleSelectVersion = useCallback((version: WorkflowVersion) => {
        setActiveVersionId(version.id);
        const wfJson = version.workflow_json;
        const flowNodes = (wfJson.nodes ?? []) as FlowNode[];
        const flowEdges = (wfJson.edges ?? []) as FlowEdge[];

        // Update the Zustand store directly instead of rfInstance.current.setNodes().
        // This keeps data flow unidirectional (store → props → ReactFlow) and avoids
        // xyflow's d3 event handlers interfering with React's event delegation.
        // The key={activeVersionId} on <ReactFlow> forces a clean remount.
        setNodes(flowNodes);
        setEdges(flowEdges);
        // Never mark dirty when switching versions — historical versions are
        // read-only, and loading the draft is restoring the saved state.
        setIsDirty(false);
        setIsVersionPanelOpen(false);
    }, [setNodes, setEdges, setIsDirty]);

    // Determine if we are viewing a historical (non-current) version.
    // The "current" version is the draft if one exists, otherwise the published version.
    // Anything else (archived, or published while a draft exists) is historical.
    const isViewingHistoricalVersion = useMemo(() => {
        if (!activeVersionId || versions.length === 0) return false;
        const activeVersion = versions.find((v) => v.id === activeVersionId);
        if (!activeVersion) return false;
        if (activeVersion.status === "draft") return false;
        if (activeVersion.status === "published" && !hasDraft) return false;
        return true;
    }, [activeVersionId, versions, hasDraft]);

    // customer-center-platform fork（母 repo W2d task 2.2／2.2b）。
    //
    // 編輯器有**兩個**互相獨立的唯讀來源：看歷史版本（上游既有），以及角色訊號說
    // 這個人不能寫（本平台新增；訊號不可得時也算）。所有互動旗標、守門式與鍵盤捷徑
    // 一律讀這個 OR 之後的值——只改下面 context 的 `readOnly` 一處是不夠的：
    // 拖節點、連線、Backspace 刪、Add node 面板今天全部**直接**讀
    // `isViewingHistoricalVersion`，主管會變成「改得動但存不了」，比「按了報錯」更糟。
    //
    // `isViewingHistoricalVersion` 本身保留給**版本**語意的地方（回到草稿、版本標籤、
    // 測試器的「先回草稿」提示），那些文案對唯讀角色講不通。
    const ccpReadOnly = useCcpReadOnly();
    const ccpAccess = useCcpAccess();
    const isReadOnly = ccpReadOnly || isViewingHistoricalVersion || editorStale;

    useEffect(() => {
        if (!isViewingHistoricalVersion) {
            return;
        }
        setActiveRuntimeNodeId(null);
    }, [isViewingHistoricalVersion]);

    // Return to the draft version, creating one from published if needed
    const handleBackToDraft = useCallback(async () => {
        const existingDraft = versions.find((v) => v.status === "draft");
        if (existingDraft) {
            handleSelectVersion(existingDraft);
            return;
        }

        // No draft exists — ask the backend to create one from published
        //
        // customer-center-platform fork（母 repo W2d task 3.4f）：
        // `POST /workflow/{id}/create-draft` 帶 `roles: [implementer]` ⇒ 對主管 403，
        // 而這裡原本無 try/catch：403 時 `response.data` 是 undefined、整個 `if (draft)`
        // 區塊跳過，**畫面零反應**。呈現面的按鈕已於 header 停用（② 桶），這裡是
        // 「按鈕以外的路徑」也走不到假成功的第二道：拒絕時直接返回，由 3.0 的兜底
        // 說出理由（文案的正本在閘門）。
        if (ccpReadOnly) return;
        const response = await createWorkflowDraftApiV1WorkflowWorkflowIdCreateDraftPost({
            path: { workflow_id: workflowId },
        });
        const draft = response.data;
        if (draft) {
            setCurrentVersionNumber(draft.version_number);
            setCurrentVersionStatus(draft.status);
            // Load draft nodes/edges via the Zustand store (same approach as handleSelectVersion)
            const flowNodes = (draft.workflow_json?.nodes ?? []) as FlowNode[];
            const flowEdges = (draft.workflow_json?.edges ?? []) as FlowEdge[];
            setNodes(flowNodes);
            setEdges(flowEdges);
            setActiveVersionId(draft.id);
            setIsDirty(false);
            // Refresh the version list so the new draft appears
            fetchVersions(true);
        }
    }, [versions, handleSelectVersion, workflowId, setNodes, setEdges, setIsDirty, fetchVersions, ccpReadOnly]);

    // After a successful publish, refresh the version list and update status
    const handlePublished = useCallback(() => {
        setCurrentVersionStatus("published");
        fetchVersions(true);
    }, [fetchVersions]);

    // customer-center-platform fork（g2-single-source-console D10）：回退與捨棄成功後，
    // 伺服器端的目前版本已換成已發布版（workflows 表三欄也還原），編輯器跟著載入它。
    // 一次重設 store（review G12／G13）：undo 歷史、錯誤標示、設定（沒有時用預設）、
    // 字典、範本變數都換成新版本的，節點正規化與首次載入相同——否則 Ctrl+Z 會叫回
    // 已捨棄的草稿，存檔時把舊值寫回去。載入不了就停用存檔並持久提示（review U3）。
    const reloadCurrentVersion = useCallback(async () => {
        const result = await fetchVersions(true);
        if (!result.ok || !result.current) {
            setEditorStale(true);
            toast.error(RELOAD_FAILED_NOTICE, {
                id: `ccp-reload-failed:${workflowId}`,
                duration: Infinity,
            });
            return;
        }
        loadVersionIntoStore(useWorkflowStore.getState(), workflowId, result.current, bySpecName);
        setEditorStale(false);
    }, [fetchVersions, workflowId, bySpecName]);

    // 發布前向伺服器確認編輯器載入的草稿仍是目前草稿，並取得附帶工具設定的揭露（G4／G11）。
    const resolvePublishTarget = useCallback(async (): Promise<PublishTarget | null> => {
        const result = await fetchVersions(true);
        return result.ok ? { current: result.current, meta: result.meta } : null;
    }, [fetchVersions]);

    const handlePublishStale = useCallback(() => { void reloadCurrentVersion(); }, [reloadCurrentVersion]);

    const handleRollback = useCallback((version: WorkflowVersion) => runRollback({
        workflowId,
        targetVersionNumber: version.version_number,
        rollback: () => rollbackVersionApiV1CcpWorkflowsWorkflowIdVersionsDefinitionIdRollbackPost({
            path: { workflow_id: workflowId, definition_id: version.id },
            query: rollbackQuery(versionMeta?.draft_id ?? null),
        }),
        toast,
        onRolledBack: () => { void reloadCurrentVersion(); },
        onFailed: () => { void fetchVersions(true); },
    }), [workflowId, versionMeta, reloadCurrentVersion, fetchVersions]);

    const handleDiscardDraft = useCallback((draft: WorkflowVersion) => runDiscard({
        workflowId,
        discard: () => discardDraftApiV1CcpWorkflowsWorkflowIdDraftDiscardPost({
            path: { workflow_id: workflowId },
            query: { expected_draft_id: draft.id },
        }),
        toast,
        onDiscarded: () => { void reloadCurrentVersion(); },
        onFailed: () => { void fetchVersions(true); },
    }), [workflowId, reloadCurrentVersion, fetchVersions]);

    // Compute version label for the header.
    // Uses currentVersionNumber/Status which update immediately from save responses,
    // falling back to the versions list for history navigation.
    const activeVersionLabel = useMemo(() => {
        // When viewing a version from the history panel, use the versions list
        if (activeVersionId && versions.length > 0) {
            const v = versions.find((ver) => ver.id === activeVersionId);
            if (v) {
                const statusSuffix = v.status === "draft" ? " (Draft)" : v.status === "published" ? " (Published)" : "";
                return `v${v.version_number}${statusSuffix}`;
            }
        }
        // Otherwise use the immediately-available version info from save responses
        if (currentVersionNumber != null) {
            const statusSuffix = currentVersionStatus === "draft" ? " (Draft)" : currentVersionStatus === "published" ? " (Published)" : "";
            return `v${currentVersionNumber}${statusSuffix}`;
        }
        return undefined;
    }, [activeVersionId, versions, currentVersionNumber, currentVersionStatus]);

    const testerDisabledReason = useMemo(() => {
        if (isViewingHistoricalVersion) {
            return "Return to the draft before starting a new test session.";
        }
        if (isDirty) {
            return "Save the latest draft before testing so the session uses the workflow you are looking at.";
        }
        if (workflowValidationErrors.length > 0) {
            return "Resolve the current validation errors before starting another test.";
        }
        return null;
    }, [isDirty, isViewingHistoricalVersion, workflowValidationErrors.length]);

    const handleOpenTester = useCallback(() => {
        if (window.innerWidth >= 1280) {
            setIsTesterRailOpen(true);
            return;
        }
        setIsTesterSheetOpen(true);
    }, []);

    const shouldShowWebCallOnboarding = useMemo(() => {
        return (initialTotalRuns ?? 0) === 0 && !hasCompletedAction('web_call_started');
    }, [hasCompletedAction, initialTotalRuns]);

    useEffect(() => {
        const syncViewport = () => {
            setIsDesktopViewport(window.innerWidth >= 1280);
        };

        syncViewport();
        window.addEventListener('resize', syncViewport);
        return () => window.removeEventListener('resize', syncViewport);
    }, []);

    useEffect(() => {
        if (hasAutoOpenedTester.current || !openTesterOnLoad || !shouldShowWebCallOnboarding || testerDisabledReason) {
            return;
        }

        handleOpenTester();
        hasAutoOpenedTester.current = true;
    }, [handleOpenTester, openTesterOnLoad, shouldShowWebCallOnboarding, testerDisabledReason]);

    // Fetch documents, tools, and recordings once for the entire workflow
    useEffect(() => {
        const fetchData = async () => {
            try {
                // Fetch documents
                const documentsResponse = await listDocumentsApiV1KnowledgeBaseDocumentsGet({
                    query: { limit: 100 },
                });
                if (documentsResponse.data) {
                    setDocuments(documentsResponse.data.documents);
                }

                // Fetch tools
                const toolsResponse = await listToolsApiV1ToolsGet({});
                if (toolsResponse.data) {
                    setTools(toolsResponse.data);
                }

                // Fetch org-level recordings
                try {
                    const recordingsResponse = await listRecordingsApiV1WorkflowRecordingsGet({
                        query: {},
                    });
                    if (recordingsResponse.data) {
                        setRecordings(recordingsResponse.data.recordings);
                    }
                } catch {
                    // Recordings API may not be available yet; silently ignore
                }
            } catch (error) {
                console.error('Failed to fetch documents and tools:', error);
            }
        };

        fetchData();
    }, [workflowId]);

    // Memoize defaultEdgeOptions to prevent unnecessary re-renders
    const defaultEdgeOptions = useMemo(() => ({
        animated: true,
        type: "custom"
    }), []);

    const displayNodes = useMemo(
        () =>
            nodes.map((node) =>
                node.id === activeRuntimeNodeId
                    ? {
                          ...node,
                          data: {
                              ...node.data,
                              runtime_active: true,
                          },
                      }
                    : node,
            ),
        [activeRuntimeNodeId, nodes],
    );

    const handleRuntimeNodeTransition = useCallback(
        (transition: WorkflowRuntimeNodeTransition) => {
            const nodeId = transition.nodeId;
            const instance = rfInstance.current;
            if (!nodeId || !instance) {
                return;
            }

            setActiveRuntimeNodeId(nodeId);

            if (!instance.viewportInitialized) {
                return;
            }

            void instance.fitView({
                nodes: [{ id: nodeId }],
                duration: 350,
                padding: 0.45,
                maxZoom: 0.9,
            });
        },
        [rfInstance],
    );

    // Guard saveWorkflow so it's a no-op while the editor is read-only — either
    // because we're viewing a historical version or because the role signal says
    // this session can't write (customer-center-platform fork, W2d task 2.2b①).
    //
    // This guard covers the save paths that go through this callback: header
    // button, node edit dialogs, stale doc/tool cleanup, etc. It does **not**
    // cover Cmd/Ctrl+S — that handler lives in useWorkflowState and calls the
    // unwrapped saveWorkflow directly, so it carries its own guard. The comment
    // that used to sit here claimed this was "the single safety net that covers
    // every save path: header button, Cmd+S, node edit dialogs" — the Cmd+S half
    // of that was already false before this fork touched it (W2d task 2.2c).
    //
    // Uses the save response to immediately update version label and hasDraft.
    const guardedSaveWorkflow = useCallback(async (updateWorkflowDefinition?: boolean) => {
        if (isReadOnly) return;
        const result = await saveWorkflow(updateWorkflowDefinition);
        if (result) {
            // If the versions list has been fetched (user interacted with versioning
            // or published), refresh it so that activeVersionId points to the correct
            // version.  This is critical when a save creates a new draft from a
            // published version: without refreshing, activeVersionId would still
            // point to the old published version, causing isViewingHistoricalVersion
            // to incorrectly return true and lock the editor into read-only mode.
            if (versionsFetched.current) {
                await fetchVersions(true);
            } else {
                if (result.versionNumber != null) setCurrentVersionNumber(result.versionNumber);
                if (result.versionStatus) setCurrentVersionStatus(result.versionStatus);
            }
        }
    }, [saveWorkflow, isReadOnly, fetchVersions]);

    const renameWorkflow = useCallback(async (newName: string) => {
        // The header doesn't render the pencil until the page has mounted with
        // initial data, so workflowConfigurations is non-null by the time this
        // runs. Throw rather than silently sending DEFAULT_WORKFLOW_CONFIGURATIONS,
        // which would overwrite the saved server-side config.
        if (!workflowConfigurations) {
            throw new Error("Workflow configurations not loaded");
        }
        await saveWorkflowConfigurations(workflowConfigurations, newName);
    }, [saveWorkflowConfigurations, workflowConfigurations]);

    const updateTool = useCallback(
        (toolUuid: string, updater: (tool: ToolResponse) => ToolResponse) => {
            setTools((prev) =>
                prev?.map((tool) =>
                    tool.tool_uuid === toolUuid ? updater(tool) : tool,
                ),
            );
        },
        [],
    );

    // Memoize the context value to prevent unnecessary re-renders
    const workflowContextValue = useMemo(() => ({
        saveWorkflow: guardedSaveWorkflow,
        documents,
        tools,
        updateTool,
        recordings,
        readOnly: isReadOnly,
    }), [
        guardedSaveWorkflow,
        documents,
        tools,
        updateTool,
        recordings,
        isReadOnly,
    ]);

    return (
        <WorkflowProvider value={workflowContextValue}>
            <div className="flex flex-col h-screen min-w-fit">
                {/* customer-center-platform fork（母 repo W2d task 3.4e）：
                    上游的 `HireExpertNudge` 已移除。它進編輯器 5 分鐘後自動彈出，
                    表單送 `api-leads.dograh.com`（外部 host、無 auth、identity 就是
                    使用者填的 email），而 client 端把 4xx／5xx 與網路錯誤全部吞進
                    `console.error`；閘門的 CSP `connect-src 'self'` 會擋掉那個跨源
                    POST ⇒ 主管填完姓名電話按送出，畫面表現為成功、資料哪裡都沒到。
                    這是 AC3c 的**假成功**類別，比沒有原因的錯誤更糟。
                    採移除而非停用：入口本身是外部廠商招攬，於本交付態無對應流程。 */}
                {/* New Workflow Editor Header */}
                <WorkflowEditorHeader
                    workflowName={workflowName}
                    isDirty={isDirty}
                    workflowValidationErrors={workflowValidationErrors}
                    ccpValidationUnavailable={ccpValidationUnavailable}
                    rfInstance={rfInstance}
                    workflowId={workflowId}
                    workflowUuid={workflowUuid}
                    saveWorkflow={guardedSaveWorkflow}
                    user={user}
                    onPhoneCallClick={() => setIsPhoneCallDialogOpen(true)}
                    onTestAgentClick={handleOpenTester}
                    onHistoryClick={handleOpenVersionPanel}
                    activeVersionLabel={activeVersionLabel}
                    isViewingHistoricalVersion={isViewingHistoricalVersion}
                    onBackToDraft={handleBackToDraft}
                    hasDraft={hasDraft}
                    loadedVersionNumber={currentVersionNumber}
                    resolvePublishTarget={resolvePublishTarget}
                    onPublishStale={handlePublishStale}
                    onPublished={handlePublished}
                    onPublishFailed={applyWorkflowErrors}
                    renameWorkflow={renameWorkflow}
                />

                {/* Workflow Canvas */}
                <div className="flex-1 min-h-0">
                    <div className="flex h-full min-w-0">
                        <div className="relative min-w-0 flex-1">
                            <ReactFlow
                                key={activeVersionId ?? 'current'}
                                nodes={displayNodes}
                                edges={edges}
                                onNodesChange={onNodesChange}
                                onEdgesChange={onEdgesChange}
                                nodeTypes={nodeTypes}
                                edgeTypes={edgeTypes}
                                onConnect={isReadOnly ? undefined : onConnect}
                                minZoom={0.4}
                                onInit={(instance) => {
                                    rfInstance.current = instance;
                                    // Center the workflow on load
                                    setTimeout(() => {
                                        instance.fitView({ padding: 0.2, duration: 200, maxZoom: 0.75 });
                                    }, 0);
                                }}
                                defaultEdgeOptions={defaultEdgeOptions}
                                defaultViewport={initialFlow?.viewport}
                                nodesDraggable={!isReadOnly}
                                nodesConnectable={!isReadOnly}
                                edgesReconnectable={!isReadOnly}
                                zoomOnDoubleClick={false}
                                deleteKeyCode={isReadOnly ? null : "Backspace"}
                            >
                                <Background
                                    variant={BackgroundVariant.Dots}
                                    gap={16}
                                    size={1}
                                    color="#94a3b8"
                                />

                                {/* Top-right controls - vertical layout (hidden while read-only) */}
                                {/* customer-center-platform fork（母 repo W2d task 2.2b）：
                                    Add node 面板。維持上游「唯讀就整個不畫」的形狀——
                                    「停用 ＋ 說明」vs「隱藏」的最終選擇由 3.2b 定案，
                                    見該 task 對這兩個 canvas 控制項的登記。 */}
                                {!isReadOnly && (
                                    <Panel position="top-right">
                                        <TooltipProvider>
                                            <div className="flex flex-col gap-2">
                                                <Tooltip>
                                                    <TooltipTrigger asChild>
                                                        <Button
                                                            variant="default"
                                                            size="icon"
                                                            onClick={() => setIsAddNodePanelOpen(true)}
                                                            className="shadow-md hover:shadow-lg"
                                                        >
                                                            <Plus className="h-4 w-4" />
                                                        </Button>
                                                    </TooltipTrigger>
                                                    <TooltipContent side="left">
                                                        <p>Add node</p>
                                                    </TooltipContent>
                                                </Tooltip>

                                                <Tooltip>
                                                    <TooltipTrigger asChild>
                                                        <Button
                                                            variant="outline"
                                                            size="icon"
                                                            onClick={() => router.push(`/workflow/${workflowId}/settings`)}
                                                            className="bg-white shadow-sm hover:shadow-md"
                                                        >
                                                            <Settings className="h-4 w-4" />
                                                        </Button>
                                                    </TooltipTrigger>
                                                    <TooltipContent side="left">
                                                        <p>Workflow settings</p>
                                                    </TooltipContent>
                                                </Tooltip>
                                            </div>
                                        </TooltipProvider>
                                    </Panel>
                                )}
                            </ReactFlow>

                            {/* Bottom-left controls - horizontal layout with custom buttons */}
                            <div className="absolute bottom-12 left-8 z-10 flex gap-2">
                                <TooltipProvider>
                                    <Tooltip>
                                        <TooltipTrigger asChild>
                                            <Button
                                                variant="outline"
                                                size="icon"
                                                onClick={() => rfInstance.current?.zoomIn()}
                                                className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                            >
                                                <Plus className="h-4 w-4" />
                                            </Button>
                                        </TooltipTrigger>
                                        <TooltipContent side="top">
                                            <p>Zoom in</p>
                                        </TooltipContent>
                                    </Tooltip>

                                    <Tooltip>
                                        <TooltipTrigger asChild>
                                            <Button
                                                variant="outline"
                                                size="icon"
                                                onClick={() => rfInstance.current?.zoomOut()}
                                                className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                            >
                                                <Minus className="h-4 w-4" />
                                            </Button>
                                        </TooltipTrigger>
                                        <TooltipContent side="top">
                                            <p>Zoom out</p>
                                        </TooltipContent>
                                    </Tooltip>

                                    <Tooltip>
                                        <TooltipTrigger asChild>
                                            <Button
                                                variant="outline"
                                                size="icon"
                                                onClick={() => rfInstance.current?.fitView()}
                                                className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                            >
                                                <Maximize2 className="h-4 w-4" />
                                            </Button>
                                        </TooltipTrigger>
                                        <TooltipContent side="top">
                                            <p>Fit view</p>
                                        </TooltipContent>
                                    </Tooltip>

                                    {/* customer-center-platform fork（母 repo W2d task 2.2b）：
                                        Tidy Up **不在** 2.2b 的枚舉內，但它 `setIsDirty(true)`
                                        ⇒ 對唯讀身分正是該 task 要擋的「改了白改」。同批納入。 */}
                                    {!isReadOnly && (
                                        <Tooltip>
                                            <TooltipTrigger asChild>
                                                <Button
                                                    variant="outline"
                                                    size="icon"
                                                    onClick={() => {
                                                        setNodes(layoutNodes(nodes, edges, 'TB', rfInstance));
                                                        setIsDirty(true);
                                                    }}
                                                    className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                                >
                                                    <BrushCleaning className="h-4 w-4" />
                                                </Button>
                                            </TooltipTrigger>
                                            <TooltipContent side="top">
                                                <p>Tidy Up</p>
                                            </TooltipContent>
                                        </Tooltip>
                                    )}
                                </TooltipProvider>
                            </div>
                        </div>

                        {isTesterRailOpen && (
                            <aside className="hidden h-full w-[400px] shrink-0 border-l border-border xl:block">
                                <WorkflowTesterPanel
                                    workflowId={workflowId}
                                    initialContextVariables={templateContextVariables}
                                    disabled={testerDisabledReason !== null}
                                    disabledReason={testerDisabledReason}
                                    showWebCallOnboarding={shouldShowWebCallOnboarding}
                                    isVisible={isDesktopViewport}
                                    onClose={() => setIsTesterRailOpen(false)}
                                    onRuntimeNodeTransition={handleRuntimeNodeTransition}
                                />
                            </aside>
                        )}
                    </div>

                    <Sheet open={isTesterSheetOpen} onOpenChange={setIsTesterSheetOpen}>
                        <SheetContent side="right" className="w-full max-w-none p-0 sm:max-w-xl xl:hidden">
                            <WorkflowTesterPanel
                                workflowId={workflowId}
                                initialContextVariables={templateContextVariables}
                                disabled={testerDisabledReason !== null}
                                disabledReason={testerDisabledReason}
                                showWebCallOnboarding={shouldShowWebCallOnboarding}
                                isVisible={isTesterSheetOpen}
                                onRuntimeNodeTransition={handleRuntimeNodeTransition}
                            />
                        </SheetContent>
                    </Sheet>
                </div>

                <AddNodePanel
                    isOpen={isAddNodePanelOpen}
                    onNodeSelect={handleNodeSelect}
                    onClose={() => setIsAddNodePanelOpen(false)}
                    nodes={nodes}
                />

                <VersionHistoryPanel
                    isOpen={isVersionPanelOpen}
                    onClose={() => setIsVersionPanelOpen(false)}
                    versions={versions}
                    loading={versionsLoading}
                    activeVersionId={activeVersionId}
                    onSelectVersion={handleSelectVersion}
                    hasMore={versionsHasMore}
                    loadingMore={versionsLoadingMore}
                    onLoadMore={handleLoadMoreVersions}
                    access={ccpAccess}
                    meta={versionMeta}
                    isDirty={isDirty}
                    onRollback={handleRollback}
                    onDiscardDraft={handleDiscardDraft}
                />

                <PhoneCallDialog
                    open={isPhoneCallDialogOpen}
                    onOpenChange={setIsPhoneCallDialogOpen}
                    workflowId={workflowId}
                    user={user}
                />
            </div>
        </WorkflowProvider>
    );
}

// Memoize the component to prevent unnecessary re-renders when parent re-renders
export default React.memo(RenderWorkflow, (prevProps, nextProps) => {
    // Only re-render if these specific props change
    return (
        prevProps.workflowId === nextProps.workflowId &&
        prevProps.initialWorkflowName === nextProps.initialWorkflowName &&
        prevProps.user.id === nextProps.user.id
        // Note: We intentionally don't compare initialFlow, initialTemplateContextVariables,
        // or initialWorkflowConfigurations because they're only used for initialization
    );
});
