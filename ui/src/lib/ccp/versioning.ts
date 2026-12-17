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
    maskServerText,
    MAX_ITEM_LENGTH,
    presentFailure,
    settle,
    writeOutcome,
    type WriteResponse,
} from './publish-result';

export type VersionToast = Pick<typeof sonnerToast, 'success' | 'error' | 'warning'>;

/** 轉接工具頁存檔處的固定說明（task 3.3，D10〈轉接工具頁〉）。 */
export const TRANSFER_SAVE_NOTICE = '存檔即生效，不經草稿；下次發布時會一併記入版本';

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

/** 「捨棄草稿」：以伺服器的 `draft_id` 為準，只掛在那一列。 */
export function isDiscardableDraft(version: VersionRow, meta: VersionMeta | null): boolean {
    return meta?.draft_id != null && version.id === meta.draft_id && version.status === 'draft';
}

/** 回退的查詢參數：有草稿才帶 `discard_draft=true` 與草稿編號（指明該草稿）。 */
export function rollbackQuery(
    draftId: number | null,
): { expected_draft_id?: number; discard_draft?: boolean } {
    return draftId == null ? {} : { expected_draft_id: draftId, discard_draft: true };
}

// ── 確認框文案 ──────────────────────────────────────────────────────────────

export interface ConfirmCopy {
    title: string;
    lines: string[];
    confirmLabel: string;
}

export interface RollbackConfirmInput {
    targetVersionNumber: number;
    /** 目前的草稿；沒有草稿為 null。 */
    draft: { id: number; versionNumber: number | null } | null;
    /** 引用受管轉接工具的工作流數量；null＝伺服器無法判定（沒有唯一的轉接工具）。 */
    toolWorkflowCount: number | null;
    /** 目標版快照與工具現值不同的欄位；null＝無法比對。 */
    differingFields: string[] | null;
}

export function rollbackConfirmCopy(input: RollbackConfirmInput): ConfirmCopy {
    const n = input.targetVersionNumber;
    const count =
        input.toolWorkflowCount === null
            ? '引用此轉接工具的工作流（數量無法取得）'
            : `引用此轉接工具的 ${input.toolWorkflowCount} 個工作流`;
    const fields = input.differingFields;
    const restored =
        fields === null
            ? '此版本沒有可比對的轉接工具快照；伺服器會依實際狀況決定是否還原，結果會另行提示。'
            : fields.length === 0
              ? '此版本的轉接工具快照與現值相同，不會變更任何欄位。'
              : `將被還原的欄位：${fields.map(speechFieldLabel).join('、')}。`;
    const lines = [
        `將以 v${n} 的節點圖與 prompt 產生新版本，並立即發布。`,
        '節點圖與 prompt 只影響之後建立的通話；進行中的通話維持原本內容。',
        `轉接話術與週表會立即套用到所有通話（含進行中），並影響${count}。`,
        restored,
    ];
    if (input.draft) {
        const label = input.draft.versionNumber === null ? '目前的草稿' : `草稿 v${input.draft.versionNumber}`;
        lines.push(`未發布的${label}會被捨棄，捨棄後無法復原。`);
    }
    return { title: `回退到 v${n}？`, lines, confirmLabel: `回退到 v${n}` };
}

export function discardConfirmCopy(draftVersionNumber: number | null): ConfirmCopy {
    const label = draftVersionNumber === null ? '目前的草稿' : `草稿 v${draftVersionNumber}`;
    return {
        title: '捨棄草稿？',
        lines: [
            `將捨棄${label}，編輯器回到目前已發布的版本。`,
            '此操作無法復原。',
        ],
        confirmLabel: '捨棄草稿',
    };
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

const STALE_HINT = '版本狀態可能已被其他人變更，版本清單已重新整理，請確認後再試。';
const NOT_RESTORED_FALLBACK = '伺服器沒有附上原因。';

function failureOutcome(response: WriteResponse) {
    const outcome = writeOutcome(response);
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
    const outcome = failureOutcome(response);
    if (!outcome.ok) {
        presentFailure(toast, outcome, '回退失敗', `ccp-rollback-failed:${workflowId}`);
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
            duration: FAILURE_DURATION_MS,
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
    const outcome = failureOutcome(response);
    if (!outcome.ok) {
        presentFailure(toast, outcome, '捨棄草稿失敗', `ccp-discard-failed:${workflowId}`);
        onFailed?.();
        return;
    }
    toast.success('草稿已捨棄');
    onDiscarded();
}
