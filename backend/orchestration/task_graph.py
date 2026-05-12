from __future__ import annotations

import uuid
from typing import Optional

from orchestration.state import (
    AtomicTask,
    CalculationSpec,
    FinancialTaskDraft,
    FinancialTaskPlan,
    PlotSpec,
    QuerySpec,
    RAGSpec,
    TaskGraph,
)


def build_task_graph(query: str, task_plan: Optional[FinancialTaskPlan]) -> Optional[TaskGraph]:
    if not task_plan:
        return None

    tasks: list[AtomicTask] = []
    sql_task_ids: list[str] = []
    calc_task_ids: list[str] = []

    for draft in task_plan.tasks:
        if draft.task_kind == "metric_query":
            query_spec = query_spec_from_draft(draft)
            if not query_spec:
                continue
            tasks.append(
                AtomicTask(
                    task_id=draft.draft_id,
                    worker="sql",
                    goal=draft.goal,
                    depends_on=list(draft.depends_on),
                    input_refs=list(draft.depends_on),
                    required=draft.required,
                    params={"query_spec": query_spec, "draft": draft},
                )
            )
            sql_task_ids.append(draft.draft_id)
        elif draft.task_kind == "text_retrieval":
            rag_spec = rag_spec_from_draft(draft)
            if not rag_spec:
                continue
            tasks.append(
                AtomicTask(
                    task_id=draft.draft_id,
                    worker="rag",
                    goal=draft.goal,
                    depends_on=list(draft.depends_on),
                    input_refs=list(draft.depends_on),
                    required=draft.required,
                    params={"rag_spec": rag_spec, "draft": draft},
                )
            )
        elif draft.task_kind == "calculation":
            depends_on = list(draft.depends_on or sql_task_ids)
            calc_spec = calc_spec_from_draft(draft)
            tasks.append(
                AtomicTask(
                    task_id=draft.draft_id,
                    worker="calculate",
                    goal=draft.goal,
                    depends_on=depends_on,
                    input_refs=depends_on,
                    required=draft.required,
                    params={"calc_spec": calc_spec, "draft": draft},
                )
            )
            calc_task_ids.append(draft.draft_id)
        elif draft.task_kind == "chart":
            depends_on = list(draft.depends_on or calc_task_ids or sql_task_ids)
            tasks.append(
                AtomicTask(
                    task_id=draft.draft_id,
                    worker="plot",
                    goal=draft.goal,
                    depends_on=depends_on,
                    input_refs=depends_on,
                    required=draft.required and bool(depends_on),
                    params={"plot_spec": plot_spec_from_draft(draft), "draft": draft},
                )
            )

    if not tasks:
        return None
    return TaskGraph(
        graph_id=str(uuid.uuid4()),
        original_query=query,
        tasks=tasks,
        synthesis_depends_on=[task.task_id for task in tasks if task.required],
    )


def query_spec_from_draft(draft: FinancialTaskDraft) -> Optional[QuerySpec]:
    if not draft.company or not draft.metrics:
        return None
    years = sorted(draft.years)
    return QuerySpec(
        companies=[draft.company],
        metrics=list(draft.metrics),
        report_year=years[0] if len(years) == 1 else None,
        report_period=draft.report_period,
        year_start=years[0] if len(years) >= 2 else None,
        year_end=years[-1] if len(years) >= 2 else None,
        mode="series" if len(years) >= 2 else "point",
    )


def rag_spec_from_draft(draft: FinancialTaskDraft) -> Optional[RAGSpec]:
    if not draft.company:
        return None
    return RAGSpec(
        company=draft.company,
        query=draft.source_query,
        n_results=5,
        report_year=draft.years[0] if len(draft.years) == 1 else None,
        report_period=draft.report_period,
        section_label=draft.section_label,
    )


def calc_spec_from_draft(draft: FinancialTaskDraft) -> CalculationSpec:
    return CalculationSpec(
        company=draft.company,
        report_year=draft.years[0] if len(draft.years) == 1 else None,
        report_period=draft.report_period,
        formulas=list(draft.metrics),
        source_metrics=list(draft.source_metrics),
    )


def plot_spec_from_draft(draft: FinancialTaskDraft) -> PlotSpec:
    return PlotSpec(
        title=draft.goal or None,
        chart_type=draft.chart_type or "auto",
        source_kind="query",
    )
