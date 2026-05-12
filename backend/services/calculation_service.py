from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from orchestration.state import CalculationResult, CalculationSpec


class CalculationService:
    """Pure calculation helper for the calculate worker."""

    def calculate(self, payload: Dict[str, Any], spec: CalculationSpec) -> CalculationResult:
        observations = self._extract_observations(payload)
        formulas = list(dict.fromkeys(spec.formulas))
        values: Dict[str, Any] = {}
        missing: List[str] = []
        summary_lines: List[str] = []

        for formula in formulas:
            if formula == "marketing_expense_ratio":
                self._add_ratio(values, missing, summary_lines, formula, observations, ("sales_marketing_expense", "revenue"), "营销费用率", "%")
            elif formula == "current_ratio":
                self._add_ratio(values, missing, summary_lines, formula, observations, ("current_assets", "current_liabilities"), "流动比率", "倍")
            elif formula == "quick_ratio":
                self._add_quick_ratio(values, missing, summary_lines, observations)
            elif formula == "yoy_growth":
                self._add_yoy_growth(values, missing, summary_lines, observations, spec)
            elif formula == "period_delta":
                self._add_period_delta(values, missing, summary_lines, observations, spec)
            elif formula == "cagr":
                self._add_cagr(values, missing, summary_lines, observations, spec)
            elif formula in {"rank_desc", "rank_asc"}:
                self._add_rank(values, missing, summary_lines, observations, formula)
            else:
                missing.append(formula)

        summary = "\n".join(summary_lines) if summary_lines else "当前无法完成所请求的指标计算。"
        return CalculationResult(summary=summary, values=values, missing_metrics=sorted(set(missing)))

    def _add_ratio(
        self,
        values: Dict[str, Any],
        missing: List[str],
        summary_lines: List[str],
        formula: str,
        observations: List[Dict[str, Any]],
        metrics: Tuple[str, str],
        label: str,
        unit: str,
    ) -> None:
        numerator = self._latest_value(observations, metrics[0])
        denominator = self._latest_value(observations, metrics[1])
        if numerator is None or denominator is None:
            missing.extend(metric for metric, value in zip(metrics, (numerator, denominator)) if value is None)
            return
        value = numerator["value"] / denominator["value"] if denominator["value"] else 0.0
        values[formula] = self._result_item(value, unit, numerator)
        suffix = f"{value * 100:.2f}%" if unit == "%" else f"{value:.2f}{unit}"
        summary_lines.append(f"{self._scope_text(numerator)}{label}为 {suffix}。")

    def _add_quick_ratio(
        self,
        values: Dict[str, Any],
        missing: List[str],
        summary_lines: List[str],
        observations: List[Dict[str, Any]],
    ) -> None:
        current_assets = self._latest_value(observations, "current_assets")
        current_liabilities = self._latest_value(observations, "current_liabilities")
        inventory = self._latest_value(observations, "inventory")
        missing.extend(
            metric
            for metric, item in (
                ("current_assets", current_assets),
                ("current_liabilities", current_liabilities),
                ("inventory", inventory),
            )
            if item is None
        )
        if not current_assets or not current_liabilities or not inventory:
            return
        denominator = current_liabilities["value"]
        value = (current_assets["value"] - inventory["value"]) / denominator if denominator else 0.0
        values["quick_ratio"] = self._result_item(value, "倍", current_assets)
        summary_lines.append(f"{self._scope_text(current_assets)}速动比率为 {value:.2f}倍。")

    def _add_yoy_growth(
        self,
        values: Dict[str, Any],
        missing: List[str],
        summary_lines: List[str],
        observations: List[Dict[str, Any]],
        spec: CalculationSpec,
    ) -> None:
        entries = []
        for _, series in self._grouped_series(observations, spec.source_metrics).items():
            years = sorted(series)
            for previous_year, current_year in zip(years, years[1:]):
                if spec.report_year and current_year != spec.report_year:
                    continue
                previous = series[previous_year]
                current = series[current_year]
                if not previous["value"]:
                    continue
                value = (current["value"] - previous["value"]) / abs(previous["value"])
                entries.append(self._change_item(value, current, previous, "yoy_growth"))
        if not entries:
            missing.append("yoy_growth_source_series")
            return
        values["yoy_growth"] = entries
        summary_lines.extend(
            f"{item['company_name']} {item['metric']} {item['from_year']}-{item['to_year']} 同比为 {item['value'] * 100:.2f}%。"
            for item in entries[:6]
        )

    def _add_period_delta(
        self,
        values: Dict[str, Any],
        missing: List[str],
        summary_lines: List[str],
        observations: List[Dict[str, Any]],
        spec: CalculationSpec,
    ) -> None:
        entries = []
        for _, series in self._grouped_series(observations, spec.source_metrics).items():
            years = sorted(series)
            if len(years) < 2:
                continue
            previous = series[years[-2]]
            current = series[years[-1]]
            entries.append(self._change_item(current["value"] - previous["value"], current, previous, "period_delta", unit=current.get("unit", "")))
        if not entries:
            missing.append("period_delta_source_series")
            return
        values["period_delta"] = entries
        summary_lines.extend(
            f"{item['company_name']} {item['metric']} {item['from_year']}-{item['to_year']} 变化额为 {item['value']:.4g}{item.get('unit') or ''}。"
            for item in entries[:6]
        )

    def _add_cagr(
        self,
        values: Dict[str, Any],
        missing: List[str],
        summary_lines: List[str],
        observations: List[Dict[str, Any]],
        spec: CalculationSpec,
    ) -> None:
        entries = []
        for _, series in self._grouped_series(observations, spec.source_metrics).items():
            years = sorted(series)
            if len(years) < 2:
                continue
            start = series[years[0]]
            end = series[years[-1]]
            span = years[-1] - years[0]
            if span <= 0 or start["value"] <= 0:
                continue
            value = (end["value"] / start["value"]) ** (1 / span) - 1
            entries.append(self._change_item(value, end, start, "cagr"))
        if not entries:
            missing.append("cagr_source_series")
            return
        values["cagr"] = entries
        summary_lines.extend(
            f"{item['company_name']} {item['metric']} {item['from_year']}-{item['to_year']} CAGR 为 {item['value'] * 100:.2f}%。"
            for item in entries[:6]
        )

    def _add_rank(
        self,
        values: Dict[str, Any],
        missing: List[str],
        summary_lines: List[str],
        observations: List[Dict[str, Any]],
        formula: str,
    ) -> None:
        grouped: Dict[Tuple[str, int, str], List[Dict[str, Any]]] = defaultdict(list)
        for item in observations:
            if item.get("year") is not None:
                grouped[(item["metric"], item["year"], item.get("period") or "FY")].append(item)
        entries = []
        reverse = formula == "rank_desc"
        for (metric, year, period), rows in grouped.items():
            if len(rows) < 2:
                continue
            ranked = sorted(rows, key=lambda item: item["value"], reverse=reverse)
            entries.append(
                {
                    "metric": metric,
                    "report_year": year,
                    "report_period": period,
                    "order": "desc" if reverse else "asc",
                    "items": [self._result_item(row["value"], row.get("unit", ""), row, rank=index + 1) for index, row in enumerate(ranked)],
                }
            )
        if not entries:
            missing.append(f"{formula}_comparable_values")
            return
        values[formula] = entries
        first = entries[0]["items"][0]
        summary_lines.append(
            f"{entries[0]['report_year']} {entries[0]['metric']} 排名第一的是 {first['company_name']}，数值为 {first['value']:.4g}{first.get('unit') or ''}。"
        )

    @staticmethod
    def _extract_observations(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        observations: List[Dict[str, Any]] = []
        for item in payload.get("data", {}).get("items", []):
            if item.get("kind") == "point":
                observations.extend(CalculationService._point_observation(item))
            elif item.get("kind") == "series":
                for row in item.get("rows", []):
                    merged = {**item, **row, "kind": "point", "unit": row.get("unit") or item.get("unit")}
                    observations.extend(CalculationService._point_observation(merged))
        return observations

    @staticmethod
    def _point_observation(item: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
        value = item.get("metric_value", item.get("value"))
        if not isinstance(value, (int, float)):
            return []
        return [
            {
                "company_name": item.get("company_name", ""),
                "metric": item.get("metric", ""),
                "year": item.get("report_year"),
                "period": item.get("report_period") or "FY",
                "value": float(value),
                "unit": item.get("unit", ""),
            }
        ]

    @staticmethod
    def _latest_value(observations: List[Dict[str, Any]], metric: str) -> Optional[Dict[str, Any]]:
        matches = [item for item in observations if item.get("metric") == metric]
        if not matches:
            return None
        return sorted(matches, key=lambda item: (item.get("year") or 0, item.get("period") or ""), reverse=True)[0]

    @staticmethod
    def _grouped_series(observations: List[Dict[str, Any]], metrics: List[str]) -> Dict[Tuple[str, str], Dict[int, Dict[str, Any]]]:
        wanted = set(metrics)
        grouped: Dict[Tuple[str, str], Dict[int, Dict[str, Any]]] = defaultdict(dict)
        for item in observations:
            year = item.get("year")
            metric = item.get("metric")
            if year is None or not metric or (wanted and metric not in wanted):
                continue
            grouped[(item.get("company_name", ""), metric)][int(year)] = item
        return grouped

    @staticmethod
    def _result_item(value: float, unit: str, source: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        return {
            "value": value,
            "unit": unit,
            "company_name": source.get("company_name", ""),
            "metric": source.get("metric", ""),
            "report_year": source.get("year"),
            "report_period": source.get("period") or "FY",
            **extra,
        }

    @staticmethod
    def _change_item(value: float, current: Dict[str, Any], previous: Dict[str, Any], formula: str, unit: str = "%") -> Dict[str, Any]:
        return {
            "formula": formula,
            "value": value,
            "unit": unit,
            "company_name": current.get("company_name", ""),
            "metric": current.get("metric", ""),
            "from_year": previous.get("year"),
            "to_year": current.get("year"),
            "base_value": previous.get("value"),
            "current_value": current.get("value"),
        }

    @staticmethod
    def _scope_text(item: Dict[str, Any]) -> str:
        company = item.get("company_name") or ""
        year = item.get("year") or ""
        return f"{company} {year} ".strip() + " " if company or year else ""
