/**
 * customer-center-platform fork：版本面板的回退與捨棄草稿（母 repo g2-single-source-console
 * design D10，task 3.1）。
 *
 * 這個檔**不是**上游 dograh 的一部分（fork-only）。本檔只放純判定、文案與結果呈現；
 * SDK 呼叫由元件以閉包注入，測試（`scripts/ccp-versioning.test.mts`）以假回應驅動。
 *
 * - 路由：`POST /api/v1/ccp/workflows/{id}/versions/{definition_id}/rollback`
 *   （`expected_draft_id`、`discard_draft` 查詢參數）、`POST …/draft/discard?expected_draft_id=`、
 *   `GET …/version-meta`。兩條寫入是閘門的 bodyless 規則，**不得帶 body**。
 * - 結果呈現沿用〈發布與複製工作流的結果 SHALL 依伺服器回應呈現〉：`publish-result.ts`
 *   的 `writeOutcome`／`presentFailure`——閘門 403 只由兜底呈現一則，其餘失敗恰一則提示，
 *   成功提示只在伺服器回成功時出現。
 * - 兩個入口只對實施方呈現；角色訊號不可得或載入中都不呈現（fail-closed，同 `access-rules.ts`）。
 *   版本中繼資料取不到時也不呈現：確認框必須寫出受影響的工作流數量與將還原的欄位，
 *   沒有資料就不能給出這個揭露。
 */

import type { toast as sonnerToast } from 'sonner';

import type { CcpAccess } from './access-rules';
import { plainText } from './denial';
import {
    FAILURE_DURATION_MS,
    type FailureWording,
    maskServerText,
    MAX_ITEM_LENGTH,
    presentFailure,
    settle,
    STALE_HINT,
    writeOutcome,
    type WriteResponse,
} from './publish-result';

export type VersionToast = Pick<typeof sonnerToast, 'success' | 'error' | 'warning'>;

/** 轉接工具頁存檔處的固定說明（task 3.3，D10〈轉接工具頁〉）。 */
export const TRANSFER_SAVE_NOTICE =
    '存檔即對新進的通話生效，不經草稿；已在進行中的通話沿用先前載入的設定。下次發布時會一併記入版本';
/** 說明的元素 id：工具頁的 Save 鈕以 `aria-describedby` 指向它（review U14）。 */
export const TRANSFER_SAVE_NOTICE_ID = 'ccp-transfer-save-notice';

/** 回填（升級時補建）快照的版本標記（spec〈版本面板的回退與捨棄呈現〉）。 */
export const BACKFILL_SNAPSHOT_MARK = '工具快照為升級時補建';

export const ROLLBACK_LABEL = '回退到此版';
export const DISCARD_LABEL = '捨棄草稿';

/** 轉接工具話術層欄位的中文名（與 `TransferCallToolConfig.tsx` 的標籤同義）。
 *  未列名的欄位照伺服器給的鍵名呈現，不丟棄。 */
export const SPEECH_FIELD_LABELS: Readonly<Record<string, string>> = {
    messageType: '轉接前的播報方式',
    customMessage: '轉接前的播報文字',
    audioRecordingId: '轉接前播放的錄音',
    timeout: '等待接聽秒數',
    schedule: '營業時間表',
    afterHoursAction: '非營業時間的行為',
    afterHoursMessage: '非營業時間的說明',
    transferFailedMessage: '轉接失敗時的說明',
    transferUnavailableMessage: '真人無法接聽時的說明',
    unavailableAnnounceLimit: '無法接聽時的播報次數上限',
};

export function speechFieldLabel(name: string): string {
    return SPEECH_FIELD_LABELS[name] ?? plainText(name, 60);
}

// ── 版本中繼資料 ────────────────────────────────────────────────────────────

export type SnapshotOrigin = 'publish' | 'rollback' | 'backfill' | 'none';

export interface VersionMetaRow {
    definition_id: number;
    version_number: number;
    status: string;
    snapshot_origin: SnapshotOrigin;
    snapshot_tool_uuid: string | null;
    /** 快照與轉接工具現值不同的欄位名；null＝無法比對（沒有快照，或快照的工具已非唯一 active）。 */
    differing_fields: string[] | null;
}

