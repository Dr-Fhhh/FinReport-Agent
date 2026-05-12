"""Initialize an empty local database for the open-source repo.

The script creates the schema and tries to load the bundled company mapping
seed. If the seed is absent, the database is still initialized and users can
populate `dim_stock_mapping` later with `database/build_mapping.py`.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pandas as pd


BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from services.storage import DB_PATH, ensure_schema  # noqa: E402


SEED_PATH = Path(__file__).resolve().parent / "seeds" / "dim_stock_mapping.csv"
MAPPING_COLUMNS = [
    "stock_code",
    "company_full_name",
    "company_short_name",
    "aliases",
    "pinyin_initials",
]


def load_mapping_seed() -> pd.DataFrame | None:
    if not SEED_PATH.exists():
        return None
    dataframe = pd.read_csv(SEED_PATH, dtype=str).fillna("")
    return dataframe[MAPPING_COLUMNS]


def initialize_database() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        ensure_schema(conn)
        conn.execute("DELETE FROM dim_stock_mapping;")
        mapping_df = load_mapping_seed()
        if mapping_df is not None:
            mapping_df.to_sql("dim_stock_mapping", conn, if_exists="append", index=False)
        for table_name in ("company_info", "financial_metrics", "rag_chunks", "ingestion_debug_runs"):
            conn.execute(f"DELETE FROM {table_name};")
        conn.commit()
    print(f"Initialized database at {DB_PATH}")
    if mapping_df is None:
        print("No seed mapping file found. Run `python database/build_mapping.py --source tushare` or provide a CSV seed later.")
    else:
        print(f"Loaded {len(mapping_df)} dim_stock_mapping rows")


if __name__ == "__main__":
    initialize_database()
