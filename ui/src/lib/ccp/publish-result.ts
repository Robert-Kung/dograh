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
 * - 閘門 403（帶我方說明信封）：**不 toast**——`denial-fallback.ts` 已對寫入方法
 *   顯示一張帶原因的說明，再疊一張會出現兩則說法。只留 `console.warn`。
 * - 工作流驗證錯誤（`{detail: {is_valid: false, errors}}`）：前 5 條、每條純文字
 *   限 200 字，超過 5 條註明另有幾項；錯誤清單交呼叫端標示節點。
 * - 其他錯誤：一條「伺服器訊息：」＋遮罩後（網址、含 `@` 的片段）限 200 字的
 *   上游原文；取不到字串時給繁中的通用句。
 * - 文字一律以 React 文字節點呈現，MUST NOT `dangerouslySetInnerHTML`。
 */

import { createElement, Fragment, type ReactNode } from 'react';
import type { toast as sonnerToast } from 'sonner';

import type { WorkflowError } from '@/client/types.gen';
import { detailFromError } from '@/lib/apiError';

import { ccpDenialFromError, plainText } from './denial';

type ToastLike = Pick<typeof sonnerToast, 'success' | 'error'>;

export const MAX_ITEMS = 5;
export const MAX_ITEM_LENGTH = 200;
export const FAILURE_DURATION_MS = 8000;

const SERVER_PREFIX = '伺服器訊息：';
const NO_REASON = '請稍後再試；重複失敗請聯絡負責建置的窗口。';

/** SDK 回應中本檔用得到的部分。 */
export interface WriteResponse {
    data?: unknown;
    error?: unknown;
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

/** 遮罩（design D2 安全 S1）：網址片段與含 `@` 的片段，以連續非空白為單位。 */
export function maskServerText(text: string): string {
    return text
        .split(/(\s+)/)
        .map((token) =>
            token.includes('://') ? '〔網址已遮蔽〕' : token.includes('@') ? '〔已遮蔽〕' : token,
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
export function writeOutcome(response: WriteResponse): WriteOutcome {
    if (!response.error) return { ok: true, data: response.data };
    const error = response.error;
    if (ccpDenialFromError(error)) {
        return { ok: false, fromGateway: true, items: [], extra: 0, workflowErrors: [] };
    }
    const workflowErrors = validationErrors(error);
    if (workflowErrors.length > 0) {
        const items = workflowErrors
            .slice(0, MAX_ITEMS)
            .map((e) => plainText(e.message, MAX_ITEM_LENGTH))
            .map((t) => t || NO_REASON);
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

function failureDescription(items: string[], extra: number): ReactNode {
    return createElement(
        Fragment,
        null,
        ...items.map((text, i) => createElement('p', { key: i }, text)),
        extra > 0
            ? createElement('p', { key: 'extra' }, `另有 ${extra} 項，請看頁首的錯誤清單`)
            : null,
    );
}

/** SDK 呼叫本身 throw（網路錯誤）也是失敗，不得漏成未處理的 rejection。 */
async function settle(call: () => Promise<WriteResponse>): Promise<WriteResponse> {
    try {
        return await call();
    } catch (error) {
        return { error: error ?? NO_REASON };
    }
}

function presentFailure(
    toast: ToastLike,
    outcome: Extract<WriteOutcome, { ok: false }>,
    title: string,
    id: string,
) {
    if (outcome.fromGateway) {
        console.warn(`[ccp] ${title}：閘門拒絕，說明由 403 兜底呈現（${id}）`);
        return;
    }
    toast.error(title, {
        id,
        description: failureDescription(outcome.items, outcome.extra),
        duration: FAILURE_DURATION_MS,
    });
}

export interface RunPublishOptions {
    workflowId: number;
    publish: () => Promise<WriteResponse>;
    toast: ToastLike;
    onPublished: () => void;
    onPublishFailed?: (errors: WorkflowError[]) => void;
}

export async function runPublish({
    workflowId,
    publish,
    toast,
    onPublished,
    onPublishFailed,
}: RunPublishOptions): Promise<void> {
    const outcome = writeOutcome(await settle(publish));
    if (outcome.ok) {
        toast.success('工作流已發布');
        onPublished();
        return;
    }
    presentFailure(toast, outcome, '發布失敗', `ccp-publish-failed:${workflowId}`);
    if (outcome.workflowErrors.length > 0) onPublishFailed?.(outcome.workflowErrors);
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
