"""财报类型定义与常量。合并自 report_models.py + report_constants.py。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# 公司名后缀
# ---------------------------------------------------------------------------
COMPANY_SUFFIXES = (
    "集团股份有限公司",
    "股份有限公司",
    "控股股份有限公司",
    "集团有限公司",
    "有限责任公司",
    "有限公司",
)

# ---------------------------------------------------------------------------
# 章节标签
# ---------------------------------------------------------------------------
RELEVANT_SECTION_LABELS = {
    "management_analysis",
    "financial_analysis",
    "risk",
    "outlook",
    "business_overview",
    "key_metrics",
}

# ---------------------------------------------------------------------------
# 指标别名（统一版：合并 report_constants + financial_data_service）
# ---------------------------------------------------------------------------
METRIC_ALIASES: Dict[str, Sequence[str]] = {
    "revenue": ("营业收入", "营收", "收入", "revenue", "sales"),
    "net_profit": ("归属于母公司股东的净利润", "归属于上市公司股东的净利润", "归属于本行股东的净利润", "净利润", "归母净利润", "利润", "盈利", "赚了多少", "赚多少", "赚钱", "net profit", "net income"),
    "gross_margin": ("毛利率", "gross margin"),
    "total_assets": ("总资产", "资产总额", "total assets"),
    "total_liabilities": ("总负债", "负债总额", "total liabilities"),
    "operating_cash_flow": ("经营活动产生的现金流量净额", "现金流", "经营现金流", "经营活动现金流", "cash flow", "operating cash flow"),
    "eps_basic": ("基本每股收益", "每股收益", "eps", "basic eps"),
    "return_on_equity": ("加权平均净资产收益率", "净资产收益率", "roe", "return on equity"),
    "return_on_assets": ("平均总资产收益率", "总资产收益率", "roa", "return on assets"),
    "debt_to_asset_ratio": ("资产负债率", "debt to asset ratio"),
    "current_assets": ("流动资产", "流动资产合计", "current assets"),
    "current_liabilities": ("流动负债", "流动负债合计", "current liabilities"),
    "inventory": ("存货", "inventory"),
    "sales_marketing_expense": ("销售费用", "营销费用", "销售及市场费用", "sales and marketing expense", "marketing expense"),
}

FORMULA_ALIASES: Dict[str, Sequence[str]] = {
    "marketing_expense_ratio": ("营销费用率", "销售费用率", "营销费用除以总营收", "销售费用除以营业收入"),
    "current_ratio": ("流动比率", "流动资产除以流动负债"),
    "quick_ratio": ("速动比率", "速动资产除以流动负债"),
    "yoy_growth": ("同比", "同比增长", "同比增速", "较上年增长", "year over year", "yoy"),
    "period_delta": ("差额", "增加额", "减少额", "变化额", "较上年增加", "较上年减少", "delta", "difference"),
    "cagr": ("复合增长率", "年复合增长率", "cagr"),
    "rank_desc": ("排名", "最高", "最大", "从高到低", "rank desc"),
    "rank_asc": ("最低", "最小", "从低到高", "rank asc"),
}

FORMULA_REQUIRED_METRICS: Dict[str, Sequence[str]] = {
    "marketing_expense_ratio": ("sales_marketing_expense", "revenue"),
    "current_ratio": ("current_assets", "current_liabilities"),
    "quick_ratio": ("current_assets", "current_liabilities", "inventory"),
    "yoy_growth": (),
    "period_delta": (),
    "cagr": (),
    "rank_desc": (),
    "rank_asc": (),
}

# ---------------------------------------------------------------------------
# 正式指标名（ingestion 提取时使用）
# ---------------------------------------------------------------------------
FORMAL_METRIC_NAMES = {
    "revenue",
    "net_profit",
    "gross_margin",
    "total_assets",
    "total_liabilities",
    "operating_cash_flow",
    "eps_basic",
    "return_on_equity",
    "return_on_assets",
    "debt_to_asset_ratio",
}

# ---------------------------------------------------------------------------
# 报告期别名（统一版：合并 nodes.py + rag_service.py）
# ---------------------------------------------------------------------------
PERIOD_ALIASES = {
    # Q1
    "q1": "Q1",
    "1季度": "Q1",
    "第一季度": "Q1",
    "一季度": "Q1",
    "一季报": "Q1",
    # H1 (半年报)
    "h1": "H1",
    "半年": "H1",
    "半年度": "H1",
    "半年度报告": "H1",
    "半年报": "H1",
    "中报": "H1",
    "上半年": "H1",
    # Q2 (二季度)
    "q2": "Q2",
    "2季度": "Q2",
    "第二季度": "Q2",
    "二季度": "Q2",
    "二季报": "Q2",
    # Q3 (三季度)
    "q3": "Q3",
    "3季度": "Q3",
    "第三季度": "Q3",
    "三季度": "Q3",
    "三季报": "Q3",
    # Q4 (四季度)
    "q4": "Q4",
    "4季度": "Q4",
    "第四季度": "Q4",
    "四季度": "Q4",
    "四季报": "Q4",
    # FY (全年)
    "年度": "FY",
    "年度报告": "FY",
    "年报": "FY",
    "全年": "FY",
    "fy": "FY",
}

# ---------------------------------------------------------------------------
# 表格分类
# ---------------------------------------------------------------------------
TABLE_KIND_PRIORITY = {
    "core_metrics_like": 0,
    "balance_sheet_like": 1,
    "income_statement_like": 1,
    "cashflow_like": 1,
    "financial_ratio_like": 2,
    "regulatory_metrics_like": 2,
    "segment_metrics_like": 3,
    "other": 5,
}

SHORTLIST_LIMITS = {
    "core_metrics_like": 2,
    "balance_sheet_like": 2,
    "income_statement_like": 2,
    "cashflow_like": 2,
    "financial_ratio_like": 1,
    "regulatory_metrics_like": 1,
}

TABLE_KIND_LIMITS = {
    "core_metrics_like": 6,
    "balance_sheet_like": 8,
    "income_statement_like": 8,
    "cashflow_like": 6,
    "financial_ratio_like": 6,
    "regulatory_metrics_like": 8,
}


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------
@dataclass
class LayoutBlock:
    block_id: str
    page_idx: int
    block_index: int
    block_type: str
    raw_text: str = ""
    raw_html: str = ""
    bbox: Optional[Tuple[float, float, float, float]] = None
    section_path: str = ""
    section_label: str = "other"
    title_level: int = 0
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Paragraph:
    paragraph_id: str
    section_path: str
    section_label: str
    page_start: int
    page_end: int
    block_ids: List[str]
    text: str
    content_kind: str = "text"
    bbox_union: Optional[Tuple[float, float, float, float]] = None


@dataclass
class RetrievalChunk:
    chunk_id: str
    source_file: str
    company_name: str
    ticker: str
    report_year: Optional[int]
    report_period: str
    section_path: str
    section_label: str
    page_start: int
    page_end: int
    content_type: str
    chunk_index: int
    keyword_tags: List[str]
    content: str


@dataclass
class TableCandidate:
    candidate_id: str
    page_idx: int
    section_path: str
    section_label: str
    table_kind: str
    caption: str
    unit_context: str
    neighbor_context: str
    table_html: str
    table_text: str
    matched_keywords: List[str]
    debug: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DocumentMetadata:
    source_file: str
    company_name: str
    ticker: str
    report_year: Optional[int]
    report_period: str