export interface VersionMeta {
    draft_id: number | null;
    transfer_tool_uuid: string | null;
    transfer_tool_workflow_count: number | null;
    versions: VersionMetaRow[];
    /** 草稿帶有發布時會一併套用的轉接工具設定（匯入／載入範本產生；g2 review G11）。 */
    draft_has_attached_tool_config: boolean;
    /** 發布會變動的轉接工具欄位名（只有名稱，沒有值）。 */
    draft_attached_tool_fields: string[];
}

/** 版本清單的列（`/workflow/{id}/versions` 回傳的子集）。 */
export interface VersionRow {
    id: number;
    version_number: number;
    status: string;
    published_at: string | null;
}

/** 讀版本中繼資料；任何失敗回 null（呼叫端因此不呈現兩個入口）。GET 不出提示。 */
export async function loadVersionMeta(
    fetchMeta: () => Promise<WriteResponse>,
): Promise<VersionMeta | null> {
    const response = await settle(fetchMeta);
    if (response.error) return null;
    const data = response.data as Partial<VersionMeta> | undefined;
    if (!data || !Array.isArray(data.versions)) return null;
    return {
        draft_id: typeof data.draft_id === 'number' ? data.draft_id : null,
        transfer_tool_uuid: data.transfer_tool_uuid ?? null,
        transfer_tool_workflow_count:
            typeof data.transfer_tool_workflow_count === 'number' ? data.transfer_tool_workflow_count : null,
        versions: data.versions,
        draft_has_attached_tool_config: data.draft_has_attached_tool_config === true,
        draft_attached_tool_fields: Array.isArray(data.draft_attached_tool_fields)
            ? data.draft_attached_tool_fields.filter((f): f is string => typeof f === 'string')
            : [],
    };
}

/** 分頁讀進來的中繼資料合併：草稿與工具數以較新的一頁為準，版本列以編號去重。 */
export function mergeVersionMeta(prev: VersionMeta | null, next: VersionMeta | null): VersionMeta | null {
    if (!next) return prev;
    if (!prev) return next;
    const byId = new Map(prev.versions.map((v) => [v.definition_id, v]));
    for (const v of next.versions) byId.set(v.definition_id, v);
    return { ...next, versions: [...byId.values()] };
}

export function metaFor(meta: VersionMeta | null, definitionId: number): VersionMetaRow | undefined {
    return meta?.versions.find((v) => v.definition_id === definitionId);
}

export function isBackfilled(meta: VersionMeta | null, definitionId: number): boolean {
    return metaFor(meta, definitionId)?.snapshot_origin === 'backfill';
}

// ── 入口的有無 ──────────────────────────────────────────────────────────────

/** 兩個入口只對**已確認**的實施方呈現，且要有中繼資料。 */
export function versionActionsVisible(access: CcpAccess, meta: VersionMeta | null): boolean {
    return access.state === 'writable' && !access.readOnly && meta !== null;
}

/** 「回退到此版」：曾發布過、且不是目前的已發布版（草稿、已捨棄不算）。 */
export function canRollbackTo(version: VersionRow): boolean {
    return (
        version.published_at !== null &&
        version.published_at !== undefined &&
        version.status !== 'published' &&
        version.status !== 'draft' &&
        version.status !== 'discarded'
    );
}

/** 列上是否呈現「回退到此版」：可回退，且這一列的中繼資料已載入——確認框要寫出
 *  將還原的欄位，「載入更多」那一頁的中繼資料沒拿到時不能給出這個揭露（review U9）。 */
export function rollbackAvailable(version: VersionRow, meta: VersionMeta | null): boolean {
    return canRollbackTo(version) && metaFor(meta, version.id) !== undefined;
}

/** 「捨棄草稿」：以伺服器的 `draft_id` 為準，只掛在那一列。 */
export function isDiscardableDraft(version: VersionRow, meta: VersionMeta | null): boolean {
    return meta?.draft_id != null && version.id === meta.draft_id && version.status === 'draft';
}

/** 版本面板的 Esc：確認框開著、或事件已被別的層處理時，不連面板一起關（review U4）。 */
export function panelEscapeCloses(
    event: { key: string; defaultPrevented: boolean },
    panelOpen: boolean,
    confirmOpen: boolean,
): boolean {
    return event.key === 'Escape' && panelOpen && !confirmOpen && !event.defaultPrevented;
}

