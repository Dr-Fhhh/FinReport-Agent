from __future__ import annotations

import math
import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from services.service_logging import get_service_logger


FIGURES_DIR_NAME = "database/figures"
logger = get_service_logger("services.chart")


class ChartService:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir

    def render_query_result(self, chart_data: Dict[str, Any], *, title: str, chart_type: str = "auto", y_label: str = "数值") -> str:
        logger.info("chart render start title=%s chart_type=%s item_count=%s", title, chart_type, len(chart_data.get("items", [])) if chart_data else 0)
        if not chart_data or not chart_data.get("items"):
            return ""

        figures_path = self.base_dir / FIGURES_DIR_NAME
        figures_path.mkdir(exist_ok=True)
        save_path = figures_path / f"chart_{uuid.uuid4()}.png"

        try:
            import matplotlib

            matplotlib.use("Agg", force=True)
            import matplotlib.pyplot as plt
            from matplotlib import font_manager as fm
            import numpy as np
        except Exception:
            logger.exception("chart dependencies unavailable")
            return ""

        plt.style.use("seaborn-v0_8-whitegrid")
        use_ascii_labels = not self._configure_fonts(plt, fm)
        fig, ax = plt.subplots(figsize=(10, 6), dpi=120)
        fig.patch.set_facecolor("#f7f4ee")
        ax.set_facecolor("#fffdf8")

        items = chart_data["items"]
        final_chart_type = self._determine_chart_type(chart_data, chart_type)
        scale_divisor, unit_label, mixed_units = self._resolve_scale(items, y_label)

        if final_chart_type == "line":
            self._draw_line(ax, items, scale_divisor=scale_divisor, use_ascii_labels=use_ascii_labels, display_unit=unit_label, mixed_units=mixed_units)
        else:
            self._draw_grouped_bar(ax, items, np=np, scale_divisor=scale_divisor, use_ascii_labels=use_ascii_labels, display_unit=unit_label, mixed_units=mixed_units)

        ax.set_title(self._display_text(title, use_ascii_labels), loc="left", fontsize=20, fontweight="bold", color="#1f2937", pad=20)
        ax.set_ylabel(unit_label, color="#374151", fontsize=14)
        ax.tick_params(axis="x", colors="#374151", labelsize=13)
        ax.tick_params(axis="y", colors="#374151", labelsize=13)
        for spine in ["top", "right"]:
            ax.spines[spine].set_visible(False)
        ax.spines["left"].set_color("#d1d5db")
        ax.spines["bottom"].set_color("#d1d5db")
        fig.tight_layout()
        fig.savefig(save_path, bbox_inches="tight")
        plt.close(fig)
        logger.info("chart render saved path=%s", save_path)
        return str(save_path.resolve())

    def _draw_line(self, ax, items: List[Dict[str, Any]], *, scale_divisor: Optional[float], use_ascii_labels: bool, display_unit: str, mixed_units: bool) -> None:
        palette = ["#0f766e", "#2563eb", "#ea580c", "#7c3aed", "#dc2626", "#16a34a"]
        for index, item in enumerate(items):
            rows = item.get("rows", [])
            if not rows:
                continue
            xs = [row["label"] for row in rows]
            scaled_rows = [self._scaled_value_with_label(row["metric_value"], row.get("unit"), scale_divisor) for row in rows]
            ys = [entry[0] for entry in scaled_rows]
            label = self._display_text(self._series_label(item), use_ascii_labels)
            color = palette[index % len(palette)]
            ax.plot(xs, ys, marker="o", linewidth=3.0, markersize=7.5, label=label, color=color)
            for row, x_value, (y_value, scaled_label) in zip(rows, xs, scaled_rows):
                ax.annotate(self._value_label(y_value, row.get("unit"), display_unit, mixed_units, scaled_label), (x_value, y_value), textcoords="offset points", xytext=(0, 10), ha="center", fontsize=12, color=color, fontweight="semibold")
        ax.legend(frameon=False, loc="upper left", fontsize=12)

    def _draw_grouped_bar(self, ax, items: List[Dict[str, Any]], *, np, scale_divisor: Optional[float], use_ascii_labels: bool, display_unit: str, mixed_units: bool) -> None:
        grouped: Dict[str, List[Tuple[str, float, str | None, str | None]]] = {}
        point_items = [row for row in items if row["kind"] == "point"]
        unique_metrics = {row["metric"] for row in point_items}
        for item in point_items:
            key = item["metric"] if len(unique_metrics) > 1 else item["company_name"]
            label = item["company_name"] if key == item["metric"] else item["metric"]
            scaled_value, scaled_label = self._scaled_value_with_label(item["metric_value"], item.get("unit"), scale_divisor)
            grouped.setdefault(key, []).append((label, scaled_value, item.get("unit"), scaled_label))

        categories = list(grouped.keys())
        if not categories:
            return
        all_labels = sorted({label for values in grouped.values() for label, _, _, _ in values})
        x = np.arange(len(categories))
        width = 0.75 / max(1, len(all_labels))
        palette = ["#0f766e", "#2563eb", "#ea580c", "#7c3aed", "#dc2626", "#16a34a"]

        for idx, label in enumerate(all_labels):
            heights = []
            units_by_category: List[str | None] = []
            scaled_labels_by_category: List[str | None] = []
            for category in categories:
                category_map = {name: (value, unit, scaled_label) for name, value, unit, scaled_label in grouped[category]}
                value, unit, scaled_label = category_map.get(label, (0.0, None, None))
                heights.append(value)
                units_by_category.append(unit)
                scaled_labels_by_category.append(scaled_label)
            offset = (idx - (len(all_labels) - 1) / 2) * width
            bars = ax.bar(x + offset, heights, width=width, label=self._display_text(label, use_ascii_labels), color=palette[idx % len(palette)], alpha=0.92)
            for bar, unit, scaled_label in zip(bars, units_by_category, scaled_labels_by_category):
                height = bar.get_height()
                if not height:
                    continue
                ax.annotate(self._value_label(height, unit, display_unit, mixed_units, scaled_label), (bar.get_x() + bar.get_width() / 2, height), textcoords="offset points", xytext=(0, 8), ha="center", fontsize=12, color="#374151", fontweight="semibold")

        ax.set_xticks(x)
        ax.set_xticklabels([self._display_text(category, use_ascii_labels) for category in categories], fontsize=13)
        if len(all_labels) > 1:
            ax.legend(frameon=False, loc="upper left", fontsize=12)

    def _determine_chart_type(self, chart_data: Dict[str, Any], requested: str) -> str:
        if requested in {"line", "bar"}:
            return requested
        return "line" if chart_data.get("mode") == "series" else "bar"

    @staticmethod
    def _series_label(item: Dict[str, Any]) -> str:
        if item.get("metric") and item.get("company_name"):
            return f"{item['company_name']} - {item['metric']}"
        return item.get("company_name") or item.get("metric") or "series"

    @staticmethod
    def _configure_fonts(plt_obj, font_manager_module) -> bool:
        try:
            font_paths = [Path(r"C:\Windows\Fonts\msyh.ttc"), Path(r"C:\Windows\Fonts\msyhbd.ttc"), Path(r"C:\Windows\Fonts\simhei.ttf"), Path(r"C:\Windows\Fonts\simsun.ttc"), Path(r"C:\Windows\Fonts\arialuni.ttf")]
            for path in font_paths:
                if path.exists():
                    try:
                        font_manager_module.fontManager.addfont(str(path))
                    except Exception:
                        pass
            candidate_env = os.getenv("CHINESE_FONT_FAMILY", "Microsoft YaHei,SimHei,SimSun,Arial Unicode MS,Noto Sans CJK SC,Source Han Sans SC")
            for name in [candidate.strip() for candidate in candidate_env.split(",") if candidate.strip()]:
                try:
                    font_path = font_manager_module.findfont(font_manager_module.FontProperties(family=name), fallback_to_default=False)
                    if font_path:
                        chosen = font_manager_module.FontProperties(fname=font_path).get_name()
                        plt_obj.rcParams["font.family"] = [chosen]
                        plt_obj.rcParams["font.sans-serif"] = [chosen]
                        plt_obj.rcParams["axes.unicode_minus"] = False
                        return True
                except Exception:
                    continue
        except Exception:
            return False
        return False

    def _resolve_scale(self, items: List[Dict[str, Any]], raw_unit: str) -> Tuple[Optional[float], str, bool]:
        values: List[float] = []
        units: set[str] = set()
        for item in items:
            if item["kind"] == "series":
                for row in item.get("rows", []):
                    if isinstance(row.get("metric_value"), (int, float)):
                        values.append(float(row["metric_value"]))
                        if row.get("unit"):
                            units.add(str(row["unit"]))
            else:
                if isinstance(item.get("metric_value"), (int, float)):
                    values.append(float(item["metric_value"]))
                    if item.get("unit"):
                        units.add(str(item["unit"]))

        unit = raw_unit or (next(iter(units)) if len(units) == 1 else "数值")
        max_abs = max((abs(value) for value in values), default=0.0)

        if len(units) > 1 and units.issubset({"CNY", "人民币", "元", "USD"}):
            return None, "按各自单位缩放", True
        if unit == "%":
            return 0.01, "百分比(%)", False
        if unit in {"CNY", "人民币", "元"}:
            if max_abs >= 100_000_000:
                return 100_000_000, "金额(亿元)", False
            if max_abs >= 10_000:
                return 10_000, "金额(万元)", False
            return 1.0, "金额(元)", False
        if unit == "USD":
            if max_abs >= 1_000_000_000:
                return 1_000_000_000, "金额(十亿美元)", False
            if max_abs >= 1_000_000:
                return 1_000_000, "金额(百万美元)", False
            return 1.0, "金额(美元)", False
        return 1.0, unit or "数值", False

    @staticmethod
    def _scaled_value_with_label(value: float, unit: str | None, scale_divisor: Optional[float]) -> Tuple[float, str | None]:
        if value is None:
            return 0.0, None
        numeric = float(value)
        if scale_divisor is None:
            if unit in {"CNY", "人民币", "元"}:
                if abs(numeric) >= 100_000_000:
                    return numeric / 100_000_000, "亿元"
                if abs(numeric) >= 10_000:
                    return numeric / 10_000, "万元"
                return numeric, "元"
            if unit == "USD":
                if abs(numeric) >= 1_000_000_000:
                    return numeric / 1_000_000_000, "十亿美元"
                if abs(numeric) >= 1_000_000:
                    return numeric / 1_000_000, "百万美元"
                return numeric, "美元"
            return numeric, unit
        if unit == "%" and scale_divisor == 0.01:
            return numeric / scale_divisor, "%"
        return (numeric / scale_divisor if scale_divisor else numeric), None

    @staticmethod
    def _value_label(value: float, unit: str | None, display_unit: str, mixed_units: bool, scaled_label: str | None = None) -> str:
        if value is None:
            return "-"
        if "百分比" in display_unit:
            return f"{value:.1f}%"
        if mixed_units and scaled_label:
            return f"{value:.1f}{scaled_label}"
        if math.isclose(value, int(value)):
            return str(int(value))
        if abs(value) >= 100:
            return f"{value:,.1f}"
        if abs(value) >= 10:
            return f"{value:,.2f}"
        return f"{value:,.3f}".rstrip("0").rstrip(".")

    @staticmethod
    def _display_text(text: str, use_ascii_labels: bool) -> str:
        if not use_ascii_labels:
            return text
        if not any("\u4e00" <= char <= "\u9fff" for char in text):
            return text
        try:
            from pypinyin import lazy_pinyin

            return "_".join(token for token in lazy_pinyin(text, errors="default") if token)[:48] or text
        except Exception:
            return text
