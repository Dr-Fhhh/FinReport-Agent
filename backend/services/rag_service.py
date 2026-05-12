from __future__ import annotations

import re
import sqlite3
import threading
import unicodedata
from typing import Any, Dict, List, Optional, Sequence

from services.service_logging import get_service_logger
from services.storage import VECTOR_STORE_BASE_DIR, get_chroma_persist_path, get_conn
from utils.model import get_embedding_model
from utils.report_types import PERIOD_ALIASES


logger = get_service_logger("services.rag")
DEFAULT_COLLECTION_NAME = "mineru_single_collection"
DEFAULT_HYBRID_CANDIDATE_LIMIT = 15
_CHROMA_LOCK = threading.RLock()
LEXICAL_BOOST_WEIGHTS = {
    "keyword": 0.28,
    "vector": 0.28,
    "overlap": 0.24,
    "exact": 0.12,
    "section": 0.04,
    "dual": 0.04,
}
FINANCIAL_TERM_HINTS = (
    "资本充足率",
    "不良贷款率",
    "不良率",
    "净利润",
    "归属于母公司股东的净利润",
    "营业收入",
    "毛利率",
    "经营活动产生的现金流量净额",
    "经营现金流",
    "净资产收益率",
    "加权平均净资产收益率",
    "资产负债率",
    "风险管理",
    "研发费用",
    "现金分红",
    "分红",
)
GOOD_SECTION_LABELS = {"key_metrics", "financial_analysis", "management_analysis", "risk", "business_overview"}

TOKEN_PATTERN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")
SPACE_PATTERN = re.compile(r"\s+")


class VectorIndexError(RuntimeError):
    """Raised when Chroma's vector index cannot be queried."""


def get_collection_name(_company_name: str = "") -> str:
    return DEFAULT_COLLECTION_NAME


def normalize_search_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", " ", normalized)
    return SPACE_PATTERN.sub(" ", normalized).strip()


def iter_search_tokens(text: str) -> List[str]:
    tokens: List[str] = []
    seen: set[str] = set()
    for chunk in TOKEN_PATTERN.findall(normalize_search_text(text)):
        if chunk.isdigit() and len(chunk) < 4:
            continue
        candidate = chunk.strip()
        if len(candidate) < 2 or candidate in seen:
            continue
        seen.add(candidate)
        tokens.append(candidate)
    return tokens


def build_match_query(query: str, *, exclude_texts: Sequence[str] = (), limit: int = 64) -> str:
    tokens = iter_search_tokens(query)
    excluded: set[str] = set()
    for text in exclude_texts:
        excluded.update(iter_search_tokens(text))
    filtered = [token for token in tokens if token not in excluded]
    tokens = filtered or tokens
    if not tokens:
        return '""'
    return " OR ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in tokens[:limit])