/** 回退的查詢參數：有草稿才帶 `discard_draft=true` 與草稿編號（指明該草稿）。 */
export function rollbackQuery(
    draftId: number | null,
): { expected_draft_id?: number; discard_draft?: boolean } {
    return draftId == null ? {} : { expected_draft_id: draftId, discard_draft: true };
}

// ── 確認框文案 ──────────────────────────────────────────────────────────────

export interface ConfirmLine {
    text: string;
    /** 加強調：影響共用轉接工具、無法復原、會丟失的內容（review U6）。 */
    emphasis?: boolean;
}

export interface ConfirmCopy {
    title: string;
    lines: ConfirmLine[];
    confirmLabel: string;
    /** 確認鈕用 destructive 樣式（會丟東西或改到共用轉接工具，review U5）。 */
    destructive: boolean;
}

/** 確認期間主鈕的字（review U10）。 */
export const CONFIRM_BUSY_LABEL = '處理中…';

const UNSAVED_LOST = '編輯器中尚未存檔的變更也會一併丟失。';

export interface RollbackConfirmInput {
    targetVersionNumber: number;
    /** 目前的草稿；沒有草稿為 null。 */
    draft: { id: number; versionNumber: number | null } | null;
    /** 引用受管轉接工具的工作流數量；null＝伺服器無法判定（沒有唯一的轉接工具）。 */
    toolWorkflowCount: number | null;
    /** 目標版快照與工具現值不同的欄位；null＝無法比對。 */
    differingFields: string[] | null;
    /** 編輯器有尚未存檔的變更（review U7）。 */
    unsavedChanges?: boolean;
}

/** 共用轉接工具的影響面；回退與發布確認框同一句（7.3 LOW-1）。null＝伺服器無法判定。 */
function toolWorkflowsText(count: number | null): string {
    return count === null ? '引用此轉接工具的工作流（數量無法取得）' : `引用此轉接工具的 ${count} 個工作流`;
}

/** 轉接工具設定變更對通話的影響。通話在開始時（按 0 轉接）或進入節點時（AI 轉接工具）
 *  載入設定，之後不重讀，所以進行中的通話用不到新值（PR #60 codex review）。 */
function toolCallImpactText(count: number | null): string {
    return `轉接話術與週表會立即套用到新進的通話，並影響${toolWorkflowsText(count)}；已在進行中的通話沿用先前載入的設定。`;
}

export function rollbackConfirmCopy(input: RollbackConfirmInput): ConfirmCopy {
    const n = input.targetVersionNumber;
    const fields = input.differingFields;
    const lines: ConfirmLine[] = [
        { text: `將以 v${n} 的節點圖與 prompt 產生新版本，並立即發布；編輯器將切換到新版本。` },
        { text: '節點圖與 prompt 只影響之後建立的通話；進行中的通話維持原本內容。' },
    ];
    if (fields !== null && fields.length === 0) {
        // 快照與現值相同：不能同時說「會立即套用」（review U6）。
        lines.push({ text: '轉接工具設定不變（此版本的快照與現值相同）。' });
    } else {
        lines.push({
            text: toolCallImpactText(input.toolWorkflowCount),
            emphasis: true,
        });
        lines.push({
            text:
                fields === null
                    ? '此版本沒有可比對的轉接工具快照；伺服器會依實際狀況決定是否還原，結果會另行提示。'
                    : `將被還原的欄位：${fields.map(speechFieldLabel).join('、')}。`,
        });
    }
    if (input.draft) {
        // 版本號與後面的中文之間留空格（7.3 LOW-2）。
        const label = input.draft.versionNumber === null ? '目前的草稿' : `草稿 v${input.draft.versionNumber} `;
        lines.push({ text: `未發布的${label}會被捨棄，捨棄後無法復原。`, emphasis: true });
    }
    if (input.unsavedChanges) lines.push({ text: UNSAVED_LOST, emphasis: true });
    return {
        title: `回退到 v${n}？`,
        lines,
        confirmLabel: `回退到 v${n}`,
        destructive: input.draft !== null || (fields?.length ?? 0) > 0 || input.unsavedChanges === true,
    };
}

