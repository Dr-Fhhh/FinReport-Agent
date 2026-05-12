"""Build the A-share company mapping table for local use.

Two modes are supported:

1. Load from a local CSV seed.
2. Fetch from Tushare with a user-provided token.

The open-source repo keeps this script token-free. If you prefer the safer
distribution model, do not publish a generated mapping file and let users build
the table locally with their own Tushare credentials.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path

import pandas as pd
from pypinyin import Style, pinyin


BASE_DIR = Path(__file__).resolve().parent
SQL_STORES_DIR = BASE_DIR / "sql_stores"
DB_PATH = SQL_STORES_DIR / "financial.db"
SEED_PATH = BASE_DIR / "seeds" / "dim_stock_mapping.csv"
TABLE_NAME = "dim_stock_mapping"
EXPECTED_COLUMNS = [
    "stock_code",
    "company_full_name",
    "company_short_name",
    "aliases",
    "pinyin_initials",
]


def get_pinyin_initials(text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    initials = pinyin(text, style=Style.FIRST_LETTER, strict=False)
    return "".join(item[0] for item in initials).lower()


def load_seed(csv_path: Path) -> pd.DataFrame:
    if not csv_path.exists():
        raise FileNotFoundError(f"Seed file not found: {csv_path}")

    dataframe = pd.read_csv(csv_path, dtype=str).fillna("")
    missing = [column for column in EXPECTED_COLUMNS if column not in dataframe.columns]
    if missing:
        raise ValueError(f"Seed file is missing required columns: {missing}")
    return dataframe[EXPECTED_COLUMNS]


def fetch_from_tushare(token: str) -> pd.DataFrame:
    try:
        import tushare as ts
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("tushare is not installed. Run `pip install -r requirements.txt` first.") from exc

    ts.set_token(token)
    pro = ts.pro_api()
    dataframe = pro.stock_basic(
        exchange="",
        list_status="L",
        fields="ts_code,symbol,name,fullname",
    )
    if dataframe.empty:
        raise RuntimeError("Tushare returned an empty dataset.")

    dataframe = dataframe.rename(
        columns={
            "ts_code": "stock_code",
            "name": "company_short_name",
            "fullname": "company_full_name",
        }
    )
    dataframe["company_full_name"] = dataframe["company_full_name"].fillna(dataframe["company_short_name"])
    dataframe["aliases"] = ""
    dataframe["pinyin_initials"] = dataframe["company_short_name"].fillna("").apply(get_pinyin_initials)
    return dataframe[EXPECTED_COLUMNS].fillna("")


def write_sqlite(dataframe: pd.DataFrame, db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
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
        conn.execute("DELETE FROM dim_stock_mapping;")
        dataframe.to_sql(TABLE_NAME, conn, if_exists="append", index=False)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build dim_stock_mapping in SQLite.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help="Path to the SQLite database file.")
    parser.add_argument("--csv", type=Path, default=SEED_PATH, help="Path to the seed CSV file.")
    parser.add_argument(
        "--source",
        choices=("seed", "tushare"),
        default="seed",
        help="Use a local seed CSV or fetch data from Tushare.",
    )
    parser.add_argument(
        "--tushare-token",
        default=os.getenv("TUSHARE_TOKEN", ""),
        help="Tushare token. Defaults to TUSHARE_TOKEN in the environment.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.source == "tushare":
        if not args.tushare_token:
            raise RuntimeError("TUSHARE_TOKEN is required when --source tushare is used.")
        dataframe = fetch_from_tushare(args.tushare_token)
    else:
        dataframe = load_seed(args.csv)

    write_sqlite(dataframe, args.db)
    print(f"Loaded {len(dataframe)} mapping rows into {args.db}")


if __name__ == "__main__":
    main()
