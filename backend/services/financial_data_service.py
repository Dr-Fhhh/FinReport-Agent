from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from orchestration.state import CompanyMatch, QueryResult, QuerySpec
from services.service_logging import get_service_logger
from services.storage import get_conn
from utils.report_types import METRIC_ALIASES


logger = get_service_logger("services.financial_data")


class MetricQueryService:
    def fetch_point(
        self,
        company: CompanyMatch,
        metric: str,
        report_year: Optional[int],
        report_period: str,
        segment: str = "Total",
    ) -> Dict[str, Any] | None:
        resolved_year = report_year or self.latest_year(company, metric, report_period)
        if resolved_year is None:
            return None

        conn = get_conn()
        cur = conn.cursor()
        try:
            for ticker in self._candidate_tickers(company):
                row = cur.execute(
                    """
                    SELECT metric_value, unit, report_year, report_period
                    FROM financial_metrics
                    WHERE ticker = ? AND metric_name = ? AND report_year = ? AND report_period = ? AND segment = ?
                    ORDER BY id ASC
                    LIMIT 1;
                    """,
                    (ticker, metric, resolved_year, report_period, segment),
                ).fetchone()
                if row:
                    return {
                        "metric_value": row[0],
                        "unit": row[1],
                        "report_year": row[2],
                        "report_period": row[3],
                        "ticker": ticker,
                    }
        finally:
            cur.close()
            conn.close()
        return None

    def fetch_series(self, company: CompanyMatch, metric: str, spec: QuerySpec) -> List[Dict[str, Any]]:
        tickers = self._candidate_tickers(company)
        if not tickers:
            return []

        conn = get_conn()
        cur = conn.cursor()
        try:
            placeholders = ", ".join("?" for _ in tickers)
            query = f"""
                SELECT ticker, report_year, report_period, metric_value, unit, id
                FROM financial_metrics
                WHERE ticker IN ({placeholders}) AND metric_name = ? AND segment = ?
            """
            params: List[Any] = [*tickers, metric, spec.segment]
            if spec.report_period and spec.report_period != "FY":
                query += " AND report_period = ?"
                params.append(spec.report_period)
            if spec.year_start is not None:
                query += " AND report_year >= ?"
                params.append(spec.year_start)
            if spec.year_end is not None:
                query += " AND report_year <= ?"
                params.append(spec.year_end)
            query += " ORDER BY report_year ASC, id ASC"
            rows = cur.execute(query, params).fetchall()
        finally:
            cur.close()
            conn.close()

        if not rows:
            return []

        rank_map = {ticker: index for index, ticker in enumerate(tickers)}
        best_rows: Dict[tuple[int, str], Dict[str, Any]] = {}
        for ticker, report_year, report_period, metric_value, unit, row_id in rows:
            key = (report_year, report_period)
            candidate = {
                "ticker": ticker,
                "report_year": report_year,
                "report_period": report_period,
                "metric_value": metric_value,
                "unit": unit,
                "row_id": row_id,
                "rank": rank_map.get(ticker, len(rank_map)),
            }
            existing = best_rows.get(key)
            if existing is None or (candidate["rank"], candidate["row_id"]) < (existing["rank"], existing["row_id"]):
                best_rows[key] = candidate

        series_rows = sorted(best_rows.values(), key=lambda item: (item["report_year"], item["report_period"]))
        if spec.k_years:
            series_rows = series_rows[-spec.k_years :]

        return [
            {
                "report_year": row["report_year"],
                "report_period": row["report_period"],
                "metric_value": row["metric_value"],
                "unit": row["unit"],
                "label": str(row["report_year"]) if row["report_period"] == "FY" else f"{row['report_year']} {row['report_period']}",
                "ticker": row["ticker"],
            }
            for row in series_rows
        ]

    def latest_year(self, company: CompanyMatch, metric: str, report_period: str) -> Optional[int]:
        tickers = self._candidate_tickers(company)
        if not tickers:
            return None

        conn = get_conn()
        cur = conn.cursor()
        try:
            placeholders = ", ".join("?" for _ in tickers)
            rows = cur.execute(
                f"""
                SELECT ticker, report_year, id
                FROM financial_metrics
                WHERE ticker IN ({placeholders}) AND metric_name = ? AND report_period = ?
                ORDER BY report_year DESC, id ASC;
                """,
                [*tickers, metric, report_period],
            ).fetchall()
        finally:
            cur.close()
            conn.close()

        if not rows:
            return None

        rank_map = {ticker: index for index, ticker in enumerate(tickers)}
        rows = sorted(rows, key=lambda item: (-int(item[1]), rank_map.get(item[0], len(rank_map)), int(item[2])))
        return int(rows[0][1])

    def list_available_records(self, company: CompanyMatch, metric: str) -> List[str]:
        tickers = self._candidate_tickers(company)
        if not tickers:
            return []

        conn = get_conn()
        cur = conn.cursor()
        try:
            placeholders = ", ".join("?" for _ in tickers)
            rows = cur.execute(
                f"""
                SELECT ticker, report_year, report_period, id
                FROM financial_metrics
                WHERE ticker IN ({placeholders}) AND metric_name = ?
                ORDER BY report_year ASC, id ASC;
                """,
                [*tickers, metric],
            ).fetchall()
        finally:
            cur.close()
            conn.close()

        rank_map = {ticker: index for index, ticker in enumerate(tickers)}
        best_rows: Dict[tuple[int, str], tuple[str, int]] = {}
        for ticker, report_year, report_period, row_id in rows:
            key = (int(report_year), str(report_period))
            candidate = (ticker, int(row_id))
            existing = best_rows.get(key)
            if existing is None or (rank_map.get(candidate[0], len(rank_map)), candidate[1]) < (rank_map.get(existing[0], len(rank_map)), existing[1]):
                best_rows[key] = candidate
        return [f"{year} {period}" for year, period in sorted(best_rows.keys())]

    @staticmethod
    def _candidate_tickers(company: CompanyMatch) -> List[str]:
        ordered: List[str] = []
        for ticker in company.data_tickers or []:
            if ticker and ticker not in ordered:
                ordered.append(ticker)
        for ticker in [company.stock_code, company.download_code, company.ticker]:
            if ticker and ticker not in ordered:
                ordered.append(ticker)
        return ordered


