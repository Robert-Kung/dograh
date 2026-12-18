"use client";

// customer-center-platform fork（母 repo g2-single-source-console D10）：版本面板的回退／
// 捨棄與編輯器的「發布並套用轉接工具設定」共用的確認框。
//
// - 確認期間框留著、主鈕顯示「處理中…」並停用，await 完成才關（review U10）；
//   處理中不能以 Esc、遮罩或取消關掉。
// - 遮罩與內容都疊在 z-51 的版本面板之上（review U11）。
// - 影響共用轉接工具、無法復原、會丟失的那幾行加強調（review U6）；會丟東西時主鈕用
//   destructive（review U5）。文案出自 `lib/ccp/versioning`。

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
import { CONFIRM_BUSY_LABEL, type ConfirmCopy } from "@/lib/ccp/versioning";

interface VersionConfirmDialogProps {
    copy: ConfirmCopy | null;
    busy: boolean;
    onCancel: () => void;
    onConfirm: () => void;
}

export function VersionConfirmDialog({ copy, busy, onCancel, onConfirm }: VersionConfirmDialogProps) {
    return (
        <AlertDialog open={copy !== null} onOpenChange={(open) => { if (!open && !busy) onCancel(); }}>
            <AlertDialogContent
                className="z-[60]"
                overlayClassName="z-[60]"
                onEscapeKeyDown={(event) => { if (busy) event.preventDefault(); }}
                data-ccp-version-confirm="true"
            >
                <AlertDialogHeader>
                    <AlertDialogTitle>{copy?.title}</AlertDialogTitle>
                    <AlertDialogDescription asChild>
                        <div className="space-y-2">
                            {copy?.lines.map((line) => (
                                <p
                                    key={line.text}
                                    className={line.emphasis ? "font-semibold text-foreground" : undefined}
                                    data-ccp-confirm-emphasis={line.emphasis ? "true" : undefined}
                                >
                                    {line.text}
                                </p>
                            ))}
                        </div>
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogCancel disabled={busy}>取消</AlertDialogCancel>
                    <Button
                        variant={copy?.destructive ? "destructive" : "default"}
                        onClick={onConfirm}
                        disabled={busy}
                        aria-busy={busy || undefined}
                        data-ccp-confirm-primary="true"
                    >
                        <span aria-live="polite">{busy ? CONFIRM_BUSY_LABEL : copy?.confirmLabel}</span>
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    );
}
