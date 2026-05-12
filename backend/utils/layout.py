"""财报 PDF layout 解析工具。迁移自 services/report_layout.py。"""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from bs4 import BeautifulSoup

from utils.report_types import (
    COMPANY_SUFFIXES,
    RELEVANT_SECTION_LABELS,
    DocumentMetadata,
    LayoutBlock,
    Paragraph,
    RetrievalChunk,
)


def load_layout_blocks(layout_json_path: Path) -> List[LayoutBlock]:
    data = json.loads(layout_json_path.read_text(encoding="utf-8"))
    pages = data.get("pdf_info", [])
    blocks: List[LayoutBlock] = []
    section_stack: List[Tuple[int, str]] = []
    last_label = "other"

    for page in pages:
        page_idx = int(page.get("page_idx", 0))
        for para_block in page.get("para_blocks", []):
            block_type = str(para_block.get("type") or "text")
            block_index = int(para_block.get("index") or len(blocks))
            block_id = f"p{page_idx}_b{block_index}"
            bbox = tuple(para_block.get("bbox", [])) if para_block.get("bbox") else None
            raw_text = ""
            raw_html = ""
            extra: Dict[str, Any] = {}

            if block_type == "table":
                raw_html = extract_table_html(para_block)
                raw_text = normalize_whitespace(strip_html(raw_html))
                extra["caption"] = normalize_whitespace(extract_table_caption(para_block))
            else:
                raw_text = normalize_whitespace(extract_block_text(para_block))

            title_level = 0
            if block_type == "title":
                title_level = detect_title_level(raw_text, section_stack)
                section_stack = update_section_stack(section_stack, raw_text, title_level)
                last_label = classify_section_label(" > ".join(title for _, title in section_stack), raw_text)
            section_path = " > ".join(title for _, title in section_stack)
            section_label = last_label if section_stack else classify_section_label("", raw_text)
            blocks.append(
                LayoutBlock(
                    block_id=block_id,
                    page_idx=page_idx,
                    block_index=block_index,
                    block_type=block_type,
                    raw_text=raw_text,
                    raw_html=raw_html,
                    bbox=bbox if bbox else None,
                    section_path=section_path,
                    section_label=section_label,
                    title_level=title_level,
                    extra=extra,
                )
            )
    return blocks


def extract_block_text(block: Dict[str, Any]) -> str:
    texts: List[str] = []

    def collect(node: Dict[str, Any]) -> None:
        for line in node.get("lines", []):
            for span in line.get("spans", []):
                content = span.get("content")
                if isinstance(content, str) and content.strip():
                    texts.append(content)
        for child in node.get("blocks", []):
            if isinstance(child, dict):
                collect(child)

    collect(block)
    return "\n".join(texts)


def extract_table_html(block: Dict[str, Any]) -> str:
    html_parts: List[str] = []
    for inner in block.get("blocks", []):
        for line in inner.get("lines", []):
            for span in line.get("spans", []):
                html = span.get("html")
                if isinstance(html, str) and html.strip():
                    html_parts.append(html.strip())
    return "\n".join(html_parts)


def extract_table_caption(block: Dict[str, Any]) -> str:
    captions: List[str] = []
    for inner in block.get("blocks", []):
        if str(inner.get("type", "")) != "table_caption":
            continue
        captions.append(extract_block_text(inner))
    return "\n".join(captions)


