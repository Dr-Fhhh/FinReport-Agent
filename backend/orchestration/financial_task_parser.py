from __future__ import annotations

import json
import re
from typing import Any, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from orchestration.state import FinancialTaskDraft, FinancialTaskPlan
from utils.model import call_llm
from utils.prompts import FINANCIAL_PLANNER_SYSTEM_PROMPT, build_financial_planner_user_prompt
from utils.report_types import FORMULA_ALIASES, FORMULA_REQUIRED_METRICS, METRIC_ALIASES, PERIOD_ALIASES


PlannerWorker = Literal["sql", "rag", "calculate", "plot"]
TASK_KIND_BY_WORKER = {"sql": "metric_query", "rag": "text_retrieval", "calculate": "calculation", "plot": "chart"}
MANAGEMENT_SECTION_LABEL = "management_analysis"
MANAGEMENT_QUERY_WORDS = {"管理层", "管理层讨论", "讨论与分析", "经营分析", "经营情况"}
ANALYSIS_WORDS = {"分析", "解读", "原因", "为什么", "表现最差", "管理层", "战略", "驱动因素", "应对策略", "风险"}


class FinancialPlannerTask(BaseModel):
    task_id: str = ""
    worker: PlannerWorker
    goal: str = ""
    raw_company: str = ""
    raw_metrics: List[str] = Field(default_factory=list)
    years: List[int] = Field(default_factory=list)
    period: str = "FY"
    text_focus: str = ""
    section_label: Optional[str] = None
    chart_type: str = "auto"
    depends_on: List[str] = Field(default_factory=list)
    required: bool = True

    @field_validator("raw_company", "goal", "period", "text_focus", "chart_type", mode="before")
    @classmethod
    def _string_or_empty(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            return " ".join(str(item) for item in value if item is not None)
        return str(value)

    @field_validator("raw_metrics", "depends_on", mode="before")
    @classmethod
    def _list_or_empty(cls, value: Any) -> List[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value if item is not None]
        return [str(value)]

    @field_validator("years", mode="before")
    @classmethod
    def _years_or_empty(cls, value: Any) -> List[int]:
        if value is None:
            return []
        if isinstance(value, list):
            return value
        return [value]


class FinancialPlannerResponse(BaseModel):
    tasks: List[FinancialPlannerTask] = Field(default_factory=list)
    clarification_questions: List[str] = Field(default_factory=list)
    notes: str = ""


def build_financial_task_plan(query: str, *, catalog: Any, model: Optional[str] = None) -> Optional[FinancialTaskPlan]:
    planner_response = _call_financial_planner(query, model)
    if planner_response.clarification_questions:
        return FinancialTaskPlan(original_query=query, notes="；".join(planner_response.clarification_questions))

    drafts = _resolve_planner_tasks(query, planner_response.tasks, catalog)
    notes = planner_response.notes
    if not drafts and not notes:
        notes = "我还缺少公司、年份、指标或文本主题等关键信息，暂时无法开始查询。"
    return FinancialTaskPlan(original_query=query, tasks=drafts, notes=notes) if drafts or notes else None


def _call_financial_planner(query: str, model: Optional[str] = None) -> FinancialPlannerResponse:
    response = call_llm(
        prompt=build_financial_planner_user_prompt(query),
        system_prompt=FINANCIAL_PLANNER_SYSTEM_PROMPT,
        role="financial_planner",
        model=model,
        output_schema=FinancialPlannerResponse,
    )
    if isinstance(response, FinancialPlannerResponse):
        return response
    if isinstance(response, dict):
        return _validate_planner_response(response)
    content = getattr(response, "content", response)
    if isinstance(content, FinancialPlannerResponse):
        return content
    return _validate_planner_response(_extract_json_dict(str(content or "{}")))


def _validate_planner_response(data: dict[str, Any]) -> FinancialPlannerResponse:
    if hasattr(FinancialPlannerResponse, "model_validate"):
        return FinancialPlannerResponse.model_validate(data)
    return FinancialPlannerResponse.parse_obj(data)


def _extract_json_dict(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, flags=re.S)
    return json.loads(match.group(0) if match else text)


def _resolve_planner_tasks(query: str, planner_tasks: List[FinancialPlannerTask], catalog: Any) -> List[FinancialTaskDraft]:
    drafts: List[FinancialTaskDraft] = []
    pairs: List[tuple[FinancialPlannerTask, FinancialTaskDraft]] = []
    id_map: dict[str, str] = {}

    for index, task in enumerate(planner_tasks, start=1):
        draft = _planner_task_to_draft(query, task, catalog, index)
        if not draft:
            continue
        planner_id = task.task_id or f"task_{index}"
        id_map[planner_id] = draft.draft_id
        drafts.append(draft)
        pairs.append((task, draft))

    for task, draft in pairs:
        draft.depends_on = [id_map.get(dep, safe_token(dep)) for dep in task.depends_on if dep]
    resolved = _finalize_dependencies(query, drafts)
    return resolved


def _planner_task_to_draft(query: str, task: FinancialPlannerTask, catalog: Any, index: int) -> Optional[FinancialTaskDraft]:
    raw_metrics = list(dict.fromkeys(task.raw_metrics))
    metrics, formulas = resolve_metric_labels(raw_metrics + [task.goal])
    worker = "calculate" if task.worker == "sql" and formulas and not metrics else task.worker
    task_kind = TASK_KIND_BY_WORKER[worker]
    labels = formulas if task_kind == "calculation" else metrics
    company = resolve_company(task.raw_company, query, catalog)
    years = normalize_years(task.years or extract_year_values(task.goal))
    if "yoy_growth" in formulas and len(years) == 1:
        years = [years[0] - 1, years[0]]

    if task_kind in {"metric_query", "calculation"} and not labels:
        return None
    if task_kind in {"metric_query", "text_retrieval"} and not company:
        return None
    if task_kind == "calculation" and not company and not task.depends_on:
        return None

    focus = task.text_focus or text_focus_for_query(query)
    draft_id = safe_token(task.task_id) or draft_id_for(worker, index, task.raw_company or "task", years, labels)
    return FinancialTaskDraft(
        draft_id=draft_id,
        task_kind=task_kind,
        goal=task.goal or default_goal(task_kind, company, years, labels, focus),
        raw_company=task.raw_company,
        raw_metrics=raw_metrics,
        company=company,
        metrics=labels,
        source_metrics=metrics if task_kind == "calculation" else [],
        years=years,
        report_period=normalize_period(task.period),
        text_focus=focus if task_kind == "text_retrieval" else "",
        # ❌ DISABLED: section_label filtering due to inaccurate section classification during ingestion
        # Always use None to disable section-based filtering and search across all chunks
        section_label=None,
        # section_label=task.section_label or (section_label_for_query(query) if task_kind == "text_retrieval" else None),
        chart_type=task.chart_type or "auto",
        depends_on=list(task.depends_on),
        required=task.required,
        source_query=focused_text_query(query, company, years, labels, focus) if task_kind == "text_retrieval" else query,
    )


def resolve_company(raw_company: str, query: str, catalog: Any) -> Any:
    raw_company = (raw_company or "").strip()
    if catalog and raw_company:
        match = catalog.resolve_company(raw_company)
        if match:
            return match
    mentions = catalog.resolve_mentions(query) if catalog else []
    return mentions[0] if len(mentions) == 1 else None


def resolve_metric_labels(labels: List[str]) -> tuple[List[str], List[str]]:
    metrics: List[str] = []
    formulas: List[str] = []
    for label in labels:
        metric = resolve_metric(label)
        formula = resolve_formula(label)
        contained_metrics = contained_metric_labels(label) if not metric else []
        contained_formulas = contained_formula_labels(label) if not formula else []
        if metric and metric not in metrics:
            metrics.append(metric)
        for item in contained_metrics:
            if item not in metrics:
                metrics.append(item)
        if formula and formula not in formulas:
            formulas.append(formula)
        for item in contained_formulas:
            if item not in formulas:
                formulas.append(item)
    return metrics, formulas


def resolve_metric(label: str) -> Optional[str]:
    normalized = normalize_text(label)
    if normalized in METRIC_ALIASES:
        return normalized
    for metric, aliases in METRIC_ALIASES.items():
        if any(normalize_text(alias) == normalized for alias in aliases):
            return metric
    return None


def resolve_formula(label: str) -> Optional[str]:
    normalized = normalize_text(label)
    if normalized in FORMULA_ALIASES:
        return normalized
    for formula, aliases in FORMULA_ALIASES.items():
        if any(normalize_text(alias) == normalized for alias in aliases):
            return formula
    return None


def contained_metric_labels(label: str) -> List[str]:
    normalized = normalize_text(label)
    matches: List[tuple[int, str]] = []
    for metric, aliases in METRIC_ALIASES.items():
        positions = [normalized.find(normalize_text(alias)) for alias in aliases]
        positions = [position for position in positions if position >= 0]
        if positions:
            matches.append((min(positions), metric))
    matches.sort(key=lambda item: item[0])
    return [metric for _, metric in matches]


def contained_formula_labels(label: str) -> List[str]:
    normalized = normalize_text(label)
    matches: List[tuple[int, str]] = []
    for formula, aliases in FORMULA_ALIASES.items():
        positions = [normalized.find(normalize_text(alias)) for alias in aliases]
        positions = [position for position in positions if position >= 0]
        if positions:
            matches.append((min(positions), formula))
    matches.sort(key=lambda item: item[0])
    return [formula for _, formula in matches]


def _finalize_dependencies(query: str, drafts: List[FinancialTaskDraft]) -> List[FinancialTaskDraft]:
    index = 0
    while index < len(drafts):
        draft = drafts[index]
        if draft.task_kind == "calculation" and not draft.depends_on:
            required_metrics = required_metrics_for_formulas(draft.metrics) or list(draft.source_metrics)
            matches = matching_metric_tasks(draft, drafts, required_metrics)
            if not matches and draft.company and required_metrics:
                sql_draft = FinancialTaskDraft(
                    draft_id=draft_id_for("metric_for", index + 1, draft.company.company_name, draft.years, required_metrics),
                    task_kind="metric_query",
                    goal=default_goal("metric_query", draft.company, draft.years, required_metrics, ""),
                    raw_company=draft.raw_company,
                    company=draft.company,
                    metrics=required_metrics,
                    years=list(draft.years),
                    report_period=draft.report_period,
                    source_query=query,
                )
                drafts.insert(index, sql_draft)
                matches = [sql_draft.draft_id]
                index += 1
            draft.depends_on = matches
        index += 1

    upstream_ids = [draft.draft_id for draft in drafts if draft.task_kind in {"metric_query", "calculation"}]
    for draft in drafts:
        if draft.task_kind == "chart" and not draft.depends_on:
            draft.depends_on = upstream_ids
    return drafts


def required_metrics_for_formulas(formulas: List[str]) -> List[str]:
    metrics: List[str] = []
    for formula in formulas:
        for metric in FORMULA_REQUIRED_METRICS.get(formula, []):
            if metric not in metrics:
                metrics.append(metric)
    return metrics


def matching_metric_tasks(draft: FinancialTaskDraft, drafts: List[FinancialTaskDraft], required_metrics: List[str]) -> List[str]:
    required = set(required_metrics)
    matches: List[str] = []
    for candidate in drafts:
        if candidate.task_kind != "metric_query" or not candidate.company or not draft.company:
            continue
        if candidate.company.company_name != draft.company.company_name:
            continue
        if required and not required.issubset(set(candidate.metrics)):
            continue
        if draft.years and candidate.years and set(draft.years).isdisjoint(candidate.years):
            continue
        matches.append(candidate.draft_id)
    return matches


def focused_text_query(query: str, company: Any, years: List[int], metrics: List[str], focus: str) -> str:
    parts = [query, getattr(company, "company_name", ""), " ".join(str(year) for year in years), " ".join(metrics), focus]
    return " ".join(part for part in parts if part)


def section_label_for_query(query: str) -> Optional[str]:
    return MANAGEMENT_SECTION_LABEL if any(word in query for word in MANAGEMENT_QUERY_WORDS) else None


def text_focus_for_query(query: str) -> str:
    if any(word in query for word in MANAGEMENT_QUERY_WORDS):
        return "管理层讨论与经营分析"
    if any(word in query for word in ANALYSIS_WORDS):
        return "财报定性分析与原因解释"
    return "财报相关文本"


def default_goal(task_kind: str, company: Any, years: List[int], labels: List[str], focus: str) -> str:
    company_name = getattr(company, "company_name", "") or "目标公司"
    year_text = f"{years[0]}-{years[-1]}" if len(years) > 1 else str(years[0]) if years else ""
    if task_kind == "text_retrieval":
        return f"检索 {company_name} {year_text} {focus}".strip()
    if task_kind == "calculation":
        return f"计算 {company_name} {year_text} {', '.join(labels)}".strip()
    if task_kind == "chart":
        return "生成财务图表"
    return f"查询 {company_name} {year_text} {', '.join(labels)}".strip()


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def normalize_years(years: List[int]) -> List[int]:
    return sorted({int(year) for year in years if 2000 <= int(year) <= 2099})


def normalize_period(period: str) -> str:
    value = normalize_text(period)
    if value in {"", "annual", "year", "fy"}:
        return "FY"
    return PERIOD_ALIASES.get(value, str(period or "FY").upper())


def extract_year_values(text: str) -> List[int]:
    return [int(value) for value in re.findall(r"(20\d{2})", text or "")]


def draft_id_for(prefix: str, index: int, name: str, years: List[int], labels: List[str]) -> str:
    tokens = [prefix, str(index), safe_token(name)]
    if years:
        tokens.append(f"{years[0]}_{years[-1]}" if len(years) > 1 else str(years[0]))
    if labels:
        tokens.append("_".join(labels[:2]))
    return "_".join(token for token in tokens if token)


def safe_token(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "_", str(text or "")).strip("_")
    return cleaned[:32] or "task"
