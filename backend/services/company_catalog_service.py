from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Iterable, List, Optional

from orchestration.state import CompanyMatch
from services.service_logging import get_service_logger
from services.storage import get_conn


logger = get_service_logger("services.company_catalog")

ALIAS_SPLIT_RE = re.compile(r"[、,，;/\s]+")
STRIP_RE = re.compile(r"[\s\u3000()（）\[\]{}<>《》\"“”‘’'`~!@#$%^&*+=|\\/_\-:：;；,.，?？]+")
CODE_RE = re.compile(r"(\d{6})")
COMPANY_SUFFIXES = ("集团股份有限公司", "股份有限公司", "控股股份有限公司", "集团有限公司", "有限责任公司", "有限公司")

TERM_PRIORITY = {
    "stock_code": 0,
    "numeric_code": 1,
    "full_name": 2,
    "short_name": 3,
    "alias": 4,
}


class CompanyCatalogService:
    def __init__(self, backend_dir: Optional[Path] = None) -> None:
        self.backend_dir = backend_dir or Path(__file__).resolve().parents[1]
        self._companies_cache: Optional[List[CompanyMatch]] = None

    @staticmethod
    def normalize_text(text: str) -> str:
        normalized = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
        return STRIP_RE.sub("", normalized)

    def list_companies(self) -> List[CompanyMatch]:
        if self._companies_cache is None:
            self._companies_cache = self._load_companies()
        return [CompanyMatch(**company.__dict__) for company in self._companies_cache]

    def resolve_mentions(self, query: str) -> List[CompanyMatch]:
        query_norm = self.normalize_text(query)
        if not query_norm:
            return []

        matches: List[tuple[int, int, int, CompanyMatch]] = []
        for company in self.list_companies():
            best_match = self._best_query_match(company, query_norm)
            if not best_match:
                continue
            position, term_type, term_value = best_match
            matches.append(
                (
                    position,
                    TERM_PRIORITY[term_type],
                    -len(self.normalize_text(term_value)),
                    CompanyMatch(
                        **{
                            **company.__dict__,
                            "raw_name": term_value,
                            "score": 1.0,
                            "match_type": term_type,
                        }
                    ),
                )
            )

        matches.sort(key=lambda item: (item[0], item[1], item[2]))
        resolved: List[CompanyMatch] = []
        seen: set[str] = set()
        for _, _, _, company in matches:
            if company.company_name in seen:
                continue
            seen.add(company.company_name)
            resolved.append(company)
        return resolved

    def resolve_company(self, raw_name: str) -> Optional[CompanyMatch]:
        raw_norm = self.normalize_text(raw_name)
        if not raw_norm:
            return None

        candidates: List[tuple[int, int, CompanyMatch]] = []
        for company in self.list_companies():
            exact_match = self._best_exact_match(company, raw_norm)
            if not exact_match:
                continue
            term_type, term_value = exact_match
            candidates.append(
                (
                    TERM_PRIORITY[term_type],
                    -len(self.normalize_text(term_value)),
                    CompanyMatch(
                        **{
                            **company.__dict__,
                            "raw_name": raw_name.strip(),
                            "score": 1.0,
                            "match_type": term_type,
                        }
                    ),
                )
            )

        if not candidates:
            return None

        candidates.sort(key=lambda item: (item[0], item[1], item[2].stock_code or item[2].company_name))
        best_priority = candidates[0][:2]
        tied = [item for item in candidates if item[:2] == best_priority]
        if len(tied) > 1:
            logger.warning("ambiguous company match raw=%s candidates=%s", raw_name, [item[2].stock_code for item in tied])
            return None
        return tied[0][2]

    def storage_ticker(self, ticker: Optional[str], company_name: str) -> str:
        normalized_ticker = (ticker or "").strip()
        if normalized_ticker:
            return normalized_ticker
        match = self.resolve_company(company_name)
        if match and match.stock_code:
            return match.stock_code
        return f"NAME::{company_name.strip()}"

    def ensure_company(
        self,
        *,
        ticker: Optional[str],
        company_name: str,
        source_file: Optional[str] = None,
        download_code: Optional[str] = None,
    ) -> None:
        storage_ticker = self.storage_ticker(ticker, company_name)
        mapping_match = self.resolve_company(company_name)
        aliases = self._build_company_aliases(mapping_match, company_name, storage_ticker, source_file=source_file)
        resolved_download_code = download_code or (mapping_match.download_code if mapping_match else None) or self._extract_download_code(storage_ticker)

        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO company_info (ticker, company_name, normalized_name, aliases, download_code)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    company_name = excluded.company_name,
                    normalized_name = excluded.normalized_name,
                    aliases = excluded.aliases,
                    download_code = COALESCE(excluded.download_code, company_info.download_code);
                """,
                (
                    storage_ticker,
                    company_name,
                    self.normalize_text(company_name),
                    json.dumps(aliases, ensure_ascii=False),
                    resolved_download_code,
                ),
            )
            conn.commit()
        finally:
            cur.close()
            conn.close()
        self._companies_cache = None

    def source_file_exists(self, source_file: str) -> bool:
        conn = get_conn()
        cur = conn.cursor()
        try:
            return bool(cur.execute("SELECT 1 FROM financial_metrics WHERE source_file = ? LIMIT 1;", (Path(source_file).name,)).fetchone())
        finally:
            cur.close()
            conn.close()

    def _load_companies(self) -> List[CompanyMatch]:
        conn = get_conn()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        try:
            try:
                mapping_rows = cur.execute("SELECT * FROM dim_stock_mapping ORDER BY stock_code ASC;").fetchall()
            except sqlite3.OperationalError:
                logger.warning("dim_stock_mapping table is missing. Please run backend/database/build_mapping.py first.")
                mapping_rows = []
            info_rows = cur.execute("SELECT ticker, company_name, aliases, download_code FROM company_info ORDER BY ticker ASC;").fetchall()
        finally:
            cur.close()
            conn.close()

        companies: List[CompanyMatch] = []
        mapped_names: set[str] = set()
        mapped_tickers: set[str] = set()

        for row in mapping_rows:
            record = dict(row)
            stock_code = str(record.get("stock_code") or record.get("ticker") or "").strip()
            company_full_name = str(record.get("company_full_name") or record.get("company_name") or "").strip()
            company_short_name = str(record.get("company_short_name") or company_full_name).strip()
            if not stock_code or not company_full_name:
                continue

            aliases = self._build_mapping_aliases(record, company_full_name, company_short_name, stock_code)
            download_code = self._extract_download_code(stock_code)
            companies.append(
                CompanyMatch(
                    company_id=stock_code,
                    company_name=company_full_name,
                    company_short_name=company_short_name,
                    stock_code=stock_code,
                    ticker=stock_code,
                    download_code=download_code,
                    cninfo_code=download_code,
                    market=self._market_from_code(stock_code),
                    exchange=self._exchange_from_code(stock_code),
                    aliases=aliases,
                    search_keywords=aliases,
                    data_tickers=self._resolve_data_tickers(stock_code, company_full_name, company_short_name),
                    source="dim_stock_mapping",
                )
            )
            mapped_names.add(company_full_name)
            mapped_tickers.add(stock_code)

        for row in info_rows:
            ticker = str(row["ticker"] or "").strip()
            company_name = str(row["company_name"] or "").strip()
            if not ticker or not company_name or company_name in mapped_names or ticker in mapped_tickers:
                continue
            aliases = {company_name, ticker}
            aliases.update(self._company_name_variants(company_name))
            aliases.update(self._parse_alias_value(row["aliases"]))
            download_code = str(row["download_code"]).strip() if row["download_code"] else self._extract_download_code(ticker)
            if download_code:
                aliases.add(download_code)
            deduped_aliases = sorted({item.strip() for item in aliases if item and item.strip()}, key=lambda item: (-len(item), item))
            companies.append(
                CompanyMatch(
                    company_id=ticker,
                    company_name=company_name,
                    company_short_name=next(iter(sorted(self._company_name_variants(company_name), key=len))) if self._company_name_variants(company_name) else company_name,
                    stock_code=ticker,
                    ticker=ticker,
                    download_code=download_code,
                    cninfo_code=download_code,
                    market=self._market_from_code(ticker),
                    exchange=self._exchange_from_code(ticker),
                    aliases=deduped_aliases,
                    search_keywords=deduped_aliases,
                    data_tickers=[ticker],
                    source="company_info",
                )
            )
        return companies

    def _build_mapping_aliases(self, record: dict[str, Any], company_full_name: str, company_short_name: str, stock_code: str) -> List[str]:
        aliases = {company_full_name, company_short_name, stock_code}
        aliases.update(self._company_name_variants(company_full_name))
        aliases.update(self._company_name_variants(company_short_name))
        numeric_code = self._extract_download_code(stock_code)
        if numeric_code:
            aliases.add(numeric_code)
        for column in ("aliases", "alias", "alias_list", "company_aliases", "all_aliases"):
            aliases.update(self._parse_alias_value(record.get(column)))
        return sorted({item.strip() for item in aliases if item and item.strip()}, key=lambda item: (-len(item), item))

    def _build_company_aliases(
        self,
        mapping_match: Optional[CompanyMatch],
        company_name: str,
        storage_ticker: str,
        *,
        source_file: Optional[str] = None,
    ) -> List[str]:
        aliases = {company_name, storage_ticker}
        aliases.update(self._company_name_variants(company_name))
        if source_file:
            aliases.add(Path(source_file).stem)
        if mapping_match:
            aliases.add(mapping_match.company_name)
            if mapping_match.company_short_name:
                aliases.add(mapping_match.company_short_name)
            aliases.update(mapping_match.aliases)
            if mapping_match.download_code:
                aliases.add(mapping_match.download_code)
        return sorted({item.strip() for item in aliases if item and item.strip()}, key=lambda item: (-len(item), item))

    @staticmethod
    def _company_name_variants(company_name: str) -> set[str]:
        clean_name = str(company_name or "").strip()
        if not clean_name:
            return set()
        aliases = {clean_name}
        for suffix in COMPANY_SUFFIXES:
            if clean_name.endswith(suffix):
                aliases.add(clean_name[: -len(suffix)].strip())
        return {item for item in aliases if item}

    def _best_query_match(self, company: CompanyMatch, query_norm: str) -> Optional[tuple[int, str, str]]:
        best: Optional[tuple[int, int, int, str, str]] = None
        for term_type, term_value in self._iter_exact_terms(company):
            term_norm = self.normalize_text(term_value)
            if not term_norm:
                continue
            for index in self._iter_query_positions(query_norm, term_norm, term_type):
                candidate = (index, TERM_PRIORITY[term_type], -len(term_norm), term_type, term_value)
                if best is None or candidate < best:
                    best = candidate
        return None if best is None else (best[0], best[3], best[4])

    def _best_exact_match(self, company: CompanyMatch, raw_norm: str) -> Optional[tuple[str, str]]:
        best: Optional[tuple[int, int, str, str]] = None
        for term_type, term_value in self._iter_exact_terms(company):
            term_norm = self.normalize_text(term_value)
            if not term_norm or term_norm != raw_norm:
                continue
            candidate = (TERM_PRIORITY[term_type], -len(term_norm), term_type, term_value)
            if best is None or candidate < best:
                best = candidate
        return None if best is None else (best[2], best[3])

    def _iter_exact_terms(self, company: CompanyMatch) -> Iterable[tuple[str, str]]:
        if company.stock_code:
            yield "stock_code", company.stock_code
        if company.download_code:
            yield "numeric_code", company.download_code
        if company.company_name:
            yield "full_name", company.company_name
        if company.company_short_name:
            yield "short_name", company.company_short_name
        seen: set[str] = set()
        for alias in company.aliases or []:
            alias_key = self.normalize_text(alias)
            if not alias_key or alias_key in seen:
                continue
            seen.add(alias_key)
            yield "alias", alias

    def _iter_query_positions(self, query_norm: str, term_norm: str, term_type: str) -> Iterable[int]:
        start = 0
        while True:
            index = query_norm.find(term_norm, start)
            if index < 0:
                return
            end = index + len(term_norm)
            before = query_norm[index - 1] if index > 0 else ""
            after = query_norm[end] if end < len(query_norm) else ""
            if self._valid_query_boundary(before, after, term_type):
                yield index
            start = index + 1

    @staticmethod
    def _valid_query_boundary(before: str, after: str, term_type: str) -> bool:
        if CompanyCatalogService._is_ascii_letter(before) or CompanyCatalogService._is_ascii_letter(after):
            return False
        if term_type in {"stock_code", "numeric_code"} and (before.isdigit() or after.isdigit()):
            return False
        return True

    @staticmethod
    def _is_ascii_letter(value: str) -> bool:
        return len(value) == 1 and value.isascii() and value.isalpha()

    def _resolve_data_tickers(self, stock_code: str, company_full_name: str, company_short_name: str) -> List[str]:
        ordered: List[str] = []
        self._append_unique(ordered, stock_code)
        self._append_unique(ordered, self._extract_download_code(stock_code))

        conn = get_conn()
        cur = conn.cursor()
        try:
            if stock_code:
                for (ticker,) in cur.execute("SELECT DISTINCT ticker FROM company_info WHERE ticker = ?;", (stock_code,)).fetchall():
                    self._append_unique(ordered, ticker)
            numeric_code = self._extract_download_code(stock_code)
            if numeric_code:
                for (ticker,) in cur.execute("SELECT DISTINCT ticker FROM company_info WHERE download_code = ?;", (numeric_code,)).fetchall():
                    self._append_unique(ordered, ticker)
            company_names = [name for name in {company_full_name, company_short_name} if name]
            if company_names:
                placeholders = ", ".join("?" for _ in company_names)
                for (ticker,) in cur.execute(f"SELECT DISTINCT ticker FROM company_info WHERE company_name IN ({placeholders});", company_names).fetchall():
                    self._append_unique(ordered, ticker)
            if ordered:
                placeholders = ", ".join("?" for _ in ordered)
                metric_tickers = {row[0] for row in cur.execute(f"SELECT DISTINCT ticker FROM financial_metrics WHERE ticker IN ({placeholders});", ordered).fetchall() if row and row[0]}
                ordered = [ticker for ticker in ordered if ticker in metric_tickers] or ordered
        finally:
            cur.close()
            conn.close()
        return ordered

    @staticmethod
    def _append_unique(values: List[str], value: Optional[str]) -> None:
        if value and value not in values:
            values.append(value)

    @staticmethod
    def _parse_alias_value(value: Any) -> List[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        text = str(value).strip()
        if not text or text.lower() == "none":
            return []
        if text.startswith("[") and text.endswith("]"):
            try:
                loaded = json.loads(text)
            except Exception:
                loaded = None
            if isinstance(loaded, list):
                return [str(item).strip() for item in loaded if str(item).strip()]
        return [item.strip() for item in ALIAS_SPLIT_RE.split(text) if item and item.strip()]

    @staticmethod
    def _extract_download_code(stock_code: Optional[str]) -> Optional[str]:
        if not stock_code:
            return None
        match = CODE_RE.search(str(stock_code))
        return match.group(1) if match else None

    @staticmethod
    def _market_from_code(code: Optional[str]) -> Optional[str]:
        upper = str(code or "").upper()
        if upper.endswith((".SZ", ".SH")):
            return "CN"
        if upper.endswith(".HK"):
            return "HK"
        if upper.endswith(".US"):
            return "US"
        return None

    @staticmethod
    def _exchange_from_code(code: Optional[str]) -> Optional[str]:
        upper = str(code or "").upper()
        if upper.endswith(".SZ"):
            return "SZ"
        if upper.endswith(".SH"):
            return "SH"
        if upper.endswith(".HK"):
            return "HKEX"
        if upper.endswith(".US"):
            return "US"
        return None
