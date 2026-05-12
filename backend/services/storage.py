from __future__ import annotations

import os
import sqlite3
import hashlib
import subprocess
import tempfile
from pathlib import Path
from typing import Sequence

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs) -> bool:
        return False


BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_DIR / ".env")

SQL_BASE_DIR = Path(os.getenv("SQL_BASE_DIR", str(BACKEND_DIR / "database" / "sql_stores")))
DB_PATH = SQL_BASE_DIR / "financial.db"
FILES_DIR = BACKEND_DIR / "database" / "files"
LOGS_DIR = BACKEND_DIR / "logs"
DEBUG_DIR = BACKEND_DIR / "database" / "debug"
VECTOR_STORE_BASE_DIR = BACKEND_DIR / "database" / "vector_stores"


def get_chroma_persist_path(real_dir: Path) -> Path:
    """Return an ASCII Windows junction path for Chroma while storing files in real_dir."""
    real_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" or str(real_dir).isascii():
        return real_dir

    alias_root = Path(os.getenv("CHROMA_ALIAS_DIR", str(Path(tempfile.gettempdir()) / "fin_chroma_alias")))
    if not str(alias_root).isascii():
        alias_root = Path(f"{BACKEND_DIR.drive}\\") / ".fin_chroma_alias"
    alias_root.mkdir(parents=True, exist_ok=True)

    alias = alias_root / hashlib.sha1(str(real_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    if os.path.lexists(alias):
        try:
            if os.path.samefile(alias, real_dir):
                return alias
        except OSError:
            os.rmdir(alias)
        else:
            raise RuntimeError(f"Chroma alias path already exists for another target: {alias}")

    result = subprocess.run(
        ["cmd", "/d", "/c", "mklink", "/J", str(alias), str(real_dir)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
    )
    if result.returncode != 0 or not os.path.samefile(alias, real_dir):
        raise RuntimeError((result.stderr or result.stdout or "failed to create Chroma junction").strip())
    return alias


def ensure_dirs() -> None:
    for directory in (SQL_BASE_DIR, FILES_DIR, LOGS_DIR, DEBUG_DIR, VECTOR_STORE_BASE_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def ensure_schema(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS company_info (
                ticker TEXT PRIMARY KEY,
                company_name TEXT,
                industry TEXT,
                sector TEXT,
                business_model TEXT,
                scale_tag TEXT,
                reporting_currency TEXT,
                Country TEXT,
                normalized_name TEXT,
                aliases TEXT,
                download_code TEXT
            );
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS dim_stock_mapping (
                stock_code TEXT PRIMARY KEY,
                company_full_name TEXT NOT NULL,
                company_short_name TEXT,
                aliases TEXT,
                pinyin_initials TEXT
            );
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS financial_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT,
                report_year INTEGER,
                report_period TEXT,
                period_type TEXT,
                category TEXT,
                metric_name TEXT,
                metric_value REAL,
                unit TEXT,
                yoy_growth REAL,
                qoq_growth REAL,
                segment TEXT,
                source_file TEXT
            );
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS rag_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file TEXT NOT NULL,
                company_name TEXT NOT NULL,
                ticker TEXT,
                report_year INTEGER,
                report_period TEXT,
                section_path TEXT,
                section_label TEXT,
                page_start INTEGER,
                page_end INTEGER,
                content_type TEXT,
                chunk_index INTEGER,
                keyword_tags TEXT,
                content TEXT NOT NULL,
                metadata_json TEXT
            );
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS ingestion_debug_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file TEXT NOT NULL,
                company_name TEXT,
                report_year INTEGER,
                report_period TEXT,
                created_at TEXT NOT NULL,
                debug_path TEXT NOT NULL
            );
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_dim_stock_mapping_full_name
            ON dim_stock_mapping (company_full_name);
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_dim_stock_mapping_short_name
            ON dim_stock_mapping (company_short_name);
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_financial_metrics_lookup
            ON financial_metrics (ticker, metric_name, report_year, report_period);
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_financial_metrics_source_file
            ON financial_metrics (source_file);
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_rag_chunks_lookup
            ON rag_chunks (company_name, report_year, report_period, section_label);
            """
        )
        conn.commit()
    finally:
        cursor.close()
    ensure_rag_fts_table(conn)


def _build_search_text(section_path: str, content: str) -> str:
    base = f"{section_path} {section_path} {content}".lower()
    normalized = "".join(char if (char.isalnum() or "\u4e00" <= char <= "\u9fff") else " " for char in base)
    return " ".join(part for part in normalized.split() if len(part) >= 2)


def _create_rag_chunks_fts(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE VIRTUAL TABLE rag_chunks_fts
        USING fts5(
            search_text,
            source_file UNINDEXED,
            tokenize='unicode61 remove_diacritics 0'
        );
        """
    )


def ensure_rag_fts_table(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()
    try:
        row = cursor.execute(
            """
            SELECT sql
            FROM sqlite_master
            WHERE type = 'table' AND name = 'rag_chunks_fts'
            """
        ).fetchone()
        recreate = row is None
        if row is not None:
            sql = (row[0] or "").lower()
            expected_tokens = ("search_text", "source_file unindexed", "unicode61")
            if any(token not in sql for token in expected_tokens):
                cursor.execute("DROP TABLE rag_chunks_fts;")
                recreate = True
        if recreate:
            _create_rag_chunks_fts(cursor)
            conn.commit()
            rebuild_rag_fts(conn)
    finally:
        cursor.close()


def rebuild_rag_fts(conn: sqlite3.Connection) -> None:
    ensure_rag_fts_table(conn)
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM rag_chunks_fts;")
        rows = cursor.execute(
            """
            SELECT id, COALESCE(section_path, ''), COALESCE(content, ''), COALESCE(source_file, '')
            FROM rag_chunks
            ORDER BY id ASC
            """
        ).fetchall()
        cursor.executemany(
            """
            INSERT INTO rag_chunks_fts(rowid, search_text, source_file)
            VALUES (?, ?, ?)
            """,
            [(row[0], _build_search_text(row[1], row[2]), row[3]) for row in rows],
        )
        conn.commit()
    finally:
        cursor.close()


def sync_rag_fts_for_source_files(conn: sqlite3.Connection, source_files: Sequence[str]) -> None:
    ensure_rag_fts_table(conn)
    normalized = sorted({str(source_file).strip() for source_file in source_files if str(source_file).strip()})
    if not normalized:
        return

    placeholders = ", ".join("?" for _ in normalized)
    cursor = conn.cursor()
    try:
        cursor.execute(f"DELETE FROM rag_chunks_fts WHERE source_file IN ({placeholders})", normalized)
        rows = cursor.execute(
            f"""
            SELECT id, COALESCE(section_path, ''), COALESCE(content, ''), COALESCE(source_file, '')
            FROM rag_chunks
            WHERE source_file IN ({placeholders})
            ORDER BY id ASC
            """,
            normalized,
        ).fetchall()
        cursor.executemany(
            """
            INSERT INTO rag_chunks_fts(rowid, search_text, source_file)
            VALUES (?, ?, ?)
            """,
            [(row[0], _build_search_text(row[1], row[2]), row[3]) for row in rows],
        )
        conn.commit()
    finally:
        cursor.close()


def get_conn() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH)
    ensure_schema(conn)
    return conn
