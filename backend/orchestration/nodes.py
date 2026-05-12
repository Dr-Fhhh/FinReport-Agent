from __future__ import annotations

import re
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestration.financial_task_parser import build_financial_task_plan
from orchestration.router import classify_user_query
from orchestration.state import (
    AgentState,
    ArtifactRef,
    AtomicTask,
    CalculationSpec,
    DownloadSpec,
    PlotSpec,
    QuerySpec,
    RAGSpec,
    ScratchpadItem,
    SynthesisPacket,
    TaskExecutionRecord,
)
from orchestration.task_graph import build_task_graph
from services.analysis_service import AnalysisService
from services.calculation_service import CalculationService
from services.chart_service import ChartService
from services.cninfo_service import CNInfoDownloadService
from services.company_catalog_service import CompanyCatalogService
from services.financial_data_service import FinancialDataService
from services.service_logging import get_service_logger
from utils.model import call_llm
from utils.prompts import (
    GENERAL_CHAT_SYSTEM_PROMPT,
    SYNTHESIZER_SYSTEM_PROMPT,
    build_general_chat_user_prompt,
    build_synthesis_user_prompt,
)


logger = get_service_logger("orchestration.nodes")


DOWNLOAD_REPORT_TYPES = {
    "年度报告": ["年度报告", "年报", "年度财报", "全年财报"],
    "半年度报告": ["半年度报告", "半年度", "半年报", "中报", "半年度财报"],
    "一季度报告": ["一季度报告", "一季报", "第一季度报告"],
    "三季度报告": ["三季度报告", "三季报", "第三季度报告"],
}
DOWNLOAD_WORDS = {"下载", "拉取", "抓取", "获取"}
IMPORT_WORDS = {"导入", "上传", "载入", "入库", "处理待入库"}