class FinancialDataService:
    def __init__(self) -> None:
        self.metric_query = MetricQueryService()

    def run(self, spec: QuerySpec) -> QueryResult:
        logger.info(
            "query start companies=%s metrics=%s mode=%s report_year=%s range=%s-%s k_years=%s period=%s",
            [company.company_name for company in spec.companies],
            spec.metrics,
            spec.mode,
            spec.report_year,
            spec.year_start,
            spec.year_end,
            spec.k_years,
            spec.report_period,
        )
        if not spec.companies or not spec.metrics:
            return QueryResult(kind="empty", data={"items": [], "chart_data": None}, summary="没有识别到可查询的公司或财务指标。")

        items = self._expand_query(spec)
        valid_items = [item for item in items if item["kind"] in {"point", "series"}]
        data = {
            "items": items,
            "chart_data": self._extract_chart_data(valid_items, spec),
            "mode": spec.mode,
            "metrics": spec.metrics,
            "companies": [company.company_name for company in spec.companies],
        }
        if not valid_items:
            summary = "\n".join(item["message"] for item in items if item["kind"] == "empty") or "没有查询到匹配的数据。"
            return QueryResult(kind="empty", data=data, summary=summary)

        if len(valid_items) == 1 and len(items) == 1:
            item = valid_items[0]
            return QueryResult(
                kind=item["kind"],
                data=data,
                summary=self._build_single_summary(item),
                unit=item.get("unit"),
            )

        return QueryResult(
            kind="bundle",
            data=data,
            summary=self._build_bundle_summary(items, spec.mode),
            unit=self._infer_unit(valid_items),
        )

    def _expand_query(self, spec: QuerySpec) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for company in spec.companies:
            for metric in spec.metrics:
                if spec.mode == "series":
                    rows = self.metric_query.fetch_series(company, metric, spec)
                    if rows:
                        items.append(
                            {
                                "kind": "series",
                                "company_name": company.company_name,
                                "metric": metric,
                                "rows": rows,
                                "unit": rows[0].get("unit"),
                            }
                        )
                        continue
                else:
                    row = self.metric_query.fetch_point(company, metric, spec.report_year, spec.report_period, spec.segment)
                    if row:
                        items.append(
                            {
                                "kind": "point",
                                "company_name": company.company_name,
                                "metric": metric,
                                **row,
                            }
                        )
                        continue
                items.append(
                    {
                        "kind": "empty",
                        "company_name": company.company_name,
                        "metric": metric,
                        "message": self._build_missing_message(company, metric),
                    }
                )
        return items

    def _build_missing_message(self, company: CompanyMatch, metric: str) -> str:
        available = self.metric_query.list_available_records(company, metric)
        if available:
            return f"没有查到 {company.company_name} 的 {metric} 对应数据。当前可用期间：{'、'.join(available[-5:])}。"
        return f"没有查到 {company.company_name} 的 {metric} 对应数据。"

    def _build_single_summary(self, item: Dict[str, Any]) -> str:
        if item["kind"] == "point":
            return (
                f"{item['company_name']} {item['report_year']} {item['report_period']} 的 "
                f"{item['metric']} 为 {self.format_value(item['metric_value'], item.get('unit'))}。"
            )
        lines = [f"{row['label']}: {self.format_value(row['metric_value'], row.get('unit'))}" for row in item["rows"]]
        return f"{item['company_name']} 的 {item['metric']} 变化如下：\n" + "\n".join(lines)

    def _build_bundle_summary(self, items: List[Dict[str, Any]], mode: str) -> str:
        lines: List[str] = []
        for item in items:
            if item["kind"] == "point":
                lines.append(
                    f"{item['company_name']} | {item['metric']} | {item['report_year']} {item['report_period']} | "
                    f"{self.format_value(item['metric_value'], item.get('unit'))}"
                )
            elif item["kind"] == "series":
                lines.append(f"{item['company_name']} | {item['metric']}")
                lines.extend(
                    f"{row['label']}: {self.format_value(row['metric_value'], row.get('unit'))}" for row in item["rows"]
                )
            else:
                lines.append(item["message"])
        prefix = "趋势查询结果" if mode == "series" else "对比查询结果"
        return prefix + "\n" + "\n".join(lines)

    @staticmethod
    def _extract_chart_data(items: List[Dict[str, Any]], spec: QuerySpec) -> Optional[Dict[str, Any]]:
        if not items:
            return None
        return {
            "items": items,
            "mode": spec.mode,
            "metrics": spec.metrics,
            "companies": [company.company_name for company in spec.companies],
        }

    @staticmethod
    def _infer_unit(items: List[Dict[str, Any]]) -> Optional[str]:
        units = {item.get("unit") for item in items if item.get("unit")}
        return next(iter(units)) if len(units) == 1 else None

    @classmethod
    def format_value(cls, value: Any, unit: Optional[str]) -> str:
        if value is None:
            return "暂无数据"
        if not isinstance(value, (int, float)):
            return str(value)
        converted, display_unit = cls._convert_value(float(value), unit)
        if unit == "%":
            return f"{converted:.2f}{display_unit}"
        if abs(converted) >= 100:
            return f"{converted:,.2f} {display_unit}".strip()
        number_text = f"{converted:.4f}".rstrip("0").rstrip(".")
        return f"{number_text} {display_unit}".strip()

    @staticmethod
    def _convert_value(value: float, unit: Optional[str]) -> Tuple[float, str]:
        if unit == "%":
            return value * 100, "%"
        if unit in {"CNY", "人民币", "元"}:
            if abs(value) >= 100_000_000:
                return value / 100_000_000, "亿元"
            if abs(value) >= 10_000:
                return value / 10_000, "万元"
            return value, "元"
        if unit == "USD":
            if abs(value) >= 1_000_000_000:
                return value / 1_000_000_000, "十亿美元"
            if abs(value) >= 1_000_000:
                return value / 1_000_000, "百万美元"
            return value, "美元"
        return value, unit or ""