def _build_where(
    *,
    company_name: Optional[str] = None,
    report_year: Optional[int] = None,
    report_period: Optional[str] = None,
    section_label: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    clauses: List[Dict[str, Any]] = []
    if company_name:
        clauses.append({"company_name": company_name})
    if report_year is not None:
        clauses.append({"report_year": int(report_year)})
    if report_period:
        clauses.append({"report_period": report_period})
    # ❌ DISABLED: section_label filtering due to inaccurate section classification during ingestion
    # if section_label:
    #     clauses.append({"section_label": section_label})
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _normalize_rank_scores(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not hits:
        return hits
    scale = max(len(hits) - 1, 1)
    for index, hit in enumerate(hits):
        hit["normalized_score"] = 1.0 - (index / scale)
    return hits


def _extract_report_year(query: str) -> Optional[int]:
    match = re.search(r"(20\d{2})", query or "")
    return int(match.group(1)) if match else None


def _extract_report_period(query: str) -> Optional[str]:
    lowered = unicodedata.normalize("NFKC", query or "").lower()
    for alias, period in PERIOD_ALIASES.items():
        if alias in lowered:
            return period
    return None


def _rank_score(rank: Optional[int], candidate_limit: int) -> float:
    if rank is None:
        return 0.0
    return (candidate_limit - rank + 1) / candidate_limit


def _candidate_key(hit: Dict[str, Any]) -> str:
    return "|".join(
        [
            str(hit.get("source_file") or ""),
            str(hit.get("section_path") or ""),
            str(hit.get("page_start") or ""),
            str(hit.get("page_end") or ""),
            str(hit.get("content") or "")[:160],
        ]
    )


def _query_terms(query: str) -> List[str]:
    terms = [term for term in FINANCIAL_TERM_HINTS if term in query]
    terms.extend(token for token in iter_search_tokens(query) if len(token) >= 2)
    output: List[str] = []
    seen: set[str] = set()
    for term in terms:
        if term in seen:
            continue
        seen.add(term)
        output.append(term)
    return output[:12]


def _term_overlap_score(content: str, terms: Sequence[str]) -> float:
    if not terms:
        return 0.0
    return sum(1 for term in terms if term in content) / len(terms)


def _section_score(hit: Dict[str, Any]) -> float:
    label = str(hit.get("section_label") or "")
    path = str(hit.get("section_path") or "")
    return 1.0 if label in GOOD_SECTION_LABELS or any(item in path for item in GOOD_SECTION_LABELS) else 0.0


def _rerank_hybrid_candidates(
    query: str,
    keyword_hits: Sequence[Dict[str, Any]],
    vector_hits: Sequence[Dict[str, Any]],
    *,
    candidate_limit: int,
    final_limit: int,
) -> List[Dict[str, Any]]:
    terms = _query_terms(query)
    merged: Dict[str, Dict[str, Any]] = {}

    for rank, hit in enumerate(keyword_hits, start=1):
        item = merged.setdefault(_candidate_key(hit), {**dict(hit), "keyword_rank": None, "vector_rank": None})
        item["keyword_rank"] = rank

    for rank, hit in enumerate(vector_hits, start=1):
        item = merged.setdefault(_candidate_key(hit), {**dict(hit), "keyword_rank": None, "vector_rank": None})
        item["vector_rank"] = rank

    for item in merged.values():
        content = str(item.get("content") or "")
        keyword_score = _rank_score(item.get("keyword_rank"), candidate_limit)
        vector_score = _rank_score(item.get("vector_rank"), candidate_limit)
        overlap_score = _term_overlap_score(content, terms)
        exact_score = 1.0 if terms and terms[0] in content else 0.0
        dual_score = 1.0 if item.get("keyword_rank") is not None and item.get("vector_rank") is not None else 0.0
        item["keyword_normalized_score"] = keyword_score
        item["vector_normalized_score"] = vector_score
        item["fusion_score"] = (
            LEXICAL_BOOST_WEIGHTS["keyword"] * keyword_score
            + LEXICAL_BOOST_WEIGHTS["vector"] * vector_score
            + LEXICAL_BOOST_WEIGHTS["overlap"] * overlap_score
            + LEXICAL_BOOST_WEIGHTS["exact"] * exact_score
            + LEXICAL_BOOST_WEIGHTS["section"] * _section_score(item)
            + LEXICAL_BOOST_WEIGHTS["dual"] * dual_score
        )
        item["hit_source"] = "hybrid" if dual_score else ("keyword" if item.get("keyword_rank") else "vector")

    results = sorted(
        merged.values(),
        key=lambda item: (
            -float(item["fusion_score"]),
            -float(item["vector_normalized_score"]),
            -float(item["keyword_normalized_score"]),
            item.get("page_start") or 0,
        ),
    )
    return results[:final_limit]


def keyword_search(
    query: str,
    *,
    company_name: Optional[str] = None,
    report_year: Optional[int] = None,
    report_period: Optional[str] = None,
    section_label: Optional[str] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    match_query = build_match_query(
        query,
        exclude_texts=[
            company_name or "",
            str(report_year) if report_year is not None else "",
            report_period or "",
            # ❌ DISABLED: section_label filtering
            # section_label or "",
        ],
    )
    if match_query == '""':
        return []

    conn = get_conn()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        sql = """
            SELECT rc.*, bm25(rag_chunks_fts) AS score
            FROM rag_chunks_fts
            JOIN rag_chunks rc ON rc.id = rag_chunks_fts.rowid
            WHERE rag_chunks_fts MATCH ?
        """
        params: List[Any] = [match_query]
        if company_name:
            sql += " AND rc.company_name = ?"
            params.append(company_name)
        if report_year is not None:
            sql += " AND rc.report_year = ?"
            params.append(int(report_year))
        if report_period:
            sql += " AND rc.report_period = ?"
            params.append(report_period)
        # ❌ DISABLED: section_label filtering due to inaccurate section classification during ingestion
        # if section_label:
        #     sql += " AND rc.section_label = ?"
        #     params.append(section_label)
        sql += " ORDER BY score ASC, LENGTH(rc.content) DESC, rc.id ASC LIMIT ?"
        params.append(limit)
        rows = cur.execute(sql, params).fetchall()
    finally:
        cur.close()
        conn.close()

    hits = [
        {
            "id": row["id"],
            "content": row["content"],
            "score": float(row["score"]),
            "hit_source": "keyword",
            "section_path": row["section_path"],
            "section_label": row["section_label"],
            "page_start": row["page_start"],
            "page_end": row["page_end"],
            "source_file": row["source_file"],
        }
        for row in rows
    ]
    logger.info(
        "keyword_search=ok company=%s report_year=%s report_period=%s keyword_hits=%d",
        company_name or "",
        report_year if report_year is not None else "",
        report_period or "",
        len(hits),
    )
    return _normalize_rank_scores(hits)


def vector_search(
    query: str,
    *,
    company_name: Optional[str] = None,
    report_year: Optional[int] = None,
    report_period: Optional[str] = None,
    section_label: Optional[str] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    persist_dir = VECTOR_STORE_BASE_DIR / DEFAULT_COLLECTION_NAME
    if not persist_dir.exists():
        return []

    try:
        import chromadb
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"chromadb unavailable: {exc}") from exc

    where = _build_where(
        company_name=company_name,
        report_year=report_year,
        report_period=report_period,
        section_label=section_label,
    )
    try:
        query_embedding = get_embedding_model().embed_query(query)
        with _CHROMA_LOCK:
            client = chromadb.PersistentClient(path=str(get_chroma_persist_path(persist_dir)))
            try:
                collection = client.get_collection(name="docs")
            except Exception:
                logger.info("vector_search=empty collection=%s reason=missing_collection", DEFAULT_COLLECTION_NAME)
                return []
            results = collection.query(
                query_embeddings=[query_embedding],
                n_results=limit,
                where=where,
            )
    except Exception as exc:
        logger.exception(
            "vector_search=failed collection=%s company=%s report_year=%s report_period=%s error=%s",
            DEFAULT_COLLECTION_NAME,
            company_name or "",
            report_year if report_year is not None else "",
            report_period or "",
            exc,
        )
        raise VectorIndexError("Vector index is corrupted or failed validation; re-run ingestion before querying.") from exc

    documents = results.get("documents", [[]])[0]
    metadatas = results.get("metadatas", [[]])[0]
    distances = results.get("distances", [[]])[0]
    hits: List[Dict[str, Any]] = []
    for document, metadata, distance in zip(documents, metadatas, distances):
        hits.append(
            {
                "id": metadata.get("chunk_id"),
                "content": document,
                "score": float(distance),
                "hit_source": "vector",
                "section_path": metadata.get("section_path"),
                "section_label": metadata.get("section_label"),
                "page_start": metadata.get("page_start"),
                "page_end": metadata.get("page_end"),
                "source_file": metadata.get("source_file"),
            }
        )
    logger.info(
        "vector_search=ok collection=%s company=%s report_year=%s report_period=%s vector_hits=%d",
        DEFAULT_COLLECTION_NAME,
        company_name or "",
        report_year if report_year is not None else "",
        report_period or "",
        len(hits),
    )
    return _normalize_rank_scores(hits)


def hybrid_search(
    query: str,
    *,
    company_name: Optional[str] = None,
    report_year: Optional[int] = None,
    report_period: Optional[str] = None,
    section_label: Optional[str] = None,
    limit: int = 5,
    candidate_limit: int = DEFAULT_HYBRID_CANDIDATE_LIMIT,
) -> List[Dict[str, Any]]:
    candidate_limit = max(int(candidate_limit or DEFAULT_HYBRID_CANDIDATE_LIMIT), int(limit or 1))
    keyword_hits = keyword_search(
        query,
        company_name=company_name,
        report_year=report_year,
        report_period=report_period,
        section_label=section_label,
        limit=candidate_limit,
    )
    vector_hits = vector_search(
        query,
        company_name=company_name,
        report_year=report_year,
        report_period=report_period,
        section_label=section_label,
        limit=candidate_limit,
    )

    results = _rerank_hybrid_candidates(
        query,
        keyword_hits,
        vector_hits,
        candidate_limit=candidate_limit,
        final_limit=limit,
    )
    logger.info(
        "hybrid_search=ok collection=%s company=%s report_year=%s report_period=%s keyword_hits=%d vector_hits=%d candidate_limit=%d fusion_hits=%d",
        DEFAULT_COLLECTION_NAME,
        company_name or "",
        report_year if report_year is not None else "",
        report_period or "",
        len(keyword_hits),
        len(vector_hits),
        candidate_limit,
        len(results),
    )
    return results


def search_report_excerpts(
    company_name: str,
    query: str,
    n_results: int = 3,
    *,
    report_year: Optional[int] = None,
    report_period: Optional[str] = None,
    section_label: Optional[str] = None,
    candidate_limit: int = DEFAULT_HYBRID_CANDIDATE_LIMIT,
) -> Dict[str, Any]:
    resolved_report_year = report_year if report_year is not None else _extract_report_year(query)
    resolved_report_period = report_period or _extract_report_period(query)
    results = hybrid_search(
        query,
        company_name=company_name,
        report_year=resolved_report_year,
        report_period=resolved_report_period,
        section_label=section_label,
        limit=n_results,
        candidate_limit=candidate_limit,
    )
    if not results:
        logger.info(
            "rag_search=empty collection=%s company=%s report_year=%s report_period=%s section_label=%s fusion_hits=0",
            DEFAULT_COLLECTION_NAME,
            company_name,
            resolved_report_year if resolved_report_year is not None else "",
            resolved_report_period or "",
            section_label or "",
        )
        return {
            "success": True,
            "company_name": company_name,
            "query": query,
            "formatted_result": f"No relevant excerpts found for '{company_name}'.",
            "report_year": resolved_report_year,
            "report_period": resolved_report_period,
            "section_label": section_label,
        }

    formatted = [f"Found {len(results)} relevant excerpts for '{company_name}':", ""]
    for index, item in enumerate(results, start=1):
        section = item.get("section_path") or "Unknown Section"
        formatted.append(f"--- Excerpt {index} ---")
        formatted.append(f"[{section}]")
        formatted.append(str(item.get("content") or ""))
        formatted.append("")
    logger.info(
        "rag_search=ok collection=%s company=%s report_year=%s report_period=%s section_label=%s fusion_hits=%d",
        DEFAULT_COLLECTION_NAME,
        company_name,
        resolved_report_year if resolved_report_year is not None else "",
        resolved_report_period or "",
        section_label or "",
        len(results),
    )
    return {
        "success": True,
        "company_name": company_name,
        "query": query,
        "formatted_result": "\n".join(formatted).strip(),
        "report_year": resolved_report_year,
        "report_period": resolved_report_period,
        "section_label": section_label,
    }
