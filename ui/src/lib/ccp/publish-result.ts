/**
 * customer-center-platform fork：發布與複製工作流的結果依伺服器回應呈現
 * （母 repo editor-save-publish-fix design D2）。
 *
 * 這個檔**不是**上游 dograh 的一部分（fork-only）。
 *
 * ## 為什麼不能交給 sonner 的 promise 提示
 *
 * 生成的 SDK（hey-api）預設遇錯**不 throw**、回 `{ error, response }`。上游把
 * 那個 promise 交給 sonner 的 promise 提示，於是伺服器 422 拒絕發布時畫面照樣說
 * 「Workflow published successfully」——實施方以為已發布，通話仍跑舊版本。
 * 這裡逐一檢查 `error`；**不改 client 全域 `throwOnError`**：UI 其餘 60 餘個呼叫點
 * 依賴回 `{ error }` 的語意。
 *
 * ## 呈現規則（design D2）
 *
 * - 閘門 403（狀態碼 403 且帶我方說明信封）：**不 toast**——`denial-fallback.ts`
 *   已對寫入方法顯示一張帶原因的說明，再疊一張會出現兩則說法。只留 `console.warn`。
 *   閘門的 502／503 也帶信封，但兜底只對 403 出提示，所以它們照失敗提示呈現
 *   （review R1：否則 dograh-api 掛掉時發布毫無提示）。
 * - 工作流驗證錯誤（`{detail: {is_valid: false, errors}}`）：前 5 條、每條遮罩後
 *   純文字限 200 字，超過 5 條註明另有幾項；錯誤清單交呼叫端標示節點。
 * - 其他錯誤：一條「伺服器訊息：」＋遮罩後（網址、含 `@` 的片段）限 200 字的
 *   上游原文；取不到字串時給繁中的通用句。SDK 呼叫本身 throw（連線失敗）給
 *   連線失敗的固定句，不把 `Failed to fetch` 當成伺服器訊息。
 * - 文字一律以 React 文字節點呈現，MUST NOT `dangerouslySetInnerHTML`。
 */

import { createElement, Fragment, type ReactNode } from 'react';
import type { toast as sonnerToast } from 'sonner';

import type { WorkflowError } from '@/client/types.gen';
import { detailFromError } from '@/lib/apiError';

import { ccpDenialFromError, plainText } from './denial';

export type ToastLike = Pick<typeof sonnerToast, 'success' | 'error'>;

export const MAX_ITEMS = 5;
export const MAX_ITEM_LENGTH = 200;
export const FAILURE_DURATION_MS = 8000;

const SERVER_PREFIX = '伺服器訊息：';
// 能按發布的只有實施方（建置窗口本身），所以通用句不叫他「聯絡建置窗口」（review U2）。
const NO_REASON = '伺服器沒有附上原因。請重新整理頁面後再試一次；仍失敗時請查 dograh-api 與閘門的日誌。';
const NO_VALIDATION_MESSAGE = '有一項驗證錯誤沒有附上說明，請看頁首的錯誤清單。';
const CONNECTION_FAILED = '無法連線到伺服器，請確認網路連線後再試一次。';

/** 409（草稿或版本已被其他操作變更）時附加的提示；發布、回退、捨棄共用。 */
export const STALE_HINT = '版本狀態可能已被其他人變更，版本清單已重新整理，請確認後再試。';

/**
 * 工作流驗證錯誤的措辭。發布失敗時錯誤清單會標到頁首，所以預設句指向頁首；
 * 回退與捨棄不填頁首清單（驗的是別的版本），由呼叫端給自己的措辭（review U8）。
 */
export interface FailureWording {
    /** 一項驗證錯誤沒有附說明時的替代句。 */
    emptyValidationItem: string;
    /** 超過 `MAX_ITEMS` 時的尾句。 */
    extraTail: (extra: number) => string;
    /** 有驗證錯誤時置於清單前的一句（例如「v2 的內容不符合現行規則，共 3 項」）。 */
    validationLead?: (total: number) => string;
}

export const HEADER_LIST_WORDING: FailureWording = {
    emptyValidationItem: NO_VALIDATION_MESSAGE,
    extraTail: (extra) => `另有 ${extra} 項，請看頁首的錯誤清單`,
};

/** SDK 回應中本檔用得到的部分。 */
export interface WriteResponse {
    data?: unknown;
    error?: unknown;
    response?: { status?: number };
    /** SDK 呼叫本身 throw（連線失敗）時由 `settle` 標上。 */
    network?: boolean;
}

export type WriteOutcome =
    | { ok: true; data: unknown }
    | {
          ok: false;
          fromGateway: boolean;
          items: string[];
          extra: number;
          workflowErrors: WorkflowError[];
      };

function validationErrors(error: unknown): WorkflowError[] {
    if (typeof error !== 'object' || error === null) return [];
    const detail = (error as { detail?: unknown }).detail;
    if (typeof detail !== 'object' || detail === null || Array.isArray(detail)) return [];
    const d = detail as { is_valid?: unknown; errors?: unknown };
    if (d.is_valid !== false || !Array.isArray(d.errors)) return [];
    return d.errors.filter(
        (e): e is WorkflowError => typeof e === 'object' && e !== null,
    );
}

// 零寬與方向控制字元：夾在 `:/` 與 `/` 之間就能讓片段比對失手（review S3）。
const INVISIBLE = /[\u200B-\u200F\u2060-\u2064\uFEFF\u202A-\u202E\u2066-\u2069\u00AD]/g;

/**
 * 遮罩（design D2 安全 S1）：網址片段與含 `@` 的片段，以連續非空白為單位。
 * 先 NFKC（全形 `＠`／`：／／` 折成半形）並去零寬字元，再額外比對 NFKC 不折的
 * `﹫` 以外字形（review S3）。沒有 scheme 的網址（`example.com/x`）不遮，見 design D2。
 */