export function discardConfirmCopy(draftVersionNumber: number | null, unsavedChanges = false): ConfirmCopy {
    const label = draftVersionNumber === null ? '目前的草稿' : `草稿 v${draftVersionNumber}`;
    const lines: ConfirmLine[] = [
        { text: `將捨棄${label}，編輯器回到目前已發布的版本。` },
        { text: '此操作無法復原。', emphasis: true },
    ];
    if (unsavedChanges) lines.push({ text: UNSAVED_LOST, emphasis: true });
    return { title: '捨棄草稿？', lines, confirmLabel: '捨棄草稿', destructive: true };
}

// ── 結果呈現 ────────────────────────────────────────────────────────────────

export interface RollbackResult {
    id: number;
    version_number: number;
    tools_restored: boolean;
    tools_not_restored_reason: string | null;
    overwritten_tool_fields: string[];
    discarded_draft_id: number | null;
}

const NOT_RESTORED_FALLBACK = '伺服器沒有附上原因。';

/** 回退／捨棄後編輯器載入新版本失敗時的持久提示；編輯器同時停用存檔（review U3）。 */
export const RELOAD_FAILED_NOTICE = '已回退／捨棄，但編輯器未能載入新版本，請重新整理頁面再編輯';

/** 回退與捨棄驗的是別的版本，不填頁首的錯誤清單：措辭不指向頁首（review U8）。 */
export function versionFailureWording(subject: string): FailureWording {
    return {
        emptyValidationItem: '有一項驗證錯誤沒有附上說明。',
        extraTail: (extra) => `另有 ${extra} 項未列出。`,
        validationLead: (total) => `${subject}的內容不符合現行規則，共 ${total} 項：`,
    };
}

function failureOutcome(response: WriteResponse, wording: FailureWording) {
    const outcome = writeOutcome(response, wording);
    if (!outcome.ok && !outcome.fromGateway && response.response?.status === 409) {
        return { ...outcome, items: [...outcome.items, STALE_HINT] };
    }
    return outcome;
}

export interface RunRollbackOptions {
    workflowId: number;
    targetVersionNumber: number;
    rollback: () => Promise<WriteResponse>;
    toast: VersionToast;
    onRolledBack: (result: RollbackResult) => void;
    /** 任何失敗都呼叫（呼叫端據此重讀清單；409 尤其需要）。 */
    onFailed?: () => void;
}

export async function runRollback({
    workflowId,
    targetVersionNumber,
    rollback,
    toast,
    onRolledBack,
    onFailed,
}: RunRollbackOptions): Promise<void> {
    const response = await settle(rollback);
    const wording = versionFailureWording(`v${targetVersionNumber} `);
    const outcome = failureOutcome(response, wording);
    if (!outcome.ok) {
        presentFailure(toast, outcome, '回退失敗', `ccp-rollback-failed:${workflowId}`, wording);
        onFailed?.();
        return;
    }
    const result = outcome.data as RollbackResult;
    const details: string[] = [];
    if (result.discarded_draft_id !== null) details.push('未發布的草稿已捨棄。');
    if (result.tools_restored && result.overwritten_tool_fields.length > 0) {
        details.push(`轉接工具已還原：${result.overwritten_tool_fields.map(speechFieldLabel).join('、')}。`);
    }
    toast.success(`已回退到 v${targetVersionNumber}，新版本 v${result.version_number} 已發布`, {
        description: details.length > 0 ? details.join(' ') : undefined,
    });
    if (!result.tools_restored) {
        const reason = result.tools_not_restored_reason
            ? plainText(maskServerText(result.tools_not_restored_reason), MAX_ITEM_LENGTH)
            : NOT_RESTORED_FALLBACK;
        toast.warning('轉接工具設定未還原', {
            id: `ccp-rollback-tools:${workflowId}`,
            description: `轉接話術與週表維持現值。${reason}`,
            // 需要實施方自行處理（工具已非唯一受管工具等），不自動消失（review U15）。
            duration: Infinity,
        });
    }
    onRolledBack(result);
}

export interface RunDiscardOptions {
    workflowId: number;
    discard: () => Promise<WriteResponse>;
    toast: VersionToast;
    onDiscarded: () => void;
    onFailed?: () => void;
}

