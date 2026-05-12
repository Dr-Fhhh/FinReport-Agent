from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, TypedDict


QueryMode = Literal["point", "series"]
QueryResultKind = Literal["point", "series", "bundle", "empty"]
WorkerName = Literal["download", "sql", "rag", "calculate", "plot"]
TaskStatus = Literal["pending", "running", "succeeded", "failed", "skipped"]
FinancialTaskKind = Literal["metric_query", "text_retrieval", "calculation", "chart"]
RouteKind = Literal["general_chat", "financial_qa", "data_operation"]


@dataclass
class CompanyMatch:
    company_id: Optional[str] = None
    company_name: str = ""
    company_short_name: Optional[str] = None
    stock_code: Optional[str] = None
    ticker: Optional[str] = None
    download_code: Optional[str] = None
    market: Optional[str] = None
    exchange: Optional[str] = None
    cninfo_code: Optional[str] = None
    aliases: List[str] = field(default_factory=list)
    search_keywords: List[str] = field(default_factory=list)
    data_tickers: List[str] = field(default_factory=list)
    score: float = 0.0
    match_type: str = "exact"
    raw_name: Optional[str] = None
    source: Optional[str] = None


@dataclass
class QuerySpec:
    companies: List[CompanyMatch] = field(default_factory=list)
    metrics: List[str] = field(default_factory=list)
    report_year: Optional[int] = None
    report_period: str = "FY"
    year_start: Optional[int] = None
    year_end: Optional[int] = None
    k_years: Optional[int] = None
    mode: QueryMode = "point"
    needs_chart: bool = False
    chart_type: str = "auto"
    segment: str = "Total"


@dataclass
class DownloadSpec:
    company_queries: List[str] = field(default_factory=list)
    companies: List[CompanyMatch] = field(default_factory=list)
    report_type: str = "年度报告"
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    file_format: str = "PDF"
    auto_process: bool = False


@dataclass
class RAGSpec:
    company: Optional[CompanyMatch] = None
    query: str = ""
    n_results: int = 3
    candidate_limit: int = 15
    sql_summary: Optional[str] = None
    report_year: Optional[int] = None
    report_period: Optional[str] = None
    section_label: Optional[str] = None


@dataclass
class CalculationSpec:
    company: Optional[CompanyMatch] = None
    report_year: Optional[int] = None
    report_period: str = "FY"
    formulas: List[str] = field(default_factory=list)
    source_metrics: List[str] = field(default_factory=list)


@dataclass
class PlotSpec:
    title: Optional[str] = None
    chart_type: str = "auto"
    source_kind: str = "query"


@dataclass
class AtomicTask:
    task_id: str
    worker: WorkerName
    goal: str = ""
    depends_on: List[str] = field(default_factory=list)
    input_refs: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
    required: bool = True
    max_retries: int = 2


@dataclass
class TaskGraph:
    graph_id: str
    original_query: str
    tasks: List[AtomicTask] = field(default_factory=list)
    synthesis_depends_on: List[str] = field(default_factory=list)


@dataclass
class TaskExecutionRecord:
    task_id: str
    worker: str
    status: TaskStatus
    summary: str = ""
    artifact_id: Optional[str] = None
    error: Optional[str] = None
    retry_count: int = 0
    started_at: str = ""
    finished_at: str = ""


@dataclass
class ArtifactRef:
    artifact_id: str
    task_id: str
    kind: str
    summary: str
    payload: Dict[str, Any] = field(default_factory=dict)
    artifact_paths: List[str] = field(default_factory=list)


@dataclass
class FinancialTaskDraft:
    draft_id: str
    task_kind: FinancialTaskKind
    goal: str = ""
    raw_company: str = ""
    raw_metrics: List[str] = field(default_factory=list)
    company: Optional[CompanyMatch] = None
    metrics: List[str] = field(default_factory=list)
    source_metrics: List[str] = field(default_factory=list)
    years: List[int] = field(default_factory=list)
    report_period: str = "FY"
    text_focus: str = ""
    section_label: Optional[str] = None
    chart_type: str = "auto"
    depends_on: List[str] = field(default_factory=list)
    required: bool = True
    source_query: str = ""


@dataclass
class FinancialTaskPlan:
    original_query: str
    tasks: List[FinancialTaskDraft] = field(default_factory=list)
    notes: str = ""


@dataclass
class SynthesisPacket:
    user_query: str
    task_plan: Dict[str, Any] = field(default_factory=dict)
    task_results: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    artifact_paths: List[str] = field(default_factory=list)


@dataclass
class ScratchpadItem:
    id: str
    worker: str
    goal: str
    status: str
    summary: str
    payload: Dict[str, Any] = field(default_factory=dict)
    artifact_paths: List[str] = field(default_factory=list)
    created_at: str = ""


@dataclass
class QueryResult:
    kind: QueryResultKind
    data: Dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    unit: Optional[str] = None


@dataclass
class AnalysisResult:
    excerpts: List[str] = field(default_factory=list)
    answer: str = ""
    evidence_summary: str = ""
    source: str = "rag"


@dataclass
class DownloadResult:
    success: bool
    summary: str
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CalculationResult:
    summary: str
    values: Dict[str, Any] = field(default_factory=dict)
    missing_metrics: List[str] = field(default_factory=list)


class AgentState(TypedDict, total=False):
    user_query: str
    route_kind: RouteKind
    normalized_query: str
    resolved_entities: List[CompanyMatch]
    download_spec: Optional[DownloadSpec]
    financial_task_plan: Optional[FinancialTaskPlan]
    task_graph: Optional[TaskGraph]
    execution_records: List[TaskExecutionRecord]
    artifact_refs: List[ArtifactRef]
    synthesis_packet: Optional[SynthesisPacket]
    scratchpad: List[ScratchpadItem]
    artifacts: List[str]
    errors: List[str]
    final_messages: List[Dict[str, str]]
    next_node: str


def build_initial_state(query: str, *, max_iterations: int = 8) -> AgentState:
    _ = max_iterations
    return AgentState(
        user_query=query,
        route_kind="financial_qa",
        normalized_query="",
        resolved_entities=[],
        download_spec=None,
        financial_task_plan=None,
        task_graph=None,
        execution_records=[],
        artifact_refs=[],
        synthesis_packet=None,
        scratchpad=[],
        artifacts=[],
        errors=[],
        final_messages=[],
        next_node="entry",
    )