export function maskServerText(text: string): string {
    return text
        .normalize('NFKC')
        .replace(INVISIBLE, '')
        .split(/(\s+)/)
        .map((token) =>
            /:\/\/|：\/\//.test(token)
                ? '〔網址已遮蔽〕'
                : /[@＠﹫]/.test(token)
                  ? '〔已遮蔽〕'
                  : token,
        )
        .join('');
}

function serverMessage(error: unknown): string {
    const raw = detailFromError(error, '');
    const flat = plainText(raw, Number.MAX_SAFE_INTEGER);
    if (!flat) return NO_REASON;
    return SERVER_PREFIX + plainText(maskServerText(flat), MAX_ITEM_LENGTH);
}

/** 純函式：一次寫入的回應 → 該怎麼呈現。 */
export function writeOutcome(
    response: WriteResponse,
    wording: FailureWording = HEADER_LIST_WORDING,
): WriteOutcome {
    if (!response.error) return { ok: true, data: response.data };
    const error = response.error;
    if (response.network) {
        return {
            ok: false, fromGateway: false, items: [CONNECTION_FAILED], extra: 0, workflowErrors: [],
        };
    }
    if (response.response?.status === 403 && ccpDenialFromError(error)) {
        return { ok: false, fromGateway: true, items: [], extra: 0, workflowErrors: [] };
    }
    const workflowErrors = validationErrors(error);
    if (workflowErrors.length > 0) {
        const items = workflowErrors
            .slice(0, MAX_ITEMS)
            .map((e) => plainText(maskServerText(plainText(e.message, Number.MAX_SAFE_INTEGER)), MAX_ITEM_LENGTH))
            .map((t) => t || wording.emptyValidationItem);
        return {
            ok: false,
            fromGateway: false,
            items,
            extra: Math.max(0, workflowErrors.length - MAX_ITEMS),
            workflowErrors,
        };
    }
    return {
        ok: false,
        fromGateway: false,
        items: [serverMessage(error)],
        extra: 0,
        workflowErrors: [],
    };
}

function failureDescription(
    outcome: Extract<WriteOutcome, { ok: false }>,
    wording: FailureWording,
): ReactNode {
    const total = outcome.workflowErrors.length;
    return createElement(
        Fragment,
        null,
        total > 0 && wording.validationLead
            ? createElement('p', { key: 'lead' }, wording.validationLead(total))
            : null,
        ...outcome.items.map((text, i) => createElement('p', { key: i }, text)),
        outcome.extra > 0
            ? createElement('p', { key: 'extra' }, wording.extraTail(outcome.extra))
            : null,
    );
}

/** SDK 呼叫本身 throw（網路錯誤）也是失敗，不得漏成未處理的 rejection。
 *  版本回退與捨棄（`versioning.ts`）沿用同一套。 */
export async function settle(call: () => Promise<WriteResponse>): Promise<WriteResponse> {
    try {
        return await call();
    } catch (error) {
        return { error: error ?? CONNECTION_FAILED, network: true };
    }
}

export function presentFailure(
    toast: ToastLike,
    outcome: Extract<WriteOutcome, { ok: false }>,
    title: string,
    id: string,
    wording: FailureWording = HEADER_LIST_WORDING,
) {
    if (outcome.fromGateway) {
        console.warn(`[ccp] ${title}：閘門拒絕，說明由 403 兜底呈現（${id}）`);
        return;
    }
    toast.error(title, {
        id,
        description: failureDescription(outcome, wording),
        duration: FAILURE_DURATION_MS,
    });
}

export interface RunPublishOptions {
    workflowId: number;
    publish: () => Promise<WriteResponse>;
    toast: ToastLike;
    onPublished: () => void;
    onPublishFailed?: (errors: WorkflowError[]) => void;
    /** 409（帶的草稿編號已不是伺服器的草稿）：呼叫端重讀目前版本（g2 review G4）。 */
    onStale?: () => void;
    /** 成功提示的說明（例如發布一併套用的轉接工具欄位，g2 review G11）。 */
    successDescription?: (data: unknown) => string | undefined;
}

export async function runPublish({
    workflowId,
    publish,
    toast,
    onPublished,
    onPublishFailed,
    onStale,
    successDescription,
}: RunPublishOptions): Promise<void> {
    const response = await settle(publish);
    const outcome = writeOutcome(response);
    if (outcome.ok) {
        const description = successDescription?.(outcome.data);
        toast.success('工作流已發布', description ? { description } : undefined);
        onPublished();
        return;
    }
    const stale = !outcome.fromGateway && response.response?.status === 409;
    presentFailure(
        toast,
        stale && onStale ? { ...outcome, items: [...outcome.items, STALE_HINT] } : outcome,
        '發布失敗',
        `ccp-publish-failed:${workflowId}`,
    );
    if (outcome.workflowErrors.length > 0) onPublishFailed?.(outcome.workflowErrors);
    if (stale) onStale?.();
}

export interface RunDuplicateOptions {
    workflowId: number;
    duplicate: () => Promise<WriteResponse>;
    toast: ToastLike;
    onDuplicated: (newWorkflowId: number) => void;
}

export async function runDuplicate({
    workflowId,
    duplicate,
    toast,
    onDuplicated,
}: RunDuplicateOptions): Promise<void> {
    const outcome = writeOutcome(await settle(duplicate));
    if (outcome.ok) {
        toast.success('已複製工作流');
        const id = (outcome.data as { id?: unknown } | undefined)?.id;
        if (typeof id === 'number') onDuplicated(id);
        return;
    }
    presentFailure(toast, outcome, '複製失敗', `ccp-duplicate-failed:${workflowId}`);
}
