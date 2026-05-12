from __future__ import annotations

import re
from typing import List, Optional

from orchestration.state import AnalysisResult
from services.rag_service import DEFAULT_HYBRID_CANDIDATE_LIMIT, search_report_excerpts
from services.service_logging import get_service_logger
from utils.model import call_llm
from utils.prompts import ANALYSIS_SYSTEM_PROMPT


logger = get_service_logger("services.analysis")


class AnalysisService:
    def retrieve(
        self,
        company_name: str,
        query: str,
        n_results: int = 3,
        *,
        report_year: Optional[int] = None,
        report_period: Optional[str] = None,
        section_label: Optional[str] = None,
        candidate_limit: int = DEFAULT_HYBRID_CANDIDATE_LIMIT,
    ) -> dict:
        return search_report_excerpts(
            company_name=company_name,
            query=query,
            n_results=n_results,
            report_year=report_year,
            report_period=report_period,
            section_label=section_label,
            candidate_limit=candidate_limit,
        )

    def summarize(self, question: str, excerpts: List[str], sql_summary: Optional[str] = None) -> AnalysisResult:
        if not excerpts:
            return AnalysisResult(answer=sql_summary or "没有可用于总结的财报片段。", source="fallback")

        formatted_result = "\n".join(f"{index}. {excerpt}" for index, excerpt in enumerate(excerpts, start=1))
        prompt = f"问题：{question}\n\nSQL 摘要：\n{sql_summary or '无'}\n\n财报片段：\n{formatted_result}"
        try:
            response = call_llm(prompt=prompt, system_prompt=ANALYSIS_SYSTEM_PROMPT, role="analysis")
            answer = response.content if hasattr(response, "content") else str(response)
        except Exception:
            logger.exception("analysis llm failed")
            answer = self._build_fallback_answer(sql_summary, excerpts)
        return AnalysisResult(
            excerpts=excerpts,
            answer=answer.strip(),
            evidence_summary=self._build_evidence_summary(excerpts),
            source="rag",
        )

    def analyze(
        self,
        question: str,
        company_name: Optional[str],
        sql_summary: Optional[str] = None,
        *,
        n_results: int = 3,
        report_year: Optional[int] = None,
        report_period: Optional[str] = None,
        section_label: Optional[str] = None,
        candidate_limit: int = DEFAULT_HYBRID_CANDIDATE_LIMIT,
    ) -> AnalysisResult:
        logger.info("analysis start company=%s question=%s", company_name, question)
        if not company_name:
            answer = sql_summary or "没有识别到可分析的公司。"
            return AnalysisResult(answer=answer, source="fallback")

        rag_result = self.retrieve(
            company_name=company_name,
            query=question,
            n_results=n_results,
            report_year=report_year,
            report_period=report_period,
            section_label=section_label,
            candidate_limit=candidate_limit,
        )
        if not rag_result.get("success"):
            message = rag_result.get("error") or "没有找到可用的财报文本片段。"
            if sql_summary:
                message = f"{sql_summary}\n{message}"
            return AnalysisResult(answer=message, source="fallback")

        excerpts = self._extract_excerpts(rag_result.get("formatted_result", ""))
        if not excerpts:
            return AnalysisResult(answer=sql_summary or f"没有找到 {company_name} 可用于分析的财报片段。", source="fallback")
        return self.summarize(question=question, excerpts=excerpts, sql_summary=sql_summary)

    @staticmethod
    def _extract_excerpts(formatted_result: str) -> List[str]:
        lines = [line.strip() for line in formatted_result.splitlines() if line.strip()]
        return [line for line in lines if not line.startswith("Found ") and not line.startswith("--- Excerpt")][:20]

    @staticmethod
    def _build_evidence_summary(excerpts: List[str]) -> str:
        cleaned = [re.sub(r"\s+", " ", excerpt.replace("\uf06c", " ")).strip() for excerpt in excerpts if excerpt.strip()]
        return "\n".join(cleaned[:3])

    @classmethod
    def _build_fallback_answer(cls, sql_summary: Optional[str], excerpts: List[str]) -> str:
        evidence = cls._build_evidence_summary(excerpts)
        parts: List[str] = []
        if sql_summary:
            parts.append(sql_summary)
        if evidence:
            parts.append("相关文本证据：")
            parts.append(evidence)
        else:
            parts.append("已有财报片段不足以生成更深入的分析。")
        return "\n".join(parts)
