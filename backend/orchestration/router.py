from __future__ import annotations

import re
from dataclasses import dataclass

from orchestration.state import RouteKind
from utils.report_types import FORMULA_ALIASES, METRIC_ALIASES


DATA_OPERATION_WORDS = {"下载", "导入", "上传", "入库", "载入", "处理待入库", "处理文件", "解析文件", "解析财报"}
REPORT_WORDS = {"财报", "年报", "半年报", "季报", "年度报告", "半年度报告", "一季报", "三季报"}
FINANCIAL_WORDS = {
    "财务",
    "业绩",
    "营收",
    "收入",
    "利润",
    "盈利",
    "资产",
    "负债",
    "现金流",
    "毛利",
    "净利",
    "同比",
    "环比",
    "管理层讨论",
    "经营分析",
    "经营情况",
    "roe",
    "roa",
    "eps",
}


@dataclass
class RouteDecision:
    route_kind: RouteKind
    reason: str = ""


def classify_user_query(query: str) -> RouteDecision:
    text = (query or "").strip()
    normalized = re.sub(r"\s+", "", text).lower()
    if not normalized:
        return RouteDecision("general_chat", "empty_query")
    if _has_data_operation_signal(normalized):
        return RouteDecision("data_operation", "data_operation_signal")
    if _has_financial_signal(normalized):
        return RouteDecision("financial_qa", "financial_signal")
    return RouteDecision("general_chat", "no_financial_signal")


def _has_data_operation_signal(text: str) -> bool:
    if any(word in text for word in DATA_OPERATION_WORDS):
        return True
    return "获取" in text and any(word in text for word in REPORT_WORDS)


def _has_financial_signal(text: str) -> bool:
    if any(word in text for word in REPORT_WORDS | FINANCIAL_WORDS):
        return True
    for aliases in list(METRIC_ALIASES.values()) + list(FORMULA_ALIASES.values()):
        if any(str(alias).lower().replace(" ", "") in text for alias in aliases):
            return True
    return bool(re.search(r"\b(roe|roa|eps)\b", text))
