"""開場每戶資料的部署層（opening-customer-vars）。

公司名與 FAQ 主題由部署現場決定，照 workflow-definition-lifecycle 的分層判準屬部署層：
值經 dograh 容器的環境變數供給，在渲染開場與提示詞的那一刻**無條件**覆蓋範本變數
（``PipecatEngine._format_prompt``），不讀資料庫、用戶端或外部查詢帶入的值。

**模組層只 import 標準函式庫**：``deploy/preflight.sh`` 以主機 python3 依路徑載入本檔、
只呼叫 :func:`normalize_and_validate`，同一份規則兩處執行（design D3）。需要 dograh
相依的東西（loguru、tenants）一律在函式內 lazy import。
"""

from __future__ import annotations

import functools
import os
import unicodedata

#: 範本變數鍵 → 環境變數名。鍵帶 ``ccp_`` 前綴，避免與 campaign CSV 欄位或對外 API 的
#: ``initial_context`` 撞名。
OPENING_ENV_KEYS: tuple[tuple[str, str], ...] = (
    ("ccp_company_name", "CCP_OPENING_COMPANY_NAME"),
    ("ccp_faq_topics", "CCP_OPENING_FAQ_TOPICS"),
)

_MAX_LEN = {"CCP_OPENING_COMPANY_NAME": 20, "CCP_OPENING_FAQ_TOPICS": 40}
_FORBIDDEN_CHARS = frozenset("\\{}\u0085")
# Cn（未指派）刻意不擋：它隨 unicodedata 版本變動，主機與映像的 Python 版本不受控。
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Zl", "Zp"})
_TRAILING_STRIP = "等。．.，,、；;：:！!？? "


def normalize_and_validate(name: str, raw: str | None) -> str | None:
    """回傳正規化後的值；未供給、為空或不合格都回 None。

    不寫 log（呼叫端決定要不要說、怎麼說）。正規化是 ``str.strip()``——會去掉頭尾的
    Unicode 空白（含全形空白與 NBSP）；驗證與覆蓋用的是同一個值。
    """
    value = (raw or "").strip()
    if not value:
        return None
    if len(value) > _MAX_LEN.get(name, 0):
        return None
    for ch in value:
        if ch in _FORBIDDEN_CHARS or unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            return None
    if name == "CCP_OPENING_FAQ_TOPICS":
        # 範本是「我可以回答{{ccp_faq_topics}}常見問題」：值再帶「常見問題」或以「問題」
        # 收尾會念成「…常見問題常見問題」。
        if "常見問題" in value or value.rstrip(_TRAILING_STRIP).endswith("問題"):
            return None
    return value


def is_invalid(name: str, raw: str | None) -> bool:
    """有供給（去空白後不為空）卻不合格。preflight 以此判失敗。"""
    return bool((raw or "").strip()) and normalize_and_validate(name, raw) is None


def deployment_opening_vars() -> dict[str, str]:
    """部署層供給的開場值（每個行程只算一次；回傳複本，呼叫端改動不會污染快取）。

    不合格的值視同未供給，並在該行程第一次計算時記一行 error（只含變數名、不含值；
    多個 uvicorn worker 與背景行程各記一次）；MUST NOT 擋開機——開場值有範本預設值、不是控制項。
    """
    return dict(_deployment_opening_vars())


@functools.cache
def _deployment_opening_vars() -> dict[str, str]:
    supplied: dict[str, str] = {}
    for key, env_name in OPENING_ENV_KEYS:
        raw = os.environ.get(env_name)
        value = normalize_and_validate(env_name, raw)
        if value is not None:
            supplied[key] = value
        elif is_invalid(env_name, raw):
            from loguru import logger

            logger.error(
                f"opening_vars.invalid: {env_name} 不合格（長度、字元或寫法），"
                "視同未設定，開場念範本預設值"
            )
    return supplied


def apply_opening_layer(context: dict, organization_id: int | None) -> dict:
    """渲染用的範本內容：第一號租戶時以部署層覆蓋兩個鍵，其他組織原樣回傳。

    有供給即設定、未供給即移除（念範本預設值）；回傳新 dict，不改動傳入的 context。
    部署未設定第一號租戶（或拿不到通話的組織）時不覆蓋。
    """
    from api.services.ccp.tenants import first_tenant_organization_id

    first = first_tenant_organization_id()
    if first is None or organization_id != first:
        return context
    supplied = _deployment_opening_vars()
    merged = dict(context)
    for key, _env_name in OPENING_ENV_KEYS:
        if key in supplied:
            merged[key] = supplied[key]
        else:
            merged.pop(key, None)
    return merged