def normalize_whitespace(text: str) -> str:
    text = text.replace("\u3000", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def strip_html(html: str) -> str:
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


def detect_title_level(text: str, stack: Sequence[Tuple[int, str]]) -> int:
    text = text.strip()
    if re.match(r"^第[一二三四五六七八九十百千万0-9]+章", text):
        return 1
    dotted = re.match(r"^(\d+(?:\.\d+){0,4})", text)
    if dotted:
        return dotted.group(1).count(".") + 2
    if re.match(r"^[（(][0-9一二三四五六七八九十]+[)）]", text):
        return (stack[-1][0] + 1) if stack else 3
    if re.match(r"^[一二三四五六七八九十]+、", text):
        return 2
    if len(text) <= 30:
        return 2 if not stack else min(stack[-1][0] + 1, 4)
    return 2


def update_section_stack(stack: Sequence[Tuple[int, str]], title: str, level: int) -> List[Tuple[int, str]]:
    new_stack = list(stack)
    while new_stack and new_stack[-1][0] >= level:
        new_stack.pop()
    new_stack.append((level, title))
    return new_stack


def classify_section_label(section_path: str, title_text: str) -> str:
    source = normalize_whitespace(f"{section_path} {title_text}").lower()
    if any(token in source for token in ["管理层讨论", "讨论与分析", "经营情况", "经营分析", "业绩说明", "董事会报告"]):
        return "management_analysis"
    if any(token in source for token in ["财务报告", "财务分析", "利润表", "资产负债表", "现金流", "报表分析", "业绩变动"]):
        return "financial_analysis"
    if any(token in source for token in ["风险管理", "风险因素", "信用风险", "资产质量", "流动性风险", "市场风险", "操作风险"]):
        return "risk"
    if any(token in source for token in ["未来展望", "经营计划", "发展展望", "战略规划"]):
        return "outlook"
    if any(token in source for token in ["主要业务", "业务情况", "公司简介", "行业基本情况", "公司基本情况"]):
        return "business_overview"
    if any(token in source for token in ["关键指标", "财务指标", "主要会计数据", "监管指标", "财务比率"]):
        return "key_metrics"
    return "other"


def build_document_metadata(blocks: Sequence[LayoutBlock], layout_path: Path, source_name: Optional[str] = None) -> DocumentMetadata:
    title_texts = [block.raw_text for block in blocks if block.block_type == "title" and block.raw_text][:20]
    intro_text = " ".join(title_texts[:6] + [block.raw_text for block in blocks[:20] if block.raw_text][:10])
    company_name = extract_company_name(intro_text, source_name or layout_path.stem)
    ticker = extract_ticker(intro_text, source_name or layout_path.stem)
    report_year = extract_report_year(intro_text, source_name or layout_path.stem)
    report_period = extract_report_period(intro_text, source_name or layout_path.stem)
    source_file = source_name or derive_source_file(company_name, report_year, report_period, layout_path)
    return DocumentMetadata(
        source_file=source_file,
        company_name=company_name,
        ticker=ticker,
        report_year=report_year,
        report_period=report_period,
    )


def extract_company_name(text: str, fallback: str) -> str:
    for pattern in [r"([^\n]{2,60}?股份有限公司)", r"([^\n]{2,60}?有限责任公司)", r"([^\n]{2,60}?有限公司)"]:
        match = re.search(pattern, text)
        if match:
            return clean_company_name(match.group(1))
    return clean_company_name(Path(fallback).stem.split("_")[0]) or "unknown_company"


def clean_company_name(value: str) -> str:
    text = str(value or "").strip()
    match = re.search(r"[\u4e00-\u9fff].*", text)
    return match.group(0).strip() if match else text


def extract_ticker(text: str, fallback: str) -> str:
    match = re.search(r"股票代码\s*[:：]?\s*(\d{6})", text)
    if match:
        return match.group(1)
    match = re.search(r"\b(\d{6})\b", fallback)
    return match.group(1) if match else ""


def extract_report_year(text: str, fallback: str) -> Optional[int]:
    match = re.search(r"(20\d{2})\s*年", text)
    if match:
        return int(match.group(1))
    match = re.search(r"(20\d{2})", fallback)
    return int(match.group(1)) if match else None


def extract_report_period(text: str, fallback: str) -> str:
    source = f"{fallback}\n{text[:1000]}"

    # H1 (半年报)
    if any(token in source for token in ["半年度", "半年报", "中报", "上半年"]):
        return "H1"

    # Q1 (一季度)
    if any(token in source for token in ["第一季度", "一季度", "Q1", "1季度"]):
        return "Q1"

    # Q2 (二季度)
    if any(token in source for token in ["第二季度", "二季度", "Q2", "2季度"]):
        return "Q2"

    # Q3 (三季度)
    if any(token in source for token in ["第三季度", "三季度", "Q3", "3季度"]):
        return "Q3"

    # Q4 (四季度)
    if any(token in source for token in ["第四季度", "四季度", "Q4", "4季度"]):
        return "Q4"

    return "FY"


def derive_source_file(company_name: str, report_year: Optional[int], report_period: str, layout_path: Path) -> str:
    slug = safe_slug(folder_name(company_name))
    year = str(report_year or "unknown")
    return f"{slug}_{year}_{report_period}_{layout_path.stem}.json"


def reconstruct_paragraphs(blocks: Sequence[LayoutBlock]) -> List[Paragraph]:
    paragraphs: List[Paragraph] = []
    current_blocks: List[LayoutBlock] = []
    consumed_block_ids: set[str] = set()

    def flush(content_kind: str = "text") -> None:
        nonlocal current_blocks
        if not current_blocks:
            return
        paragraph_text = normalize_whitespace(" ".join(block.raw_text for block in current_blocks if block.raw_text))
        if not paragraph_text or is_low_value_text(paragraph_text):
            current_blocks = []
            return
        paragraphs.append(
            Paragraph(
                paragraph_id=f"para_{len(paragraphs)}",
                section_path=current_blocks[0].section_path,
                section_label=current_blocks[0].section_label,
                page_start=current_blocks[0].page_idx,
                page_end=current_blocks[-1].page_idx,
                block_ids=[block.block_id for block in current_blocks],
                text=paragraph_text,
                content_kind=content_kind,
                bbox_union=merge_bboxes([block.bbox for block in current_blocks if block.bbox]),
            )
        )
        current_blocks = []

    for index, block in enumerate(blocks):
        if block.block_id in consumed_block_ids:
            continue
        if block.block_type == "title":
            flush()
            continue
        if block.block_type == "table" and block.raw_text:
            flush()
            table_blocks = collect_table_paragraph_blocks(blocks, index)
            consumed_block_ids.update(item.block_id for item in table_blocks if item.block_id != block.block_id)
            current_blocks = table_blocks
            flush("table")
            continue
        if block.block_type not in {"text", "list"} or not block.raw_text:
            flush()
            continue
        if not current_blocks:
            current_blocks.append(block)
            continue
        if should_break_paragraph(current_blocks[-1], block, current_blocks):
            flush()
        current_blocks.append(block)
    flush()
    return paragraphs


def collect_table_paragraph_blocks(blocks: Sequence[LayoutBlock], table_index: int) -> List[LayoutBlock]:
    table_block = blocks[table_index]
    prefix: List[LayoutBlock] = []
    suffix: List[LayoutBlock] = []

    cursor = table_index - 1
    while cursor >= 0 and len(prefix) < 3:
        candidate = blocks[cursor]
        if candidate.section_path != table_block.section_path or candidate.block_type in {"title", "table", "image"}:
            break
        if candidate.block_type in {"text", "list"} and should_attach_to_table(candidate, table_block):
            prefix.append(candidate)
            cursor -= 1
            continue
        break

    cursor = table_index + 1
    while cursor < len(blocks) and len(suffix) < 1:
        candidate = blocks[cursor]
        if candidate.section_path != table_block.section_path or candidate.block_type in {"title", "table", "image"}:
            break
        if candidate.block_type in {"text", "list"} and should_attach_to_table(candidate, table_block):
            suffix.append(candidate)
            cursor += 1
            continue
        break

    merged = list(reversed(prefix))
    if table_block.extra.get("caption"):
        merged.append(
            LayoutBlock(
                block_id=f"{table_block.block_id}_caption",
                page_idx=table_block.page_idx,
                block_index=table_block.block_index,
                block_type="table_caption",
                raw_text=normalize_whitespace(str(table_block.extra.get("caption", ""))),
                bbox=table_block.bbox,
                section_path=table_block.section_path,
                section_label=table_block.section_label,
            )
        )
    merged.append(table_block)
    merged.extend(suffix)
    return [block for block in merged if block.raw_text]


def should_attach_to_table(candidate: LayoutBlock, table_block: LayoutBlock) -> bool:
    text = normalize_whitespace(candidate.raw_text)
    if not text:
        return False
    if looks_like_table_note(text):
        return True
    return candidate.page_idx == table_block.page_idx and len(text) <= 120


def looks_like_table_note(text: str) -> bool:
    return any(token in text for token in ["单位：", "币种：", "金额单位", "注：", "说明：", "如下表所示", "见下表"])


RAG_BOILERPLATE_HINTS = (
    "目录",
    "释义",
    "备查文件",
    "重要提示",
    "审计报告",
    "财务报表",
    "公司简介和主要财务指标",
    "证券代码",
    "股票简称",
)


def looks_like_rag_boilerplate(paragraph: Paragraph) -> bool:
    text = normalize_whitespace(paragraph.text)
    section = normalize_whitespace(paragraph.section_path)
    if len(text) <= 24:
        return True
    if any(hint in section[:80] or hint in text[:80] for hint in RAG_BOILERPLATE_HINTS):
        return True
    return bool(re.fullmatch(r"[\d\s\-.%/]+", text))


def should_keep_rag_paragraph(paragraph: Paragraph) -> bool:
    if paragraph.section_label in RELEVANT_SECTION_LABELS:
        return True
    return paragraph.content_kind != "table" and not looks_like_rag_boilerplate(paragraph)


def should_break_paragraph(previous: LayoutBlock, current: LayoutBlock, current_blocks: Sequence[LayoutBlock]) -> bool:
    if current.section_path != previous.section_path or current.section_label != previous.section_label:
        return True
    if current.page_idx > previous.page_idx + 1:
        return True
    if previous.bbox and current.bbox:
        if current.page_idx == previous.page_idx and current.bbox[1] - previous.bbox[3] > 36:
            return True
        if abs(current.bbox[0] - previous.bbox[0]) > 120:
            return True
    if looks_like_new_list_item(current.raw_text) and sum(len(block.raw_text) for block in current_blocks) > 120:
        return True
    return False


def looks_like_new_list_item(text: str) -> bool:
    return bool(re.match(r"^[（(]?[0-9一二三四五六七八九十]+[)）]?[、.]?", normalize_whitespace(text)))


def merge_bboxes(bboxes: Sequence[Tuple[float, float, float, float]]) -> Optional[Tuple[float, float, float, float]]:
    if not bboxes:
        return None
    xs1, ys1, xs2, ys2 = zip(*bboxes)
    return min(xs1), min(ys1), max(xs2), max(ys2)


def build_retrieval_chunks(paragraphs: Sequence[Paragraph], doc_meta: DocumentMetadata) -> List[RetrievalChunk]:
    relevant = [paragraph for paragraph in paragraphs if should_keep_rag_paragraph(paragraph)]
    chunks: List[RetrievalChunk] = []
    current_group: List[Paragraph] = []
    current_len = 0

    def flush() -> None:
        nonlocal current_group, current_len
        if not current_group:
            return
        content = "\n\n".join(paragraph.text for paragraph in current_group)
        if is_low_value_text(content):
            current_group = []
            current_len = 0
            return
        chunks.append(
            RetrievalChunk(
                chunk_id=f"{safe_slug(doc_meta.source_file)}__{len(chunks)}",
                source_file=doc_meta.source_file,
                company_name=doc_meta.company_name,
                ticker=doc_meta.ticker,
                report_year=doc_meta.report_year,
                report_period=doc_meta.report_period,
                section_path=current_group[0].section_path,
                section_label=current_group[0].section_label,
                page_start=current_group[0].page_start,
                page_end=current_group[-1].page_end,
                content_type="mixed" if any(item.content_kind == "table" for item in current_group) else "narrative",
                chunk_index=len(chunks),
                keyword_tags=sorted(extract_keyword_tags(current_group[0].section_path, content)),
                content=content,
            )
        )
        current_group = []
        current_len = 0

    for paragraph in relevant:
        paragraph_len = len(paragraph.text)
        if not current_group:
            current_group = [paragraph]
            current_len = paragraph_len
            continue
        if paragraph.section_path != current_group[0].section_path or current_len + paragraph_len > 900 or paragraph.page_start > current_group[-1].page_end + 1:
            flush()
            current_group = [paragraph]
            current_len = paragraph_len
            continue
        current_group.append(paragraph)
        current_len += paragraph_len
        if current_len >= 420 and paragraph.text.endswith(("。", "；", ".")):
            flush()
    flush()
    return chunks


def extract_keyword_tags(section_path: str, content: str) -> Iterable[str]:
    tags = set()
    source = f"{section_path} {content[:500]}"
    for token in ["营业收入", "净利润", "总资产", "总负债", "现金流", "风险", "资产质量", "资本充足率"]:
        if token in source:
            tags.add(token)
    return tags


def is_low_value_text(text: str) -> bool:
    stripped = normalize_whitespace(text)
    if not stripped or len(stripped) <= 12:
        return True
    if stripped in {"适用 不适用", "不适用", "是 否", "有 无"}:
        return True
    return False


def block_to_debug_dict(block: LayoutBlock) -> Dict[str, Any]:
    payload = asdict(block)
    payload["bbox"] = list(block.bbox) if block.bbox else None
    return payload


def folder_name(company_name: str) -> str:
    company_name = company_name.strip()
    for suffix in COMPANY_SUFFIXES:
        if company_name.endswith(suffix):
            return company_name[: -len(suffix)] or company_name
    return company_name or "unknown_company"


def safe_slug(text: str) -> str:
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "_", text).strip("_")
    return text or "unknown"