class AgentRuntime:
    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = base_dir or Path(__file__).resolve().parents[1]
        self.catalog = CompanyCatalogService(self.base_dir)
        self.chart_service = ChartService(self.base_dir)
        self.query_service = FinancialDataService()
        self.analysis_service = AnalysisService()
        self.calculation_service = CalculationService()
        self.download_service = CNInfoDownloadService()

    def entry_node(self, state: AgentState) -> AgentState:
        query = state.get("user_query", "")
        route = classify_user_query(query)
        normalized_query = self._normalize(query)

        logger.info("query=%s route=%s", query, route.route_kind)

        if route.route_kind == "general_chat":
            return {
                "route_kind": "general_chat",
                "normalized_query": normalized_query,
                "next_node": "general_chat",
            }

        if route.route_kind == "data_operation":
            operation = self._build_data_operation(query)
            if operation.get("final_message"):
                return {
                    "route_kind": "data_operation",
                    "normalized_query": normalized_query,
                    "resolved_entities": operation.get("companies", []),
                    "download_spec": operation.get("download_spec"),
                    "final_messages": [self._text_message(operation["final_message"])],
                    "next_node": "end",
                }
            return {
                "route_kind": "data_operation",
                "normalized_query": normalized_query,
                "resolved_entities": operation.get("companies", []),
                "download_spec": operation.get("download_spec"),
                "next_node": "download_worker",
            }

        task_plan = build_financial_task_plan(
            query,
            catalog=self.catalog,
        )

        if task_plan and task_plan.tasks:
            logger.info(
                "planner_resolved=%s",
                [{"id": t.draft_id, "kind": t.task_kind, "company": getattr(t.company, "company_name", None), "metrics": t.metrics, "years": t.years, "depends_on": t.depends_on} for t in task_plan.tasks],
            )
        elif task_plan and task_plan.notes:
            logger.info("planner_clarification=%s", task_plan.notes)
        else:
            logger.info("planner_no_output")

        if task_plan and task_plan.notes and not task_plan.tasks:
            return {
                "route_kind": "financial_qa",
                "normalized_query": normalized_query,
                "financial_task_plan": task_plan,
                "final_messages": [self._text_message(self._clarification_message(task_plan.notes))],
                "next_node": "end",
            }

        task_graph = build_task_graph(query, task_plan)
        if not task_graph or not task_graph.tasks:
            return {
                "route_kind": "financial_qa",
                "normalized_query": normalized_query,
                "financial_task_plan": task_plan,
                "final_messages": [self._text_message("我还需要你补充公司、年份、指标或文本主题，才能继续查询。")],
                "next_node": "end",
            }

        return {
            "route_kind": "financial_qa",
            "normalized_query": normalized_query,
            "resolved_entities": self._entities_from_plan(task_plan),
            "financial_task_plan": task_plan,
            "task_graph": task_graph,
            "next_node": "task_executor",
        }

    def general_chat_node(self, state: AgentState) -> AgentState:
        response = call_llm(
            prompt=build_general_chat_user_prompt(state.get("user_query", "")),
            system_prompt=GENERAL_CHAT_SYSTEM_PROMPT,
            role="general_chat",
        )
        answer = response.content if hasattr(response, "content") else str(response)
        return {"final_messages": [self._text_message(answer)], "next_node": "end"}

    def task_executor_node(self, state: AgentState) -> AgentState:
        task_graph = state.get("task_graph")
        if not task_graph or not task_graph.tasks:
            return {"next_node": "synthesizer"}

        records: Dict[str, TaskExecutionRecord] = {item.task_id: item for item in state.get("execution_records", [])}
        artifact_refs = list(state.get("artifact_refs", []))
        scratchpad = list(state.get("scratchpad", []))
        image_paths = list(state.get("artifacts", []))
        errors = list(state.get("errors", []))

        while True:
            terminal = {
                task_id
                for task_id, record in records.items()
                if record.status in {"succeeded", "failed", "skipped"}
            }
            pending = [task for task in task_graph.tasks if task.task_id not in terminal]
            if not pending:
                break

            ready = [
                task
                for task in pending
                if all(dep_id in terminal and records[dep_id].status == "succeeded" for dep_id in task.depends_on)
            ]
            if not ready:
                for task in pending:
                    failed_deps = [
                        dep_id
                        for dep_id in task.depends_on
                        if dep_id in records and records[dep_id].status != "succeeded"
                    ]
                    message = (
                        f"Task {task.task_id} skipped because dependencies failed: {', '.join(failed_deps)}"
                        if failed_deps
                        else f"Task {task.task_id} skipped because dependencies are unresolved."
                    )
                    records[task.task_id] = TaskExecutionRecord(
                        task_id=task.task_id,
                        worker=task.worker,
                        status="skipped",
                        summary=message,
                        error=message,
                        finished_at=datetime.now().isoformat(timespec="seconds"),
                    )
                    errors.append(message)
                logger.warning("task graph stalled, skipped tasks=%s", [task.task_id for task in pending])
                break

            with ThreadPoolExecutor(max_workers=min(4, len(ready))) as executor:
                futures = {
                    executor.submit(self._execute_atomic_task_with_retries, task, state, artifact_refs): task
                    for task in ready
                }
                for future in as_completed(futures):
                    task = futures[future]
                    record, artifact = future.result()
                    records[task.task_id] = record
                    if artifact:
                        artifact_refs.append(artifact)
                        image_paths.extend(artifact.artifact_paths)
                    if record.error:
                        errors.append(record.error)
                    scratchpad.append(
                        ScratchpadItem(
                            id=str(uuid.uuid4()),
                            worker=task.worker,
                            goal=task.goal or task.task_id,
                            status=record.status,
                            summary=record.summary,
                            payload=artifact.payload if artifact else {"error": record.error},
                            artifact_paths=artifact.artifact_paths if artifact else [],
                            created_at=record.finished_at or datetime.now().isoformat(timespec="seconds"),
                        )
                    )

        return {
            "execution_records": list(records.values()),
            "artifact_refs": artifact_refs,
            "scratchpad": scratchpad,
            "artifacts": self._dedupe_strings(image_paths),
            "errors": self._dedupe_strings(errors),
            "next_node": "synthesizer",
        }

    def download_worker_node(self, state: AgentState) -> AgentState:
        spec = state.get("download_spec")
        if not spec:
            return self._worker_error(state, "download", "缺少下载参数。")

        request_spec = DownloadSpec(
            company_queries=list(spec.company_queries),
            companies=list(spec.companies),
            report_type=spec.report_type,
            start_year=spec.start_year,
            end_year=spec.end_year,
            file_format=spec.file_format,
            auto_process=False,
        )
        result = self.download_service.run(request_spec)
        artifact_paths = self._collect_download_paths(result.details)
        ingestion_result = self._build_download_ingestion_state(artifact_paths)
        summary = self._build_download_summary(result.summary, ingestion_result)
        if artifact_paths:
            summary += "\n下载后的文件已保存，但不会自动提取或建库。请在界面点击“处理待入库文件”后再继续分析。"

        errors = list(state.get("errors", []))
        if not result.success:
            errors.append(result.summary)
        for item in ingestion_result["failed_files"]:
            errors.append(f"{Path(item['file_path']).name}: {item['error']}")

        return {
            "scratchpad": self._append_scratchpad(
                state,
                worker="download",
                goal="下载财报文件",
                status="success" if result.success else "error",
                summary=summary,
                payload={
                    "download_success": result.success,
                    "download_details": result.details,
                    "ingestion": ingestion_result,
                    "ready_for_analysis": ingestion_result["ready_for_analysis"],
                },
                artifact_paths=artifact_paths,
            ),
            "artifacts": list(state.get("artifacts", [])) + artifact_paths,
            "errors": errors,
            "final_messages": [self._text_message(summary)],
            "next_node": "end",
        }

    def synthesizer_node(self, state: AgentState) -> AgentState:
        packet = self._build_synthesis_packet(state)
        response = call_llm(
            prompt=build_synthesis_user_prompt(asdict(packet)),
            system_prompt=SYNTHESIZER_SYSTEM_PROMPT,
            role="synthesizer",
        )
        answer = response.content if hasattr(response, "content") else str(response)

        messages: List[Dict[str, str]] = [self._text_message(answer)]
        for path in self._unique_image_paths(state.get("artifacts", [])):
            messages.append(self._image_message(path))
        return {"synthesis_packet": packet, "final_messages": messages, "next_node": "end"}

    def _execute_atomic_task_with_retries(
        self,
        task: AtomicTask,
        state: AgentState,
        artifact_refs: List[ArtifactRef],
    ) -> tuple[TaskExecutionRecord, Optional[ArtifactRef]]:
        started_at = datetime.now().isoformat(timespec="seconds")
        last_error = ""
        for attempt in range(task.max_retries + 1):
            try:
                artifact = self._execute_atomic_task(task, artifact_refs)
                finished_at = datetime.now().isoformat(timespec="seconds")
                return (
                    TaskExecutionRecord(
                        task_id=task.task_id,
                        worker=task.worker,
                        status="succeeded",
                        summary=artifact.summary,
                        artifact_id=artifact.artifact_id,
                        retry_count=attempt,
                        started_at=started_at,
                        finished_at=finished_at,
                    ),
                    artifact,
                )
            except Exception as exc:
                last_error = str(exc)
                logger.exception("atomic task failed task_id=%s attempt=%s", task.task_id, attempt + 1)

        finished_at = datetime.now().isoformat(timespec="seconds")
        summary = f"{task.goal or task.task_id} failed: {last_error}"
        return (
            TaskExecutionRecord(
                task_id=task.task_id,
                worker=task.worker,
                status="failed",
                summary=summary,
                error=summary,
                retry_count=task.max_retries,
                started_at=started_at,
                finished_at=finished_at,
            ),
            ArtifactRef(
                artifact_id=str(uuid.uuid4()),
                task_id=task.task_id,
                kind="failure",
                summary=summary,
                payload={"error": last_error, "worker": task.worker},
            ),
        )

    def _execute_atomic_task(self, task: AtomicTask, artifact_refs: List[ArtifactRef]) -> ArtifactRef:
        if task.worker == "sql":
            return self._execute_sql_task(task)
        if task.worker == "rag":
            return self._execute_rag_task(task, artifact_refs)
        if task.worker == "calculate":
            return self._execute_calc_task(task, artifact_refs)
        if task.worker == "plot":
            return self._execute_plot_task(task, artifact_refs)
        raise ValueError(f"Unsupported atomic worker: {task.worker}")

    def _execute_sql_task(self, task: AtomicTask) -> ArtifactRef:
        query_spec = task.params.get("query_spec")
        if not isinstance(query_spec, QuerySpec):
            raise ValueError("SQL task missing query_spec")
        result = self.query_service.run(query_spec)
        return ArtifactRef(
            artifact_id=str(uuid.uuid4()),
            task_id=task.task_id,
            kind="metric",
            summary=result.summary,
            payload=asdict(result),
        )

    def _execute_rag_task(self, task: AtomicTask, artifact_refs: List[ArtifactRef]) -> ArtifactRef:
        rag_spec = task.params.get("rag_spec")
        if not isinstance(rag_spec, RAGSpec) or not rag_spec.company:
            raise ValueError("RAG task missing rag_spec.company")
        input_artifacts = self._artifacts_for_task(artifact_refs, task.input_refs)
        sql_summary = rag_spec.sql_summary or "\n".join(artifact.summary for artifact in input_artifacts if artifact.kind == "metric")
        result = self.analysis_service.analyze(
            question=rag_spec.query,
            company_name=rag_spec.company.company_name,
            sql_summary=sql_summary or None,
            n_results=rag_spec.n_results,
            report_year=rag_spec.report_year,
            report_period=rag_spec.report_period,
            section_label=rag_spec.section_label,
            candidate_limit=rag_spec.candidate_limit,
        )
        return ArtifactRef(
            artifact_id=str(uuid.uuid4()),
            task_id=task.task_id,
            kind="evidence",
            summary=result.answer or result.evidence_summary or "No evidence summary was generated.",
            payload=asdict(result),
        )

    def _execute_calc_task(self, task: AtomicTask, artifact_refs: List[ArtifactRef]) -> ArtifactRef:
        calc_spec = task.params.get("calc_spec")
        if not isinstance(calc_spec, CalculationSpec):
            raise ValueError("Calculation task missing calc_spec")
        input_artifacts = self._artifacts_for_task(artifact_refs, task.input_refs)
        result = self.calculation_service.calculate(self._merge_metric_payloads(input_artifacts), calc_spec)
        payload = asdict(result)
        payload.update(
            {
                "company_name": calc_spec.company.company_name if calc_spec.company else "",
                "report_year": calc_spec.report_year,
                "report_period": calc_spec.report_period,
                "formulas": list(calc_spec.formulas),
                "source_metrics": list(calc_spec.source_metrics),
            }
        )
        return ArtifactRef(
            artifact_id=str(uuid.uuid4()),
            task_id=task.task_id,
            kind="calculation",
            summary=result.summary,
            payload=payload,
        )

    def _execute_plot_task(self, task: AtomicTask, artifact_refs: List[ArtifactRef]) -> ArtifactRef:
        plot_spec = task.params.get("plot_spec") or PlotSpec()
        if not isinstance(plot_spec, PlotSpec):
            raise ValueError("Plot task missing plot_spec")

        chart_data, y_label = self._chart_data_from_artifacts(self._artifacts_for_task(artifact_refs, task.input_refs))
        if not chart_data:
            raise ValueError("No chartable metric data is available.")

        image_path = self.chart_service.render_query_result(
            chart_data,
            title=plot_spec.title or task.goal or "财务图表",
            chart_type=plot_spec.chart_type,
            y_label=y_label,
        )
        if not image_path:
            raise ValueError("Chart generation failed.")
        return ArtifactRef(
            artifact_id=str(uuid.uuid4()),
            task_id=task.task_id,
            kind="chart",
            summary="Chart generated.",
            payload={"image_path": image_path},
            artifact_paths=[image_path],
        )

    def _build_synthesis_packet(self, state: AgentState) -> SynthesisPacket:
        graph = state.get("task_graph")
        plan = state.get("financial_task_plan")
        records = {record.task_id: record for record in state.get("execution_records", [])}
        artifacts = {artifact.task_id: artifact for artifact in state.get("artifact_refs", [])}

        task_results: List[Dict[str, Any]] = []
        if graph:
            for task in graph.tasks:
                record = records.get(task.task_id)
                artifact = artifacts.get(task.task_id)
                task_results.append(
                    {
                        "worker": task.worker,
                        "goal": task.goal,
                        "depends_on": task.depends_on,
                        "input_refs": task.input_refs,
                        "required": task.required,
                        "status": record.status if record else "pending",
                        "summary": record.summary if record else "",
                        "error": record.error if record else None,
                        "retry_count": record.retry_count if record else 0,
                        "artifact": self._compact_artifact(artifact),
                    }
                )
        else:
            for item in state.get("scratchpad", []):
                task_results.append(
                    {
                        "worker": item.worker,
                        "goal": item.goal,
                        "status": item.status,
                        "summary": item.summary,
                        "error": item.payload.get("error_message") or item.payload.get("error"),
                        "artifact": {"kind": item.worker, "payload": item.payload, "artifact_paths": item.artifact_paths},
                    }
                )

        return SynthesisPacket(
            user_query=state.get("user_query", ""),
            task_plan=self._task_plan_brief(plan, graph),
            task_results=task_results,
            errors=self._dedupe_strings(list(state.get("errors", []))),
            artifact_paths=self._unique_image_paths(state.get("artifacts", [])),
        )

    @staticmethod
    def _task_plan_brief(plan: Any, graph: Any) -> Dict[str, Any]:
        drafts = []
        for draft in getattr(plan, "tasks", []) if plan else []:
            drafts.append(
                {
                    "task_kind": draft.task_kind,
                    "goal": draft.goal,
                    "raw_company": draft.raw_company,
                    "raw_metrics": draft.raw_metrics,
                    "company_name": draft.company.company_name if draft.company else "",
                    "metrics": draft.metrics,
                    "source_metrics": draft.source_metrics,
                    "years": draft.years,
                    "report_period": draft.report_period,
                    "text_focus": draft.text_focus,
                    "section_label": draft.section_label,
                    "chart_type": draft.chart_type,
                    "depends_on": draft.depends_on,
                    "required": draft.required,
                }
            )
        graph_tasks = [
            {
                "worker": task.worker,
                "goal": task.goal,
                "depends_on": task.depends_on,
                "input_refs": task.input_refs,
                "required": task.required,
            }
            for task in getattr(graph, "tasks", []) if graph
        ]
        return {"logical_tasks": drafts, "execution_graph": graph_tasks}

    def _compact_artifact(self, artifact: Optional[ArtifactRef]) -> Dict[str, Any]:
        if not artifact:
            return {}
        return {
            "kind": artifact.kind,
            "summary": artifact.summary,
            "payload": self._compact_payload(artifact.kind, artifact.payload),
            "artifact_paths": artifact.artifact_paths,
        }

    def _compact_payload(self, kind: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if kind == "metric":
            return {"facts": self._metric_facts(payload), "unit": payload.get("unit")}
        if kind == "evidence":
            return {
                "answer": payload.get("answer", ""),
                "evidence_summary": payload.get("evidence_summary", ""),
                "excerpts": list(payload.get("excerpts", []))[:5],
                "source": payload.get("source"),
            }
        if kind == "calculation":
            return {
                "values": payload.get("values", {}),
                "missing_metrics": payload.get("missing_metrics", []),
                "source_metrics": payload.get("source_metrics", []),
            }
        if kind == "chart":
            return {"image_path": payload.get("image_path")}
        if kind == "failure":
            return {"error": payload.get("error"), "worker": payload.get("worker")}
        return payload

    @staticmethod
    def _metric_facts(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        facts: List[Dict[str, Any]] = []
        for item in payload.get("data", {}).get("items", []):
            if item.get("kind") == "point":
                facts.append(
                    {
                        "company_name": item.get("company_name"),
                        "metric": item.get("metric"),
                        "report_year": item.get("report_year"),
                        "report_period": item.get("report_period"),
                        "metric_value": item.get("metric_value"),
                        "unit": item.get("unit"),
                    }
                )
            elif item.get("kind") == "series":
                facts.append(
                    {
                        "company_name": item.get("company_name"),
                        "metric": item.get("metric"),
                        "rows": item.get("rows", []),
                        "unit": item.get("unit"),
                    }
                )
            elif item.get("kind") == "empty":
                facts.append(
                    {
                        "company_name": item.get("company_name"),
                        "metric": item.get("metric"),
                        "message": item.get("message"),
                    }
                )
        return facts

    @staticmethod
    def _merge_metric_payloads(artifact_refs: List[ArtifactRef]) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        for artifact in artifact_refs:
            if artifact.kind == "metric":
                items.extend(artifact.payload.get("data", {}).get("items", []))
        return {"data": {"items": items}}

    @staticmethod
    def _artifacts_for_task(artifact_refs: List[ArtifactRef], input_refs: List[str]) -> List[ArtifactRef]:
        if not input_refs:
            return []
        allowed = set(input_refs)
        return [artifact for artifact in artifact_refs if artifact.task_id in allowed or artifact.artifact_id in allowed]

    @staticmethod
    def _chart_data_from_artifacts(artifact_refs: List[ArtifactRef]) -> tuple[Optional[Dict[str, Any]], str]:
        items: List[Dict[str, Any]] = []
        metrics: List[str] = []
        companies: List[str] = []
        unit = ""
        mode = "point"
        for artifact in artifact_refs:
            if artifact.kind == "metric":
                for item in artifact.payload.get("data", {}).get("items", []):
                    if item.get("kind") not in {"point", "series"}:
                        continue
                    items.append(item)
                    mode = "series" if item.get("kind") == "series" else mode
                    if item.get("metric") and item["metric"] not in metrics:
                        metrics.append(item["metric"])
                    if item.get("company_name") and item["company_name"] not in companies:
                        companies.append(item["company_name"])
                    if not unit and item.get("unit"):
                        unit = item["unit"]
            elif artifact.kind == "calculation":
                calc_items = AgentRuntime._chart_points_from_calculation(artifact.payload)
                items.extend(calc_items)
                for item in calc_items:
                    if item.get("metric") and item["metric"] not in metrics:
                        metrics.append(item["metric"])
                    if item.get("company_name") and item["company_name"] not in companies:
                        companies.append(item["company_name"])
                    if not unit and item.get("unit"):
                        unit = item["unit"]
        if not items:
            return None, "数值"
        return {"items": items, "mode": mode, "metrics": metrics, "companies": companies}, unit or "数值"

    @staticmethod
    def _chart_points_from_calculation(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        points: List[Dict[str, Any]] = []
        company_name = payload.get("company_name") or "计算结果"
        for formula, value_item in (payload.get("values") or {}).items():
            entries = value_item if isinstance(value_item, list) else [value_item]
            for entry in entries:
                if not isinstance(entry, dict):
                    value = entry
                    entry = {}
                else:
                    value = entry.get("value")
                if not isinstance(value, (int, float)):
                    continue
                metric = entry.get("metric") or formula
                points.append(
                    {
                        "kind": "point",
                        "company_name": entry.get("company_name") or company_name,
                        "metric": f"{metric}_{formula}" if metric != formula else formula,
                        "metric_value": value,
                        "unit": entry.get("unit", ""),
                        "report_year": entry.get("to_year") or entry.get("report_year") or payload.get("report_year"),
                        "report_period": entry.get("report_period") or payload.get("report_period"),
                    }
                )
        return points

    def _build_data_operation(self, query: str) -> Dict[str, Any]:
        wants_download = any(word in query for word in DOWNLOAD_WORDS)
        wants_import = any(word in query for word in IMPORT_WORDS)
        if wants_import and not wants_download:
            return {
                "final_message": "文件上传或导入需要先在界面完成文件选择，然后点击“处理待入库文件”。我这边不会自动触发 MinerU 解析和入库，以免误跑耗时流程。",
                "companies": self.catalog.resolve_mentions(query),
                "download_spec": None,
            }
        if not wants_download:
            return {
                "final_message": "这个数据操作需要在界面里手动执行。你可以先上传文件，再点击“处理待入库文件”；如果要我下载财报，请告诉我公司和年份。",
                "companies": self.catalog.resolve_mentions(query),
                "download_spec": None,
            }

        companies = self.catalog.resolve_mentions(query)
        if not companies:
            for candidate in self._extract_download_company_names(query):
                match = self.catalog.resolve_company(candidate)
                if match:
                    companies.append(match)
        if not companies:
            return {
                "final_message": "我还没有匹配到要下载的上市公司。请补充证券代码、公司全称或常用简称，例如“下载平安银行2024年年报”。",
                "companies": [],
                "download_spec": None,
            }

        years = [int(value) for value in re.findall(r"(20\d{2})", query)]
        return {
            "final_message": "",
            "companies": companies,
            "download_spec": DownloadSpec(
                company_queries=[item.raw_name or item.company_name for item in companies],
                companies=companies,
                report_type=self._extract_download_report_type(query),
                start_year=years[0] if years else None,
                end_year=years[-1] if years else (years[0] if years else None),
                file_format="PDF",
                auto_process=False,
            ),
        }

    @staticmethod
    def _clarification_message(notes: str) -> str:
        text = re.sub(r"^(需要用户补充信息[:：]?|请确认[:：]?|clarification[:：]?)", "", str(notes or "").strip(), flags=re.I)
        text = text.rstrip("。")
        if not text:
            text = "请补充公司、年份、指标或你想看的财报文本主题"
        return f"我需要先确认一下：{text}。你补充后，我就可以继续查。"

    @staticmethod
    def _entities_from_plan(plan: Any) -> List[Any]:
        entities: List[Any] = []
        seen: set[str] = set()
        for draft in getattr(plan, "tasks", []) if plan else []:
            company = getattr(draft, "company", None)
            key = getattr(company, "company_id", None) or getattr(company, "company_name", "")
            if company and key and key not in seen:
                seen.add(key)
                entities.append(company)
        return entities

    @staticmethod
    def _build_download_ingestion_state(artifact_paths: List[str]) -> Dict[str, Any]:
        return {
            "processed_files": [],
            "failed_files": [],
            "pending_files": artifact_paths,
            "ready_for_analysis": False,
        }

    @staticmethod
    def _build_download_summary(download_summary: str, ingestion_result: Dict[str, Any]) -> str:
        parts = [download_summary]
        parts.extend(
            f"{Path(item['file_path']).name}: {item['error']}"
            for item in ingestion_result["failed_files"]
        )
        return "\n".join(part for part in parts if part)

    @staticmethod
    def _normalize(text: str) -> str:
        return re.sub(r"\s+", "", str(text or "")).lower()

    def _extract_download_company_names(self, query: str) -> List[str]:
        patterns = [
            r"(?:下载|拉取|抓取|获取)(.+?)(?:20\d{2}年|年报|年度报告|半年报|半年度报告|中报|一季报|一季度报告|三季报|三季度报告)",
            r"(?:下载|拉取|抓取|获取)(.+?)(?:财报|报告)",
        ]
        candidates: List[str] = []
        for pattern in patterns:
            for match in re.finditer(pattern, query):
                parts = re.split(r"[、，,和与及]", match.group(1))
                candidates.extend([part.strip() for part in parts if part.strip()])
        return list(dict.fromkeys(candidates))

    @staticmethod
    def _extract_download_report_type(query: str) -> str:
        candidates: List[tuple[int, str]] = []
        for canonical, aliases in DOWNLOAD_REPORT_TYPES.items():
            for alias in aliases:
                if alias in query:
                    candidates.append((len(alias), canonical))
        if not candidates:
            return "年度报告"
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    @staticmethod
    def _text_message(content: str) -> Dict[str, str]:
        return {"id": f"text-{uuid.uuid4()}", "role": "bot", "type": "text", "content": content.strip()}

    @staticmethod
    def _image_message(path: str) -> Dict[str, str]:
        return {"id": f"image-{uuid.uuid4()}", "role": "bot", "type": "image", "content": path}

    def _worker_error(self, state: AgentState, worker: str, message: str) -> AgentState:
        return {
            "scratchpad": self._append_scratchpad(
                state,
                worker=worker,
                goal=f"{worker} 执行失败",
                status="error",
                summary=message,
                payload={
                    "error_code": "worker_error",
                    "error_message": message,
                    "error_class": "missing_input",
                    "retryable": False,
                },
            ),
            "errors": list(state.get("errors", [])) + [message],
            "final_messages": [self._text_message(message)],
            "next_node": "end",
        }

    def _append_scratchpad(
        self,
        state: AgentState,
        *,
        worker: str,
        goal: str,
        status: str,
        summary: str,
        payload: Dict[str, Any],
        artifact_paths: Optional[List[str]] = None,
    ) -> List[ScratchpadItem]:
        item = ScratchpadItem(
            id=str(uuid.uuid4()),
            worker=worker,
            goal=goal,
            status=status,
            summary=summary,
            payload=payload,
            artifact_paths=artifact_paths or [],
            created_at=datetime.now().isoformat(timespec="seconds"),
        )
        return list(state.get("scratchpad", [])) + [item]

    @staticmethod
    def _collect_download_paths(details: Dict[str, Any]) -> List[str]:
        artifact_paths: List[str] = []
        seen: set[str] = set()
        for result in details.get("results", []) if isinstance(details, dict) else []:
            for key in ("downloaded_files", "skipped_files"):
                for item in result.get(key, []):
                    file_path = item.get("file_path")
                    if file_path and file_path not in seen:
                        seen.add(file_path)
                        artifact_paths.append(file_path)
        return artifact_paths

    @staticmethod
    def _unique_image_paths(paths: List[str]) -> List[str]:
        unique: List[str] = []
        for path in paths:
            if isinstance(path, str) and path.lower().endswith((".png", ".jpg", ".jpeg")) and path not in unique:
                unique.append(path)
        return unique

    @staticmethod
    def _dedupe_strings(values: List[str]) -> List[str]:
        unique: List[str] = []
        for value in values:
            if isinstance(value, str) and value and value not in unique:
                unique.append(value)
        return unique
