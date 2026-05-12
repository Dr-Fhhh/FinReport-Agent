"""Helpers for reading the lightweight indexed-report inventory."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from services.storage import get_conn


def _report_label(source_file: str, report_year: Any, report_period: str) -> str:
    period = str(report_period or "").strip()
    year = str(report_year or "").strip()
    if year and period:
        return f"{year} {period}"
    if year:
        return year
    return Path(source_file).stem or "未知财报"


def list_indexed_companies() -> List[Dict[str, Any]]:
    """Return companies that already have ingested RAG chunks."""
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT
                COALESCE(NULLIF(TRIM(company_name), ''), '未知公司') AS company_name,
                COALESCE(NULLIF(TRIM(ticker), ''), '') AS ticker,
                COALESCE(NULLIF(TRIM(source_file), ''), '') AS source_file,
                report_year,
                COALESCE(NULLIF(TRIM(report_period), ''), '') AS report_period
            FROM rag_chunks
            WHERE COALESCE(NULLIF(TRIM(source_file), ''), '') <> ''
            GROUP BY company_name, ticker, source_file, report_year, report_period
            ORDER BY company_name ASC, ticker ASC, report_year DESC, report_period ASC, source_file ASC
            """
        ).fetchall()
    finally:
        conn.close()

    companies: Dict[str, Dict[str, Any]] = {}
    for company_name, ticker, source_file, report_year, report_period in rows:
        key = f"{ticker}|{company_name}"
        company = companies.setdefault(
            key,
            {"company_name": str(company_name), "ticker": str(ticker or ""), "reports": []},
        )
        company["reports"].append(
            {
                "source_file": str(source_file),
                "report_year": report_year,
                "report_period": str(report_period or ""),
                "label": _report_label(str(source_file), report_year, str(report_period or "")),
            }
        )

    return list(companies.values())