export async function runDiscard({
    workflowId,
    discard,
    toast,
    onDiscarded,
    onFailed,
}: RunDiscardOptions): Promise<void> {
    const response = await settle(discard);
    const wording = versionFailureWording('目前已發布版');
    const outcome = failureOutcome(response, wording);
    if (!outcome.ok) {
        presentFailure(toast, outcome, '捨棄草稿失敗', `ccp-discard-failed:${workflowId}`, wording);
        onFailed?.();
        return;
    }
    toast.success('草稿已捨棄');
    onDiscarded();
}

// ── 編輯器發布（g2 review G4／G11）──────────────────────────────────────────

/** 發布前向伺服器確認的目前狀態：版本清單第一頁的目前版，與版本中繼資料。 */
export interface PublishTarget {
    current: VersionRow | undefined;
    meta: VersionMeta | null;
}

export type PublishPlan =
    /** 照編輯器載入的草稿發布；`attachedFields` 非 null 時要先確認（會一併套用轉接工具設定）。 */
    | { kind: 'publish'; draftId: number; attachedFields: string[] | null; toolWorkflowCount: number | null }
    /** 伺服器的草稿已不是編輯器載入的那份（被回退、捨棄、匯入換掉）。 */
    | { kind: 'stale' }
    /** 版本清單或中繼資料取不到：無法確認要發布哪一份、是否附帶工具設定。 */
    | { kind: 'unavailable' };

/**
 * 發布帶上**編輯器載入的**草稿編號（`expected_draft_id`）：草稿以版本號辨認——
 * 草稿原地存檔版本號不變，被換掉的草稿一定是新版本號。草稿帶附帶的轉接工具設定、
 * 且會變動欄位時，要先揭露再發布（G11）。
 */
export function publishPlan(target: PublishTarget | null, loadedVersionNumber: number | null): PublishPlan {
    if (!target || !target.meta) return { kind: 'unavailable' };
    const { current, meta } = target;
    if (!current || current.status !== 'draft' || current.version_number !== loadedVersionNumber) {
        return { kind: 'stale' };
    }
    if (meta.draft_id !== current.id) return { kind: 'stale' };
    const fields = meta.draft_has_attached_tool_config ? meta.draft_attached_tool_fields : [];
    return {
        kind: 'publish',
        draftId: current.id,
        attachedFields: fields.length > 0 ? fields : null,
        toolWorkflowCount: meta.transfer_tool_workflow_count,
    };
}

const PUBLISH_STALE = '草稿已變更（可能已被回退、捨棄或匯入），編輯器已重新載入目前版本，請確認內容後再發布。';
const PUBLISH_UNAVAILABLE = '無法確認目前的草稿與其附帶的轉接工具設定，請稍後再試。';

/** `publishPlan` 不是 publish 時的失敗提示（恰一則）。 */
export function presentPublishPlanFailure(
    toast: VersionToast,
    plan: Exclude<PublishPlan, { kind: 'publish' }>,
    workflowId: number,
): void {
    toast.error('發布失敗', {
        id: `ccp-publish-failed:${workflowId}`,
        description: plan.kind === 'stale' ? `${PUBLISH_STALE}${STALE_HINT}` : PUBLISH_UNAVAILABLE,
        duration: FAILURE_DURATION_MS,
    });
}

export function publishConfirmCopy(fields: string[], toolWorkflowCount: number | null): ConfirmCopy {
    return {
        title: '發布並套用轉接工具設定？',
        lines: [
            { text: `發布會同時套用轉接工具設定：${fields.map(speechFieldLabel).join('、')}。`, emphasis: true },
            {
                text: toolCallImpactText(toolWorkflowCount),
                emphasis: true,
            },
            { text: '節點圖與 prompt 只影響之後建立的通話。' },
        ],
        confirmLabel: '發布',
        destructive: false,
    };
}

/** 發布成功提示的說明：伺服器回報被附帶設定覆寫的轉接工具欄位（G11）。 */
export function publishSuccessDescription(data: unknown): string | undefined {
    const fields = (data as { overwritten_tool_fields?: unknown } | undefined)?.overwritten_tool_fields;
    if (!Array.isArray(fields) || fields.length === 0) return undefined;
    const names = fields.filter((f): f is string => typeof f === 'string').map(speechFieldLabel);
    return names.length > 0 ? `轉接工具設定已一併套用：${names.join('、')}。` : undefined;
}
