"""财报数据摄入管线：MinerU 解析 → 指标提取 → 持久化。

合并自原 ingestion_service.py + report_metrics.py + report_persist.py。
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import sys
import time
import zipfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd
import requests
from bs4 import BeautifulSoup

from services.company_catalog_service import CompanyCatalogService
from services.service_logging import get_service_logger
from services.storage import (
    DB_PATH, DEBUG_DIR, FILES_DIR, SQL_BASE_DIR, VECTOR_STORE_BASE_DIR,
    get_chroma_persist_path, get_conn, sync_rag_fts_for_source_files,
)
from utils.layout import (
    build_document_metadata, build_retrieval_chunks, load_layout_blocks,
    normalize_whitespace, reconstruct_paragraphs, safe_slug, strip_html,
)
from utils.model import call_metric_extraction_llm, get_embedding_model
from utils.prompts import METRIC_EXTRACTION_SYSTEM_PROMPT
from utils.report_types import (
    TABLE_KIND_LIMITS, TABLE_KIND_PRIORITY,
    DocumentMetadata, LayoutBlock, RetrievalChunk, TableCandidate,
)

PENDING_DIR = FILES_DIR / "_pending"
DEFAULT_COLLECTION_NAME = "mineru_single_collection"

logger = get_service_logger("services.ingestion")

# MinerU API 配置
MINERU_API_TOKEN = os.getenv("MINERU_API_TOKEN", "").strip()
MINERU_BASE_URL = os.getenv("MINERU_BASE_URL", "https://mineru.net/api/v4").strip()
MINERU_TIMEOUT = int(os.getenv("MINERU_TIMEOUT", "600"))
MINERU_POLL_INTERVAL = int(os.getenv("MINERU_POLL_INTERVAL", "5"))
MINERU_MAX_PAGES = int(os.getenv("MINERU_MAX_PAGES", "200"))


# ============================================================================
# IngestionService 类（主入口）
# ============================================================================
class IngestionService:
    def explain(self) -> str:
        return "固定流程：PDF 先经 MinerU 产出 md 与 layout.json，再基于 layout/json 抽取结构化指标并建立 SQL/RAG 索引。"

    def process_financial_report(self, file_path: str, overwrite_vector_db: bool = False) -> Dict[str, Any]:
        source_path = Path(file_path).expanduser().resolve()
        if not source_path.exists():
            raise FileNotFoundError(f"文件不存在: {source_path}")

        if source_path.suffix.lower() == ".pdf":
            layout_path, md_path = ensure_mineru_artifacts(source_path, overwrite=overwrite_vector_db)
            source_name = source_path.name
        elif source_path.suffix.lower() == ".json" and source_path.name.endswith("_layout.json"):
            layout_path = source_path
            md_path = source_path.with_name(source_path.name.replace("_layout.json", ".md"))
            source_name = guess_source_name_for_layout(source_path)
        elif source_path.suffix.lower() == ".md":
            layout_path = source_path.parent / f"{source_path.stem}_layout.json"
            if not layout_path.exists():
                raise FileNotFoundError(f"未找到对应的 layout.json: {layout_path}")
            md_path = source_path
            source_name = guess_source_name_for_layout(layout_path)
        else:
            raise ValueError(f"暂不支持的文件类型: {source_path.suffix}")

        return run_layout_ingestion(
            layout_json_path=layout_path,
            md_path=md_path if md_path.exists() else None,
            source_name=source_name,
            overwrite_vector_db=overwrite_vector_db,
        )

    def list_pending_reports(self, file_paths: Optional[Sequence[str]] = None) -> List[str]:
        return [str(path) for path in discover_processing_targets(file_paths)]

    def process_pending_reports(
        self,
        file_paths: Optional[Sequence[str]] = None,
        overwrite_vector_db: bool = False,
    ) -> Dict[str, Any]:
        targets = discover_processing_targets(file_paths)
        processed: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []

        for target in targets:
            try:
                result = self.process_financial_report(str(target), overwrite_vector_db=overwrite_vector_db)
            except Exception as exc:
                logger.exception("pending ingestion failed target=%s", target)
                errors.append({"file_path": str(target), "error": str(exc)})
                continue
            if result.get("status") == "skipped":
                skipped.append(result)
            else:
                processed.append(result)
        return {"processed": processed, "skipped": skipped, "errors": errors, "pending_count": len(targets)}


# ============================================================================
# 模块级便捷函数
# ============================================================================
def process_financial_report(file_path: str, overwrite_vector_db: bool = False) -> Dict[str, Any]:
    return IngestionService().process_financial_report(file_path, overwrite_vector_db=overwrite_vector_db)


def list_pending_reports(file_paths: Optional[Sequence[str]] = None) -> List[str]:
    return IngestionService().list_pending_reports(file_paths)


def process_pending_reports(
    file_paths: Optional[Sequence[str]] = None,
    overwrite_vector_db: bool = False,
) -> Dict[str, Any]:
    return IngestionService().process_pending_reports(file_paths, overwrite_vector_db=overwrite_vector_db)


# ============================================================================
# MinerU API 函数
# ============================================================================
def discover_processing_targets(file_paths: Optional[Sequence[str]] = None) -> List[Path]:
    if file_paths:
        candidates = [Path(item).expanduser().resolve() for item in file_paths]
    else:
        candidates = list(PENDING_DIR.rglob("*.pdf")) + list(PENDING_DIR.rglob("*_layout.json"))

    layout_paths = {path.resolve() for path in candidates if path.suffix.lower() == ".json" and path.name.endswith("_layout.json")}
    selected: List[Path] = []
    seen: set[Path] = set()

    for layout_path in sorted(layout_paths):
        if layout_path not in seen:
            seen.add(layout_path)
            selected.append(layout_path)
    for candidate in sorted(candidates):
        if candidate.suffix.lower() != ".pdf":
            continue
        sibling_layout = candidate.with_name(f"{candidate.stem}_layout.json").resolve()
        mineru_layout = candidate.parent / "mineru" / f"{candidate.stem}_layout.json"
        mineru_layout_resolved = mineru_layout.resolve()
        if sibling_layout in layout_paths or mineru_layout_resolved in layout_paths:
            continue
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            selected.append(resolved)

    return selected


def guess_source_name_for_layout(layout_path: Path) -> str:
    stem = layout_path.name.removesuffix("_layout.json")
    pdf_candidate = layout_path.with_name(f"{stem}.pdf")
    if pdf_candidate.exists():
        return pdf_candidate.name
    pdf_candidate = layout_path.parent.with_name(f"{stem}.pdf") if layout_path.parent.name == "mineru" else None
    if pdf_candidate and pdf_candidate.exists():
        return pdf_candidate.name
    return f"{stem}.pdf"


def get_mineru_page_range(pdf_path: Path) -> Tuple[Optional[str], Optional[int]]:
    from pypdf import PdfReader

    page_count = len(PdfReader(str(pdf_path)).pages)
    if page_count <= MINERU_MAX_PAGES:
        return None, page_count
    return f"1-{MINERU_MAX_PAGES}", page_count


def ensure_mineru_artifacts(pdf_path: Path, *, overwrite: bool) -> Tuple[Path, Path]:
    mineru_dir = pdf_path.parent / "mineru"
    mineru_dir.mkdir(parents=True, exist_ok=True)
    layout_path = mineru_dir / f"{pdf_path.stem}_layout.json"
    md_path = mineru_dir / f"{pdf_path.stem}.md"
    if not overwrite and layout_path.exists() and md_path.exists():
        return layout_path, md_path
    if not MINERU_API_TOKEN:
        raise RuntimeError("缺少 MINERU_API_TOKEN，无法处理 PDF。")

    page_ranges, page_count = get_mineru_page_range(pdf_path)
    logger.info(
        "mineru_upload_prepare file=%s original_pages=%s uploaded_pages=%s page_ranges=%s truncated_for_mineru=%s",
        pdf_path.name,
        page_count,
        MINERU_MAX_PAGES if page_ranges else page_count,
        page_ranges or "",
        bool(page_ranges),
    )
    batch_id, upload_url = request_mineru_upload_url(pdf_path.name, page_ranges=page_ranges)
    with pdf_path.open("rb") as handle:
        response = requests.put(upload_url, data=handle, timeout=300)
        response.raise_for_status()
    result = poll_mineru_batch_result(batch_id)
    save_mineru_result(result, output_dir=mineru_dir, stem=pdf_path.stem)
    return layout_path, md_path


def request_mineru_upload_url(file_name: str, page_ranges: Optional[str] = None) -> Tuple[str, str]:
    file_payload: Dict[str, Any] = {"name": file_name}
    if page_ranges:
        file_payload["page_ranges"] = page_ranges
    response = requests.post(
        f"{MINERU_BASE_URL}/file-urls/batch",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {MINERU_API_TOKEN}"},
        json={
            "files": [file_payload],
            "model_version": "vlm",
            "enable_table": True,
            "enable_formula": True,
            "language": "ch",
        },
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") != 0:
        raise RuntimeError(result.get("msg") or "MinerU 获取上传地址失败。")
    return result["data"]["batch_id"], result["data"]["file_urls"][0]


def poll_mineru_batch_result(batch_id: str) -> Dict[str, Any]:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {MINERU_API_TOKEN}"}
    start_time = time.time()
    while time.time() - start_time < MINERU_TIMEOUT:
        response = requests.get(f"{MINERU_BASE_URL}/extract-results/batch/{batch_id}", headers=headers, timeout=30)
        response.raise_for_status()
        result = response.json()
        if result.get("code") != 0:
            raise RuntimeError(result.get("msg") or "MinerU 轮询失败。")
        extract_result = result.get("data", {}).get("extract_result", [])
        if not extract_result:
            raise RuntimeError("MinerU 返回空结果。")
        file_result = extract_result[0]
        state = file_result.get("state")
        if state == "done":
            return download_mineru_zip(file_result.get("full_zip_url"))
        if state == "failed":
            raise RuntimeError(file_result.get("err_msg") or "MinerU 解析失败。")
        time.sleep(MINERU_POLL_INTERVAL)
    raise TimeoutError("MinerU 轮询超时。")


def download_mineru_zip(zip_url: str) -> Dict[str, Any]:
    if not zip_url:
        raise RuntimeError("MinerU 未返回结果下载地址。")
    response = requests.get(zip_url, timeout=300)
    response.raise_for_status()
    zip_file = zipfile.ZipFile(io.BytesIO(response.content))
    payload: Dict[str, Any] = {"success": True, "files": {}}
    for file_path in zip_file.namelist():
        filename = Path(file_path).name
        content = zip_file.read(file_path)
        if filename.endswith(".md"):
            payload["files"]["markdown"] = content.decode("utf-8")
        elif filename.endswith(".json"):
            payload["files"][filename.removesuffix(".json")] = json.loads(content.decode("utf-8"))
    return payload


def save_mineru_result(result: Dict[str, Any], *, output_dir: Path, stem: str) -> None:
    files = result.get("files", {})
    markdown = files.get("markdown")
    layout = files.get("layout")
    if not markdown or not layout:
        raise RuntimeError("MinerU 输出缺少 markdown 或 layout。")
    (output_dir / f"{stem}.md").write_text(markdown, encoding="utf-8")
    (output_dir / f"{stem}_layout.json").write_text(json.dumps(layout, ensure_ascii=False, indent=2), encoding="utf-8")


# ============================================================================
# 主处理管线
# ============================================================================
def run_layout_ingestion(
    *,
    layout_json_path: Path,
    md_path: Optional[Path],
    source_name: str,
    overwrite_vector_db: bool = False,
) -> Dict[str, Any]:
    layout_path = layout_json_path.resolve()
    md_source = md_path.resolve() if md_path and md_path.exists() else None
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    blocks = load_layout_blocks(layout_path)
    doc_meta = build_document_metadata(blocks, layout_path, source_name=source_name)
    catalog = CompanyCatalogService()
    if catalog.source_file_exists(doc_meta.source_file):
        return {"status": "skipped", "source_file": doc_meta.source_file}

    doc_meta.ticker = catalog.storage_ticker(doc_meta.ticker, doc_meta.company_name)
    paragraphs = reconstruct_paragraphs(blocks)
    retrieval_chunks = build_retrieval_chunks(paragraphs, doc_meta)

    candidates = build_table_candidates(blocks)
    selected_candidates = select_table_candidates(candidates)
    shortlist_candidates = metric_aware_shortlist(selected_candidates, CORE_METRICS)
    llm_payload = build_metric_extraction_payload(doc_meta, shortlist_candidates, layout_path, md_source)
    final_records, llm_output = extract_metrics_with_llm_validation(doc_meta, shortlist_candidates, llm_payload)
    if not final_records:
        raise RuntimeError("未能从 layout.json 中抽取到 financial_metrics 记录。")

    for record in final_records:
        record["ticker"] = doc_meta.ticker
        record["company_name"] = doc_meta.company_name
        record["report_year"] = doc_meta.report_year
        record["report_period"] = doc_meta.report_period
        record["source_file"] = doc_meta.source_file

    catalog.ensure_company(ticker=doc_meta.ticker, company_name=doc_meta.company_name, source_file=doc_meta.source_file)
    save_result = save_records_to_excel_and_sql(final_records)
    save_rag_chunks_to_sql(retrieval_chunks)
    ingest_chunks_into_vector_store(retrieval_chunks, overwrite=overwrite_vector_db)

    debug_root = DEBUG_DIR / f"{run_id}_{safe_slug(doc_meta.company_name)}"
    debug_root.mkdir(parents=True, exist_ok=True)
    write_debug_json(debug_root / "paragraphs.json", [asdict(paragraph) for paragraph in paragraphs])
    write_debug_json(debug_root / "table_candidates.json", [asdict(candidate) for candidate in candidates])
    write_debug_json(debug_root / "shortlist_table_candidates.json", [asdict(candidate) for candidate in shortlist_candidates])
    write_debug_json(debug_root / "llm_payload.json", llm_payload)
    write_debug_json(debug_root / "llm_output.json", llm_output)
    write_debug_json(debug_root / "final_records.json", final_records)
    register_debug_run(doc_meta, debug_root)

    short_name = _resolve_short_name(layout_path, doc_meta.company_name, catalog)
    archive_result = _archive_processed_files(layout_path, md_source, source_name, short_name)

    return {
        "status": "ok",
        "source_file": doc_meta.source_file,
        "company_name": doc_meta.company_name,
        "ticker": doc_meta.ticker,
        "report_year": doc_meta.report_year,
        "report_period": doc_meta.report_period,
        "record_count": len(final_records),
        "chunk_count": len(retrieval_chunks),
        "candidate_count": len(candidates),
        "shortlist_candidate_count": len(shortlist_candidates),
        "db_path": str(DB_PATH),
        "excel_path": save_result["excel_path"],
        "excel_status": save_result["excel_status"],
        "vector_store_path": str(VECTOR_STORE_BASE_DIR / DEFAULT_COLLECTION_NAME),
        "debug_dir": str(debug_root),
        "layout_json_path": str(layout_path),
        "md_path": str(md_source) if md_source else None,
        "archive_dir": archive_result,
    }


def _resolve_short_name(layout_path: Path, company_name: str, catalog: CompanyCatalogService) -> str:
    pending_downloads = PENDING_DIR / "downloads"
    try:
        layout_path.relative_to(pending_downloads)
        parts = layout_path.parts
        downloads_idx = parts.index("downloads")
        company_idx = downloads_idx + 1
        if company_idx < len(parts) and parts[company_idx] == "mineru":
            company_idx += 1
        if company_idx < len(parts):
            return parts[company_idx]
    except (ValueError, IndexError):
        pass
    match = catalog.resolve_company(company_name)
    if match and match.company_short_name:
        return match.company_short_name
    return company_name


def _archive_processed_files(
    layout_path: Path,
    md_path: Optional[Path],
    source_name: str,
    short_name: str,
) -> str:
    pdfs_dir = FILES_DIR / short_name / "pdfs"
    mineru_dir = FILES_DIR / short_name / "mineru"
    pdfs_dir.mkdir(parents=True, exist_ok=True)
    mineru_dir.mkdir(parents=True, exist_ok=True)

    pdf_name = Path(source_name).name if source_name.endswith(".pdf") else f"{layout_path.stem.removesuffix('_layout')}.pdf"

    if layout_path.parent.name == "mineru":
        pdf_dir = layout_path.parent.parent
    else:
        pdf_dir = layout_path.parent
    pdf_src = pdf_dir / pdf_name

    if pdf_src.exists():
        dest = pdfs_dir / pdf_src.name
        if not dest.exists():
            shutil.move(str(pdf_src), str(dest))
        _cleanup_empty_parents(pdf_src, PENDING_DIR)

    for src in [layout_path, md_path]:
        if src and src.exists():
            dest = mineru_dir / src.name
            if not dest.exists():
                shutil.move(str(src), str(dest))
            _cleanup_empty_parents(src, PENDING_DIR)

    return str(FILES_DIR / short_name)


def _cleanup_empty_parents(path: Path, stop_at: Path) -> None:
    current = path.parent
    while current != stop_at and current != current.parent:
        try:
            if current.is_dir() and not any(current.iterdir()):
                current.rmdir()
            else:
                break
            current = current.parent
        except OSError:
            break


# ============================================================================
# 表格候选构建与筛选（原 report_metrics.py）
# ============================================================================
def build_table_candidates(blocks: Sequence[LayoutBlock]) -> List[TableCandidate]:
    candidates: List[TableCandidate] = []
    for index, block in enumerate(blocks):
        if block.block_type != "table" or not block.raw_html:
            continue
        caption = normalize_whitespace(block.extra.get("caption", ""))
        neighbor_context, unit_context = collect_table_context(blocks, index)
        table_text = normalize_whitespace(strip_html(block.raw_html))
        table_kind, matched_keywords = classify_table(block, caption, unit_context, neighbor_context, table_text)
        candidates.append(
            TableCandidate(
                candidate_id=f"table_{len(candidates)}",
                page_idx=block.page_idx,
                section_path=block.section_path,
                section_label=block.section_label,
                table_kind=table_kind,
                caption=caption,
                unit_context=unit_context,
                neighbor_context=neighbor_context,
                table_html=block.raw_html,
                table_text=table_text,
                matched_keywords=matched_keywords,
                debug={"block_id": block.block_id},
            )
        )
    return candidates


def collect_table_context(blocks: Sequence[LayoutBlock], index: int) -> Tuple[str, str]:
    neighbor_texts: List[str] = []
    unit_candidates: List[str] = []
    for offset in range(1, 7):
        for candidate_index in (index - offset, index + offset):
            if candidate_index < 0 or candidate_index >= len(blocks):
                continue
            candidate = blocks[candidate_index]
            if candidate.block_type not in {"text", "list", "title"} or not candidate.raw_text:
                continue
            neighbor_texts.append(candidate.raw_text)
            if any(token in candidate.raw_text for token in ["单位：", "币种：", "金额单位", "百万元", "千元", "万元", "亿元", "单位%"]):
                unit_candidates.append(candidate.raw_text)
    return normalize_whitespace(" ".join(neighbor_texts)), normalize_whitespace(" ".join(unit_candidates))


def classify_table(
    block: LayoutBlock,
    caption: str,
    unit_context: str,
    neighbor_context: str,
    table_text: str,
) -> Tuple[str, List[str]]:
    source = f"{block.section_path} {block.section_label} {caption} {unit_context} {neighbor_context[:300]} {table_text[:1200]}"
    matched_keywords: List[str] = []

    def matches(tokens: Iterable[str]) -> bool:
        hit = False
        for token in tokens:
            if token in source:
                matched_keywords.append(token)
                hit = True
        return hit

    if matches(["监管指标", "资本充足率", "不良贷款率", "拨备覆盖率"]):
        return "regulatory_metrics_like", dedupe(matched_keywords)
    if matches(["现金流量表", "现金流量", "经营活动产生的现金流量净额"]):
        return "cashflow_like", dedupe(matched_keywords)
    if matches(["资产负债表", "资产构成", "总资产", "总负债", "负债合计"]):
        return "balance_sheet_like", dedupe(matched_keywords)
    if matches(["利润表", "营业收入", "净利润", "综合收益表"]):
        return "income_statement_like", dedupe(matched_keywords)
    if matches(["财务比率", "净资产收益率", "总资产收益率", "成本收入比", "毛利率"]):
        return "financial_ratio_like", dedupe(matched_keywords)
    if matches(["分部经营", "经营分部信息", "零售业务", "对公业务"]):
        return "segment_metrics_like", dedupe(matched_keywords)
    if matches(["关键指标", "主要会计数据", "财务指标", "主要财务指标", "基本每股收益"]):
        return "core_metrics_like", dedupe(matched_keywords)
    return "other", dedupe(matched_keywords)


def select_table_candidates(candidates: Sequence[TableCandidate]) -> List[TableCandidate]:
    buckets: Dict[str, List[TableCandidate]] = {}
    for candidate in candidates:
        if candidate.table_kind == "other":
            continue
        buckets.setdefault(candidate.table_kind, []).append(candidate)

    selected: List[TableCandidate] = []
    seen_signatures: set[Tuple[str, str, str]] = set()
    for table_kind, limit in TABLE_KIND_LIMITS.items():
        ranked = sorted(
            buckets.get(table_kind, []),
            key=lambda candidate: (-score_table_candidate(candidate), candidate.page_idx, candidate.candidate_id),
        )
        kept = 0
        for candidate in ranked:
            signature = (
                candidate.table_kind,
                normalize_whitespace(candidate.caption or candidate.section_path),
                normalize_whitespace(candidate.table_text[:120]),
            )
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)
            selected.append(candidate)
            kept += 1
            if kept >= limit:
                break
    return sorted(selected, key=lambda item: (TABLE_KIND_PRIORITY.get(item.table_kind, 9), item.page_idx, item.candidate_id))


def score_table_candidate(candidate: TableCandidate) -> int:
    score = min(6, len(candidate.matched_keywords))
    if candidate.caption:
        score += 2
    if candidate.unit_context:
        score += 2
    score -= candidate.section_path.count(" > ")
    return score



# ============================================================================
# LLM + validation metric extraction
# ============================================================================
CORE_METRICS = [
    "revenue",
    "net_profit",
    "gross_margin",
    "operating_cash_flow",
    "total_assets",
    "total_liabilities",
    "eps_basic",
    "return_on_equity",
    "return_on_assets",
    "debt_to_asset_ratio",
]

RATIO_METRICS = {"gross_margin", "return_on_equity", "return_on_assets", "debt_to_asset_ratio"}
CONFIDENCE_THRESHOLD = 0.5
METRIC_SHORTLIST_LIMIT = 14

METRIC_TOKENS = {'revenue': ('营业收入', '营业总收入', '利息净收入'), 'net_profit': ('归属于上市公司股东的净利润', '归属于母公司股东的净利润', '归属于本行股东的净利润'), 'gross_margin': ('毛利率',), 'operating_cash_flow': ('经营活动产生的现金流量净额', '经营活动现金流量净额'), 'total_assets': ('资产总计', '资产总额', '总资产'), 'total_liabilities': ('负债合计', '负债总计', '负债总额', '总负债'), 'eps_basic': ('基本每股收益',), 'return_on_equity': ('加权平均净资产收益率', '净资产收益率', 'roe'), 'return_on_assets': ('总资产收益率', '平均总资产收益率', 'roa'), 'debt_to_asset_ratio': ('资产负债率',)}

PREFERRED_KINDS = {
    "revenue": ("core_metrics_like", "income_statement_like"),
    "net_profit": ("core_metrics_like", "income_statement_like"),
    "gross_margin": ("financial_ratio_like", "segment_metrics_like", "core_metrics_like"),
    "operating_cash_flow": ("cashflow_like", "core_metrics_like"),
    "total_assets": ("balance_sheet_like", "core_metrics_like"),
    "total_liabilities": ("balance_sheet_like", "core_metrics_like"),
    "eps_basic": ("core_metrics_like", "income_statement_like"),
    "return_on_equity": ("core_metrics_like", "financial_ratio_like", "regulatory_metrics_like"),
    "return_on_assets": ("financial_ratio_like", "core_metrics_like"),
    "debt_to_asset_ratio": ("financial_ratio_like", "core_metrics_like", "balance_sheet_like"),
}

FORMAL_TOKENS = {'balance_sheet_like': ('合并资产负债表', '资产负债表'), 'income_statement_like': ('合并利润表', '利润表', '合并损益表'), 'cashflow_like': ('合并现金流量表', '现金流量表')}

METRIC_STRONG_FORMAL_TOKENS = {'total_assets': ('合并资产负债表', '资产负债表'), 'total_liabilities': ('合并资产负债表', '资产负债表'), 'revenue': ('合并利润表', '利润表', '主要会计数据', '主要财务指标'), 'net_profit': ('合并利润表', '利润表', '主要会计数据', '主要财务指标'), 'operating_cash_flow': ('合并现金流量表', '现金流量表', '主要会计数据', '主要财务指标'), 'eps_basic': ('主要会计数据', '主要财务指标', '合并利润表', '利润表'), 'return_on_equity': ('主要财务指标', '主要会计数据', '非经常性损益'), 'return_on_assets': ('主要财务指标', '主要会计数据'), 'debt_to_asset_ratio': ('主要财务指标', '偿债能力', '资产负债率'), 'gross_margin': ('主营业务', '分行业', '分产品', '毛利率')}

NOISY_TOKENS = ('资产构成', '重大变动说明', '子公司', '主要控股参股公司', '金融资产', '投资收益', '公允价值', '募集资金', '分部')

SELF_NEGATING_WORDS = ('未找到', '未直接找到', '未在', '无法', '不能', '不可提取', '不返回', '无需返回', '重新核查', '没有直接', '未直接', '无直接', '缺少', '通常位于', '实际应来自', '应来自')

CALCULATION_WORDS = ('推算', '反推', '估算', '计算得', '计算得到', '相加', '加总', '除以', '乘以', '差额', '≈')


def clean_cell(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def parse_number(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    text = str(value).strip()
    if not text or text in {"-", "—", "不适用", "无", "None", "null"}:
        return None
    text = text.replace(",", "").replace("，", "").replace("%", "")
    text = text.replace("(", "-").replace(")", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def table_rows_from_html(html: str) -> List[List[str]]:
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if table is None:
        return []
    rows: List[List[str]] = []
    for tr in table.find_all("tr"):
        cells = [normalize_whitespace(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if cells:
            rows.append(cells)
    return rows


def serialize_table(candidate: TableCandidate) -> Dict[str, Any]:
    rows = table_rows_from_html(candidate.table_html)
    return {
        "candidate_id": candidate.candidate_id,
        "table_kind": candidate.table_kind,
        "page_idx": candidate.page_idx,
        "section_path": candidate.section_path,
        "section_label": candidate.section_label,
        "caption": candidate.caption,
        "unit_context": candidate.unit_context,
        "neighbor_context": candidate.neighbor_context,
        "row_count": len(rows),
        "col_count": max((len(row) for row in rows), default=0),
        "rows": [[clean_cell(cell) for cell in row] for row in rows],
    }


def candidate_text(candidate: TableCandidate) -> str:
    return " ".join(
        str(value or "")
        for value in (
            candidate.caption,
            candidate.section_path,
            candidate.section_label,
            candidate.unit_context,
            candidate.neighbor_context,
            candidate.table_text,
        )
    )


def has_metric_evidence(candidate: TableCandidate, metric: str) -> bool:
    text = candidate_text(candidate).lower()
    return any(token.lower() in text for token in METRIC_TOKENS.get(metric, ()))


def metric_candidate_score(candidate: TableCandidate, metric: str) -> int:
    text = candidate_text(candidate)
    text_lower = text.lower()
    score = 0
    score += sum(25 for token in METRIC_TOKENS.get(metric, ()) if token.lower() in text_lower)
    score += 10 if candidate.table_kind in PREFERRED_KINDS.get(metric, ()) else 0
    score += sum(12 for token in METRIC_STRONG_FORMAL_TOKENS.get(metric, ()) if token in text)
    score += sum(5 for token in FORMAL_TOKENS.get(candidate.table_kind, ()) if token in text)
    score -= sum(10 for token in NOISY_TOKENS if token in text)
    if "母公司" in text and "合并" not in text and metric in {
        "total_assets",
        "total_liabilities",
        "revenue",
        "net_profit",
        "operating_cash_flow",
    }:
        score -= 8
    return score


def global_candidate_score(candidate: TableCandidate, metrics: Sequence[str]) -> int:
    scores = [metric_candidate_score(candidate, metric) for metric in metrics]
    return sum(sorted((score for score in scores if score > 0), reverse=True)[:3])


def metric_aware_shortlist(
    selected_candidates: Sequence[TableCandidate],
    metrics_to_extract: Sequence[str],
    max_tables: int = METRIC_SHORTLIST_LIMIT,
) -> List[TableCandidate]:
    chosen_by_id: Dict[str, TableCandidate] = {}
    for metric in metrics_to_extract:
        ranked = sorted(
            [candidate for candidate in selected_candidates if has_metric_evidence(candidate, metric)],
            key=lambda item: (-metric_candidate_score(item, metric), item.page_idx, item.candidate_id),
        )
        keep = 2 if metric in {"total_assets", "total_liabilities", "revenue", "net_profit"} else 1
        for candidate in ranked[:keep]:
            chosen_by_id[candidate.candidate_id] = candidate

    for table_kind in ("balance_sheet_like", "income_statement_like", "cashflow_like", "core_metrics_like", "financial_ratio_like"):
        ranked = sorted(
            [candidate for candidate in selected_candidates if candidate.table_kind == table_kind],
            key=lambda item: (-global_candidate_score(item, metrics_to_extract), item.page_idx, item.candidate_id),
        )
        for candidate in ranked[:1]:
            chosen_by_id[candidate.candidate_id] = candidate

    for candidate in sorted(
        selected_candidates,
        key=lambda item: (-global_candidate_score(item, metrics_to_extract), item.page_idx, item.candidate_id),
    ):
        if len(chosen_by_id) >= max_tables:
            break
        chosen_by_id.setdefault(candidate.candidate_id, candidate)

    return sorted(
        chosen_by_id.values(),
        key=lambda item: (-global_candidate_score(item, metrics_to_extract), item.page_idx, item.candidate_id),
    )[:max_tables]


def build_metric_extraction_payload(
    doc_meta: DocumentMetadata,
    shortlist_candidates: Sequence[TableCandidate],
    layout_path: Path,
    md_path: Optional[Path],
) -> Dict[str, Any]:
    return {
        "company_name": doc_meta.company_name,
        "ticker": doc_meta.ticker,
        "report_year": doc_meta.report_year,
        "report_period": doc_meta.report_period,
        "source_file": doc_meta.source_file,
        "metrics_to_extract": CORE_METRICS,
        "payload_mode": "metric_aware_full_rows",
        "source_artifacts": {
            "layout_json_path": str(layout_path),
            "md_path": str(md_path) if md_path and md_path.exists() else None,
            "md_usage": "traceability_only_not_used_for_candidate_extraction",
        },
        "tables": [serialize_table(candidate) for candidate in shortlist_candidates],
    }


def validation_reject_reason(item: Dict[str, Any]) -> str:
    name = str(item.get("name") or "").strip()
    if name not in CORE_METRICS:
        return "metric_not_allowed"
    if parse_number(item.get("final_value")) is None:
        return "missing_final_value"
    confidence = parse_number(item.get("confidence"))
    if confidence is None:
        return "missing_confidence"
    if confidence < CONFIDENCE_THRESHOLD:
        return "low_confidence"
    candidate_id = str(item.get("candidate_id") or "").strip()
    if not candidate_id or candidate_id.lower() in {"missing_table", "none", "null"}:
        return "missing_candidate_id"
    if not str(item.get("row_label") or "").strip():
        return "missing_row_label"
    evidence = str(item.get("evidence") or "").strip()
    if not evidence:
        return "missing_evidence"
    if any(word in evidence for word in SELF_NEGATING_WORDS):
        return "self_negating_evidence"
    if any(word in evidence for word in CALCULATION_WORDS):
        return "calculation_evidence"
    return ""


def validate_llm_metrics(metrics: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    kept: List[Dict[str, Any]] = []
    reject_reasons: Dict[str, str] = {}
    for index, item in enumerate(metrics):
        name = str(item.get("name") or "").strip()
        reason = validation_reject_reason(item)
        if reason:
            reject_reasons[name or f"unknown_{index}"] = reason
            continue
        normalized = dict(item)
        normalized["name"] = name
        normalized["final_value"] = parse_number(item.get("final_value"))
        kept.append(normalized)
    return kept, reject_reasons


def unique_metric_items(metrics: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_name: Dict[str, Dict[str, Any]] = {}
    for item in metrics:
        name = str(item.get("name") or "").strip()
        if name and name not in by_name:
            by_name[name] = item
    return list(by_name.values())


def extract_metrics_with_llm_validation(
    doc_meta: DocumentMetadata,
    shortlist_candidates: Sequence[TableCandidate],
    payload: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if not shortlist_candidates:
        return [], {"skipped_llm": True, "reason": "empty_shortlist"}
    try:
        raw_result = call_metric_extraction_llm(system_prompt=METRIC_EXTRACTION_SYSTEM_PROMPT, payload=payload)
    except Exception as exc:
        return [], {"error": f"llm_failed: {exc}"}

    raw_metrics = raw_result.get("metrics", []) if isinstance(raw_result, dict) else []
    valid_metrics, reject_reasons = validate_llm_metrics(raw_metrics)
    records = [make_metric_record(doc_meta, item) for item in unique_metric_items(valid_metrics)]
    debug_output = {
        "raw": raw_result,
        "validated_metrics": valid_metrics,
        "reject_reasons": reject_reasons,
        "payload_stats": {
            "table_count": len(payload.get("tables", [])),
            "payload_chars": len(json.dumps(payload, ensure_ascii=False)),
            "total_row_count": sum(int(table.get("row_count") or 0) for table in payload.get("tables", [])),
        },
    }
    return records, debug_output


def make_metric_record(doc_meta: DocumentMetadata, metric: Dict[str, Any]) -> Dict[str, Any]:
    metric_name = str(metric["name"])
    unit = "%" if metric_name in RATIO_METRICS else "CNY"
    return {
        "ticker": doc_meta.ticker,
        "company_name": doc_meta.company_name,
        "report_year": doc_meta.report_year,
        "report_period": doc_meta.report_period,
        "period_type": "RANGE" if metric_name in {"revenue", "net_profit", "operating_cash_flow", "eps_basic"} else "POINT",
        "category": "balance" if metric_name in {"total_assets", "total_liabilities"} else "cashflow" if metric_name == "operating_cash_flow" else "income",
        "metric_name": metric_name,
        "metric_value": float(metric["final_value"]),
        "unit": unit,
        "yoy_growth": None,
        "qoq_growth": None,
        "segment": "Total",
        "source_file": doc_meta.source_file,
    }


def dedupe(values: Iterable[str]) -> List[str]:
    output: List[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        output.append(value)
    return output


# ============================================================================
def save_records_to_excel_and_sql(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if not records:
        return {"sql_inserted": 0, "excel_status": "skipped", "excel_path": str(SQL_BASE_DIR / "financial.xlsx")}

    company = {
        "ticker": records[0]["ticker"],
        "company_name": records[0]["company_name"],
        "reporting_currency": records[0]["unit"],
    }
    conn = get_conn()
    cursor = conn.cursor()
    inserted = 0
    try:
        cursor.execute(
            "INSERT OR IGNORE INTO company_info (ticker, company_name, reporting_currency) VALUES (?, ?, ?)",
            (company["ticker"], company["company_name"], company["reporting_currency"]),
        )
        for record in records:
            duplicate = cursor.execute(
                "SELECT 1 FROM financial_metrics WHERE ticker = ? AND report_year = ? AND report_period = ? AND metric_name = ? AND segment = ? AND source_file = ? LIMIT 1",
                (record.get("ticker"), record.get("report_year"), record.get("report_period"), record.get("metric_name"), record.get("segment"), record.get("source_file")),
            ).fetchone()
            if duplicate:
                continue
            cursor.execute(
                "INSERT INTO financial_metrics (ticker, report_year, report_period, period_type, category, metric_name, metric_value, unit, yoy_growth, qoq_growth, segment, source_file) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record.get("ticker"), record.get("report_year"), record.get("report_period"), record.get("period_type"), record.get("category"), record.get("metric_name"), record.get("metric_value"), record.get("unit"), record.get("yoy_growth"), record.get("qoq_growth"), record.get("segment"), record.get("source_file")),
            )
            inserted += 1
        conn.commit()
    finally:
        cursor.close()
        conn.close()
    excel_path, excel_status = export_sql_to_excel()
    return {"sql_inserted": inserted, "excel_status": excel_status, "excel_path": str(excel_path)}


def export_sql_to_excel() -> Tuple[Path, str]:
    sql_base = SQL_BASE_DIR
    sql_base.mkdir(parents=True, exist_ok=True)
    primary_excel_path = sql_base / "financial.xlsx"
    fallback_excel_path = sql_base / "financial_latest_export.xlsx"
    conn = get_conn()
    try:
        df_company = pd.read_sql_query("SELECT * FROM company_info ORDER BY ticker ASC", conn)
        df_metrics = pd.read_sql_query(
            "SELECT ticker, report_year, report_period, period_type, category, metric_name, metric_value, unit, yoy_growth, qoq_growth, segment, source_file FROM financial_metrics ORDER BY ticker ASC, report_year ASC, report_period ASC, metric_name ASC",
            conn,
        )
    finally:
        conn.close()
    try:
        if primary_excel_path.exists():
            with pd.ExcelWriter(primary_excel_path, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
                df_company.to_excel(writer, sheet_name="company_info", index=False)
                df_metrics.to_excel(writer, sheet_name="financial_metrics", index=False)
        else:
            with pd.ExcelWriter(primary_excel_path, engine="openpyxl", mode="w") as writer:
                df_company.to_excel(writer, sheet_name="company_info", index=False)
                df_metrics.to_excel(writer, sheet_name="financial_metrics", index=False)
        return primary_excel_path, "updated"
    except PermissionError:
        with pd.ExcelWriter(fallback_excel_path, engine="openpyxl", mode="w") as writer:
            df_company.to_excel(writer, sheet_name="company_info", index=False)
            df_metrics.to_excel(writer, sheet_name="financial_metrics", index=False)
        return fallback_excel_path, "locked_fallback_written"


def save_rag_chunks_to_sql(chunks: Sequence[RetrievalChunk]) -> None:
    source_files = sorted({chunk.source_file for chunk in chunks if chunk.source_file})
    if not source_files:
        return
    conn = get_conn()
    cursor = conn.cursor()
    try:
        for source_file in source_files:
            cursor.execute("DELETE FROM rag_chunks WHERE source_file = ?;", (source_file,))
        for chunk in chunks:
            metadata_json = json.dumps(
                {
                    "chunk_id": chunk.chunk_id, "source_file": chunk.source_file,
                    "company_name": chunk.company_name, "ticker": chunk.ticker,
                    "report_year": chunk.report_year, "report_period": chunk.report_period,
                    "section_path": chunk.section_path, "section_label": chunk.section_label,
                    "page_start": chunk.page_start, "page_end": chunk.page_end,
                    "content_type": chunk.content_type, "chunk_index": chunk.chunk_index,
                    "keyword_tags": chunk.keyword_tags,
                },
                ensure_ascii=False,
            )
            cursor.execute(
                "INSERT INTO rag_chunks (source_file, company_name, ticker, report_year, report_period, section_path, section_label, page_start, page_end, content_type, chunk_index, keyword_tags, content, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chunk.source_file, chunk.company_name, chunk.ticker, chunk.report_year, chunk.report_period, chunk.section_path, chunk.section_label, chunk.page_start, chunk.page_end, chunk.content_type, chunk.chunk_index, ",".join(chunk.keyword_tags), chunk.content, metadata_json),
            )
        conn.commit()
        sync_rag_fts_for_source_files(conn, source_files)
    finally:
        cursor.close()
        conn.close()


def _chunk_metadata(chunk: RetrievalChunk) -> Dict[str, Any]:
    return {
        "chunk_id": chunk.chunk_id,
        "source_file": chunk.source_file,
        "company_name": chunk.company_name,
        "ticker": chunk.ticker,
        "report_year": chunk.report_year or -1,
        "report_period": chunk.report_period or "",
        "section_path": chunk.section_path or "",
        "section_label": chunk.section_label or "",
        "page_start": chunk.page_start or -1,
        "page_end": chunk.page_end or -1,
        "content_type": chunk.content_type or "",
    }


def _upsert_vector_chunks(collection: Any, chunks: Sequence[RetrievalChunk], embeddings: Sequence[Sequence[float]]) -> None:
    collection.upsert(
        ids=[chunk.chunk_id for chunk in chunks],
        documents=[chunk.content for chunk in chunks],
        metadatas=[_chunk_metadata(chunk) for chunk in chunks],
        embeddings=embeddings,
    )


def _rag_chunk_count_from_sql() -> int:
    conn = get_conn()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
    finally:
        conn.close()


def _lightweight_validate(
    *,
    chroma_dir: Path,
    source_files: Sequence[str],
    probe_embedding: Sequence[float],
) -> None:
    """轻量验证：确认 source_file 存在且 query 可用。不做 count 匹配，不启动子进程。"""
    import chromadb

    probe = [float(value) for value in probe_embedding]
    collection = chromadb.PersistentClient(path=str(chroma_dir)).get_collection(name="docs")
    for source_file in source_files:
        if not collection.get(where={"source_file": source_file}, limit=1).get("ids"):
            raise RuntimeError(f"missing source_file={source_file}")
    collection.query(query_embeddings=[probe], n_results=1)


def _load_rag_chunks_from_sql() -> List[RetrievalChunk]:
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT source_file, company_name, ticker, report_year, report_period,
                   section_path, section_label, page_start, page_end, content_type,
                   chunk_index, keyword_tags, content
            FROM rag_chunks
            ORDER BY source_file, chunk_index, id
            """
        ).fetchall()
    finally:
        conn.close()
    return [
        RetrievalChunk(
            chunk_id=f"{safe_slug(str(row[0] or ''))}__{int(row[10] or 0)}",
            source_file=str(row[0] or ""),
            company_name=str(row[1] or ""),
            ticker=str(row[2] or ""),
            report_year=row[3],
            report_period=str(row[4] or ""),
            section_path=str(row[5] or ""),
            section_label=str(row[6] or ""),
            page_start=int(row[7] or -1),
            page_end=int(row[8] or -1),
            content_type=str(row[9] or ""),
            chunk_index=int(row[10] or 0),
            keyword_tags=[tag for tag in str(row[11] or "").split(",") if tag],
            content=str(row[12] or ""),
        )
        for row in rows
    ]


