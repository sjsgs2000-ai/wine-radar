"""SQLite database connection management, schema initialization, and migrations."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import DATABASE_PATH


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS fx_rates (
    currency TEXT PRIMARY KEY,
    krw_per_unit REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'open.er-api.com',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wine_key TEXT NOT NULL UNIQUE,
    canonical_name TEXT NOT NULL,
    english_name TEXT,
    korean_name TEXT,
    producer TEXT,
    vintage INTEGER,
    is_nv INTEGER NOT NULL DEFAULT 0,
    wine_type TEXT NOT NULL DEFAULT 'Unknown',
    region TEXT,
    country TEXT,
    volume_ml INTEGER NOT NULL DEFAULT 750,
    vivino_rating REAL,
    vivino_ratings_count INTEGER,
    vivino_url TEXT,
    vivino_price_usd REAL,
    vivino_price_krw INTEGER,
    vivino_market_country TEXT,
    ws_price_usd REAL,
    ws_price_krw INTEGER,
    ws_score INTEGER,
    ws_source TEXT,
    fair_price_krw INTEGER,
    fair_price_source TEXT,
    fair_price_confidence TEXT,
    benchmark_sources_json TEXT,
    rp_score INTEGER,
    js_score INTEGER,
    ws_critic_score INTEGER,
    we_score INTEGER,
    enriched_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wines_key ON wines(wine_key);
CREATE INDEX IF NOT EXISTS idx_wines_type ON wines(wine_type);

CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_code TEXT NOT NULL,
    external_id TEXT NOT NULL,
    wine_id INTEGER NOT NULL,
    raw_title TEXT NOT NULL,
    url TEXT NOT NULL,
    image_url TEXT,
    currency TEXT NOT NULL,
    list_price_fx REAL NOT NULL,
    regular_price_fx REAL,
    discount_pct REAL DEFAULT 0.0,
    in_stock INTEGER NOT NULL DEFAULT 1,
    is_group_buy INTEGER NOT NULL DEFAULT 0,
    is_label_damaged INTEGER NOT NULL DEFAULT 0,
    is_flash_sale INTEGER NOT NULL DEFAULT 0,
    pricing_mode TEXT NOT NULL DEFAULT 'ddp',
    landed_krw INTEGER NOT NULL,
    product_krw INTEGER NOT NULL DEFAULT 0,
    tax_krw INTEGER NOT NULL DEFAULT 0,
    shipping_krw INTEGER NOT NULL DEFAULT 0,
    card_fee_krw INTEGER NOT NULL DEFAULT 0,
    tax_breakdown_json TEXT,
    benchmark_krw INTEGER,
    benchmark_source TEXT,
    ws_ratio REAL,
    savings_vs_import_krw INTEGER,
    buy_score REAL NOT NULL DEFAULT 0.0,
    buy_grade TEXT NOT NULL DEFAULT 'C',
    score_breakdown_json TEXT,
    recommendation_reason TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE(store_code, external_id),
    FOREIGN KEY(wine_id) REFERENCES wines(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_offers_store ON offers(store_code);
CREATE INDEX IF NOT EXISTS idx_offers_wine ON offers(wine_id);
CREATE INDEX IF NOT EXISTS idx_offers_score ON offers(buy_score DESC);
CREATE INDEX IF NOT EXISTS idx_offers_landed ON offers(landed_krw);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER NOT NULL,
    snapshot_date TEXT NOT NULL,
    list_price_fx REAL NOT NULL,
    landed_krw INTEGER NOT NULL,
    in_stock INTEGER NOT NULL DEFAULT 1,
    buy_score REAL NOT NULL DEFAULT 0.0,
    captured_at TEXT NOT NULL,
    UNIQUE(offer_id, snapshot_date),
    FOREIGN KEY(offer_id) REFERENCES offers(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_snapshots_offer ON price_snapshots(offer_id, snapshot_date);

CREATE TABLE IF NOT EXISTS wishlist (
    offer_id INTEGER PRIMARY KEY,
    target_krw INTEGER,
    memo TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(offer_id) REFERENCES offers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS collection_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trigger_type TEXT NOT NULL DEFAULT 'manual',
    stores_json TEXT,
    items_collected INTEGER NOT NULL DEFAULT 0,
    items_enriched INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);
"""

WINE_MIGRATION_COLUMNS = [
    ("vivino_market_country", "TEXT"),
    ("fair_price_krw", "INTEGER"),
    ("fair_price_source", "TEXT"),
    ("fair_price_confidence", "TEXT"),
    ("benchmark_sources_json", "TEXT"),
]


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or DATABASE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.executescript(SCHEMA_SQL)
        # Apply additive migrations for existing DB files
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(wines)").fetchall()
        }
        for col_name, col_type in WINE_MIGRATION_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE wines ADD COLUMN {col_name} {col_type}")
        conn.commit()
    finally:
        conn.close()
    return path


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    path = db_path or DATABASE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
