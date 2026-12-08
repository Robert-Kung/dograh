/**
 * customer-center-platform fork：排除欄位的唯讀說明（母 repo
 * editor-save-publish-fix design D1〈fork 端〉）。
 *
 * 這個檔**不是**上游 dograh 的一部分（fork-only）。
 *
 * 閘門把寫入面會以存在性拒絕的節點屬性（`feature-scope.json` 的
 * `forbidden_keys` 與憑證形鍵）在 `GET /api/v1/node-types` 裡改寫成說明標記
 * `extra.ccp_excluded`。fork **只認這個標記**：不自行判定哪些欄位被排除
 * （判準只有正本一份）、不做角色判斷（文案已由閘門依角色選好）。
 * 標記不完整時該欄改用這裡的通用句——不含角色與程序，因為這個分支下
 * 我們不知道是誰在看。文案一律純文字化並限長（與 `denial.ts` 同一規則）。
 */

import type { PropertySpec } from '@/client/types.gen';

import { plainText } from './denial';

export const CCP_EXCLUDED_KEY = 'ccp_excluded';

const MAX_TITLE = 80;
const MAX_MESSAGE = 400;

export const CCP_EXCLUDED_GENERIC = {
    title: '本部署不開放',
    message: '本部署不開放經編輯器設定這個欄位。',
    presentMessage: '此節點已含這個欄位（值不顯示）。',
} as const;

export interface CcpExcludedNotice {
    title: string;
    message: string;
    presentMessage: string;
}

function marker(prop: PropertySpec): Record<string, unknown> | null {
    const raw = (prop.extra as Record<string, unknown> | undefined)?.[CCP_EXCLUDED_KEY];
    return typeof raw === 'object' && raw !== null && !Array.isArray(raw)
        ? (raw as Record<string, unknown>)
        : null;
}

/** 閘門標成排除的屬性：`extra.ccp_excluded` 是物件即是。 */
export function isCcpExcluded(prop: PropertySpec): boolean {
    return marker(prop) !== null;
}

/** 取出可呈現的三段文案；不是排除屬性回 null。 */
export function ccpExcludedNotice(prop: PropertySpec): CcpExcludedNotice | null {
    const raw = marker(prop);
    if (raw === null) return null;
    return {
        title: plainText(raw.title, MAX_TITLE) || CCP_EXCLUDED_GENERIC.title,
        message: plainText(raw.message, MAX_MESSAGE) || CCP_EXCLUDED_GENERIC.message,
        presentMessage:
            plainText(raw.present_message, MAX_MESSAGE) || CCP_EXCLUDED_GENERIC.presentMessage,
    };
}