def _rebuild_vector_store_from_sql(real_dir: Path) -> int:
    """从 SQL 重建整个向量库（仅在明确需要时调用）。"""
    chunks = _load_rag_chunks_from_sql()
    if not chunks:
        return 0

    import chromadb
    from chromadb.api.client import SharedSystemClient

    try:
        SharedSystemClient.clear_system_cache()
    except Exception:
        pass
    if real_dir.exists():
        shutil.rmtree(real_dir)

    real_dir.mkdir(parents=True, exist_ok=True)
    chroma_dir = get_chroma_persist_path(real_dir)
    collection = chromadb.PersistentClient(path=str(chroma_dir)).get_or_create_collection(name="docs")
    embedder = get_embedding_model()
    for start in range(0, len(chunks), 128):
        batch = chunks[start : start + 128]
        _upsert_vector_chunks(collection, batch, embedder.embed_documents([chunk.content for chunk in batch]))
    return len(chunks)


def ingest_chunks_into_vector_store(chunks: Sequence[RetrievalChunk], *, overwrite: bool) -> None:
    if not chunks:
        return
    try:
        import chromadb
    except Exception as exc:
        raise RuntimeError(f"chromadb unavailable: {exc}") from exc

    persist_dir = VECTOR_STORE_BASE_DIR / DEFAULT_COLLECTION_NAME
    chroma_dir = get_chroma_persist_path(persist_dir)
    client = chromadb.PersistentClient(path=str(chroma_dir))
    collection = client.get_or_create_collection(name="docs")
    source_files = sorted({chunk.source_file for chunk in chunks})

    # 检查是否所有 source_file 都已存在于向量库中
    all_exist = True
    for source_file in source_files:
        existing = collection.get(where={"source_file": source_file})
        if not existing.get("ids"):
            all_exist = False
            break

    if all_exist and not overwrite:
        logger.info(
            "vector_validation=ok collection=%s source_file=%s skipped=true",
            DEFAULT_COLLECTION_NAME,
            ",".join(source_files),
        )
        return

    # 先删除同 source_file 的旧数据，确保 ChromaDB 与 SQL 一致
    for source_file in source_files:
        try:
            collection.delete(where={"source_file": source_file})
        except Exception:
            pass

    embedder = get_embedding_model()
    texts = [chunk.content for chunk in chunks]
    embeddings = embedder.embed_documents(texts)
    _upsert_vector_chunks(collection, chunks, embeddings)

    # 轻量验证：确认数据可查询，失败仅 warning 不崩溃
    try:
        _lightweight_validate(
            chroma_dir=chroma_dir,
            source_files=source_files,
            probe_embedding=embeddings[0],
        )
        logger.info(
            "vector_validation=ok collection=%s source_file=%s",
            DEFAULT_COLLECTION_NAME,
            ",".join(source_files),
        )
    except Exception as exc:
        logger.warning(
            "vector_validation=warning collection=%s source_file=%s error=%s",
            DEFAULT_COLLECTION_NAME,
            ",".join(source_files),
            exc,
        )


def register_debug_run(doc_meta: DocumentMetadata, debug_root: Path) -> None:
    conn = get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO ingestion_debug_runs (source_file, company_name, report_year, report_period, created_at, debug_path) VALUES (?, ?, ?, ?, ?, ?)",
            (doc_meta.source_file, doc_meta.company_name, doc_meta.report_year, doc_meta.report_period, datetime.now().isoformat(timespec="seconds"), str(debug_root)),
        )
        conn.commit()
    finally:
        cursor.close()
        conn.close()


def write_debug_json(path: Path, payload: Any) -> None:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
