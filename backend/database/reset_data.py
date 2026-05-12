"""Reset runtime experiment data while preserving mapping tables.

Usage:
    python reset_data.py              # interactive confirmation
    python reset_data.py --dry-run    # preview only
    python reset_data.py --yes        # skip confirmation
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import List

# Ensure backend/ is on sys.path so services.* can be imported
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import load_workbook

BASE_DIR = Path(__file__).resolve().parent
SQL_STORES_DIR = BASE_DIR / "sql_stores"
FILES_DIR = BASE_DIR / "files"
DEBUG_DIR = BASE_DIR / "debug"
VECTOR_STORES_DIR = BASE_DIR / "vector_stores"

# Tables whose data rows should be cleared (but table structure is kept).
RESET_TABLES = (
    "company_info",
    "financial_metrics",
    "rag_chunks",
    "ingestion_debug_runs",
    "company_master",
    "company_registry",
)
# Tables to preserve entirely.
PRESERVED_TABLES = ("dim_stock_mapping",)
# FTS virtual tables associated with rag_chunks — rebuilt after rag_chunks is cleared.
FTS_TABLES = ("rag_chunks_fts",)

# Only reset the primary Excel export file, not backup copies.
TARGET_EXCEL = "financial.xlsx"


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1;",
        (table_name,),
    ).fetchone()
    return bool(row)


def reset_sqlite(db_path: Path, *, dry_run: bool) -> List[str]:
    """Clear all RESET_TABLES rows in a single .db file; drop & recreate FTS."""
    actions: List[str] = []
    conn = sqlite3.connect(db_path)
    try:
        # 1. Clear data tables
        for table in RESET_TABLES:
            if not _table_exists(conn, table):
                continue
            count = conn.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0]
            actions.append(f"  {db_path.name} → {table}: {count} rows")
            if not dry_run:
                conn.execute(f"DELETE FROM {table};")
                if _table_exists(conn, "sqlite_sequence"):
                    conn.execute("DELETE FROM sqlite_sequence WHERE name = ?;", (table,))

        # 2. Drop FTS virtual tables (they depend on rag_chunks data)
        for fts in FTS_TABLES:
            if not _table_exists(conn, fts):
                continue
            if not dry_run:
                conn.execute(f"DROP TABLE IF EXISTS {fts};")
            actions.append(f"  {db_path.name} → {fts}: dropped")

        if not dry_run:
            conn.commit()
            # Rebuild empty FTS table structure after dropping
            from services.storage import ensure_rag_fts_table
            ensure_rag_fts_table(conn)
    finally:
        conn.close()
    return actions


def reset_excel(excel_path: Path, *, dry_run: bool) -> List[str]:
    """Clear data rows in target sheets of the primary Excel export."""
    actions: List[str] = []
    if not excel_path.exists():
        return actions
    workbook = load_workbook(excel_path)
    changed = False
    try:
        for sheet_name in RESET_TABLES:
            if sheet_name not in workbook.sheetnames:
                continue
            sheet = workbook[sheet_name]
            data_rows = max(sheet.max_row - 1, 0)
            if data_rows == 0:
                continue
            actions.append(f"  {excel_path.name} → {sheet_name}: {data_rows} rows")
            if not dry_run:
                sheet.delete_rows(2, data_rows)
                changed = True
        if not dry_run and changed:
            workbook.save(excel_path)
    finally:
        workbook.close()
    return actions


def reset_vector_stores(base_dir: Path, *, dry_run: bool) -> List[str]:
    """Delete all ChromaDB collection directories inside vector_stores/."""
    actions: List[str] = []
    if not base_dir.exists():
        actions.append("  vector_stores: directory not found")
        return actions

    collections = [d for d in base_dir.iterdir() if d.is_dir()]
    if not collections:
        actions.append("  vector_stores: empty")
        return actions

    for coll_dir in collections:
        size_mb = sum(f.stat().st_size for f in coll_dir.rglob("*") if f.is_file()) / (1024 * 1024)
        actions.append(f"  vector_stores/{coll_dir.name}: {size_mb:.1f} MB")
        if not dry_run:
            try:
                shutil.rmtree(coll_dir)
            except PermissionError as exc:
                actions.append(f"  WARNING: failed to delete {coll_dir.name}: {exc}")
                actions.append(f"  Stop the application and run reset again.")

    return actions


def reset_directory(target_dir: Path, *, label: str, dry_run: bool) -> List[str]:
    """Wipe all contents of a directory, then recreate it (empty)."""
    actions: List[str] = []
    if not target_dir.exists():
        actions.append(f"  {label}: not found")
        return actions

    entries = list(target_dir.iterdir())
    actions.append(f"  {label}: {len(entries)} entries")
    if dry_run:
        return actions

    for entry in entries:
        if entry.is_dir():
            try:
                shutil.rmtree(entry)
            except PermissionError as exc:
                actions.append(f"  WARNING: failed to delete {entry.name}: {exc}")
        else:
            entry.unlink(missing_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    return actions


def run_reset(*, dry_run: bool) -> List[str]:
    actions: List[str] = []
    actions.append(f"Preserved tables: {', '.join(PRESERVED_TABLES)}")
    actions.append("")

    # --- SQLite ---
    actions.append("[SQLite]")
    for db_path in sorted(SQL_STORES_DIR.glob("*.db")):
        actions.extend(reset_sqlite(db_path, dry_run=dry_run))

    # --- Excel ---
    excel_path = SQL_STORES_DIR / TARGET_EXCEL
    if excel_path.exists():
        actions.append("")
        actions.append("[Excel]")
        actions.extend(reset_excel(excel_path, dry_run=dry_run))

    # --- Vector stores ---
    actions.append("")
    actions.append("[Vector Stores]")
    actions.extend(reset_vector_stores(VECTOR_STORES_DIR, dry_run=dry_run))

    # --- Files (downloaded PDFs, parsed outputs) ---
    actions.append("")
    actions.append("[Files]")
    actions.extend(reset_directory(FILES_DIR, label="files", dry_run=dry_run))
    if not dry_run:
        (FILES_DIR / "_pending").mkdir(parents=True, exist_ok=True)

    # --- Debug logs ---
    actions.append("")
    actions.append("[Debug]")
    actions.extend(reset_directory(DEBUG_DIR, label="debug", dry_run=dry_run))

    return actions


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reset runtime data (financial metrics, rag chunks, vector stores, debug logs). "
                    "Preserves dim_stock_mapping table."
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without deleting data.")
    parser.add_argument("--yes", action="store_true", help="Skip interactive confirmation.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.dry_run and not args.yes:
        prompt = (
            "This will clear company_info, financial_metrics, rag_chunks, "
            "vector stores, files, and debug logs. dim_stock_mapping is preserved. "
            "Continue? [y/N]: "
        )
        if input(prompt).strip().lower() not in {"y", "yes"}:
            print("Cancelled.")
            return

    for action in run_reset(dry_run=args.dry_run):
        print(action)
    print("Done." if not args.dry_run else "Dry run complete.")


if __name__ == "__main__":
    main()
