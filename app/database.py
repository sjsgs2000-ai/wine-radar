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
    sub_region TEXT,
    country TEXT,
    grapes TEXT,
    tasting_notes TEXT,
    aroma_tags_json TEXT,
    food_pairing TEXT,
    style_sweetness INTEGER,
    style_acidity INTEGER,
    style_body INTEGER,
    style_tannin INTEGER,
    vintage_score INTEGER,
    vintage_grade TEXT,
    vintage_note TEXT,
    drink_window TEXT,
    volume_ml INTEGER NOT NULL DEFAULT 750,
    vivino_rating REAL,
    vivino_ratings_count INTEGER,
    vivino_url TEXT,
    vivino_wine_id INTEGER,
    vivino_vintage_id INTEGER,
    vivino_price_usd REAL,
    vivino_price_krw INTEGER,
    vivino_market_country TEXT,
    vivino_price_basis TEXT,
    ws_price_usd REAL,
    ws_price_krw INTEGER,
    ws_score INTEGER,
    ws_source TEXT,
    fair_price_krw INTEGER,
    fair_price_source TEXT,
    fair_price_confidence TEXT,
    benchmark_sources_json TEXT,
    domestic_price_krw INTEGER,
    domestic_street_krw INTEGER,
    domestic_price_min_krw INTEGER,
    domestic_price_max_krw INTEGER,
    domestic_price_count INTEGER,
    dotori_wine_id INTEGER,
    domestic_price_source TEXT,
    domestic_price_url TEXT,
    domestic_updated_at TEXT,
    dotori_price_avg_krw INTEGER,
    enrich_attempts INTEGER NOT NULL DEFAULT 0,
    enrich_next_at TEXT,
    domestic_ref_min_krw INTEGER,
    domestic_ref_max_krw INTEGER,
    shop_price_usd REAL,
    shop_price_confidence TEXT,
    shop_price_note TEXT,
    rp_score INTEGER,
    js_score INTEGER,
    ws_critic_score INTEGER,
    we_score INTEGER,
    enriched_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wines_key ON wines(wine_key);
CREATE INDEX IF NOT EXISTS idx_wines_type ON wines(wine_type);
CREATE INDEX IF NOT EXISTS idx_wines_region ON wines(region);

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
    savings_vs_domestic_krw INTEGER,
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

CREATE TABLE IF NOT EXISTS domestic_price_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wine_id INTEGER NOT NULL,
    channel_name TEXT NOT NULL,
    price_krw INTEGER NOT NULL,
    vintage INTEGER,
    note TEXT,
    purchased_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(wine_id) REFERENCES wines(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_domestic_reports_wine ON domestic_price_reports(wine_id, created_at DESC);

-- Automated domestic (Korean) shelf prices matched per wine: 비노봇, 데일리샷 (comparison only)
CREATE TABLE IF NOT EXISTS domestic_market_prices (
    wine_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT,
    price_krw INTEGER NOT NULL,
    vintage INTEGER,
    url TEXT,
    store TEXT,
    matched_at TEXT NOT NULL,
    PRIMARY KEY (wine_id, source, item_id),
    FOREIGN KEY(wine_id) REFERENCES wines(id) ON DELETE CASCADE
);

-- 비노봇 public price list, synced weekly and matched locally
CREATE TABLE IF NOT EXISTS vinobot_catalog (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    eng_name TEXT,
    producer TEXT,
    price_krw INTEGER NOT NULL,
    price_updated TEXT,
    url TEXT,
    synced_at TEXT NOT NULL
);

-- Overseas (US) wine shops' public product lists, synced daily; matched as an overseas benchmark
CREATE TABLE IF NOT EXISTS overseas_shop_catalog (
    shop TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    vendor TEXT,
    vintage INTEGER,
    price_usd REAL NOT NULL,
    url TEXT,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (shop, item_id)
);

CREATE TABLE IF NOT EXISTS overseas_shop_prices (
    wine_id INTEGER NOT NULL,
    shop TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT,
    vintage INTEGER,
    price_usd REAL NOT NULL,
    url TEXT,
    matched_at TEXT NOT NULL,
    PRIMARY KEY (wine_id, shop, item_id),
    FOREIGN KEY(wine_id) REFERENCES wines(id) ON DELETE CASCADE
);

-- 도토리와인 마트·편의점 할인 행사 (monthly deals for the domestic purchase tab)
CREATE TABLE IF NOT EXISTS domestic_sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mart_id INTEGER NOT NULL,
    mart_name TEXT NOT NULL,
    dotori_wine_id INTEGER NOT NULL,
    wine_name TEXT NOT NULL,
    wine_name_eng TEXT,
    winery TEXT,
    country TEXT,
    country_code TEXT,
    region TEXT,
    grape TEXT,
    sale_price_krw INTEGER NOT NULL,
    normal_price_krw INTEGER,
    market_min_krw INTEGER,
    market_avg_krw INTEGER,
    market_max_krw INTEGER,
    sightings INTEGER,
    from_date TEXT,
    to_date TEXT,
    note TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE(mart_id, dotori_wine_id, from_date)
);

CREATE INDEX IF NOT EXISTS idx_domestic_sales_dates ON domestic_sales(to_date, from_date);

CREATE TABLE IF NOT EXISTS wishlist (
    offer_id INTEGER PRIMARY KEY,
    target_krw INTEGER,
    memo TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(offer_id) REFERENCES offers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER,
    store_code TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'normal',
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    old_price_krw INTEGER,
    new_price_krw INTEGER,
    price_diff_krw INTEGER,
    price_diff_pct REAL,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY(offer_id) REFERENCES offers(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_unread ON alerts(is_read, created_at DESC);

CREATE TABLE IF NOT EXISTS alert_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 1,
    notify_price_drop INTEGER NOT NULL DEFAULT 1,
    notify_instant_drop INTEGER NOT NULL DEFAULT 1,
    notify_restock INTEGER NOT NULL DEFAULT 1,
    notify_target_hit INTEGER NOT NULL DEFAULT 1,
    min_drop_pct REAL NOT NULL DEFAULT 3.0,
    min_drop_krw INTEGER NOT NULL DEFAULT 10000,
    min_new_drop_score REAL NOT NULL DEFAULT 68.0,
    instant_stores_json TEXT,
    telegram_bot_token TEXT,
    telegram_chat_id TEXT,
    discord_webhook_url TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_offers_last_seen ON offers(store_code, last_seen_at);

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

CREATE TABLE IF NOT EXISTS vivino_wine_vintages (
    vivino_wine_id INTEGER NOT NULL,
    vintage_year INTEGER NOT NULL,
    vivino_vintage_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (vivino_wine_id, vintage_year)
);

CREATE INDEX IF NOT EXISTS idx_vivino_vintages_vid ON vivino_wine_vintages(vivino_vintage_id);
"""

WINE_MIGRATION_COLUMNS = [
    ("vivino_wine_id", "INTEGER"),
    ("vivino_vintage_id", "INTEGER"),
    ("vivino_market_country", "TEXT"),
    ("fair_price_krw", "INTEGER"),
    ("fair_price_source", "TEXT"),
    ("fair_price_confidence", "TEXT"),
    ("benchmark_sources_json", "TEXT"),
    ("sub_region", "TEXT"),
    ("grapes", "TEXT"),
    ("tasting_notes", "TEXT"),
    ("aroma_tags_json", "TEXT"),
    ("food_pairing", "TEXT"),
    ("style_sweetness", "INTEGER"),
    ("style_acidity", "INTEGER"),
    ("style_body", "INTEGER"),
    ("style_tannin", "INTEGER"),
    ("vintage_score", "INTEGER"),
    ("vintage_grade", "TEXT"),
    ("vintage_note", "TEXT"),
    ("drink_window", "TEXT"),
    ("domestic_price_krw", "INTEGER"),
    ("domestic_street_krw", "INTEGER"),
    ("domestic_price_min_krw", "INTEGER"),
    ("domestic_price_max_krw", "INTEGER"),
    ("domestic_price_count", "INTEGER"),
    ("dotori_wine_id", "INTEGER"),
    ("vivino_price_basis", "TEXT"),
    ("domestic_price_source", "TEXT"),
    ("domestic_price_url", "TEXT"),
    ("domestic_updated_at", "TEXT"),
    ("dotori_price_avg_krw", "INTEGER"),
    ("enrich_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("enrich_next_at", "TEXT"),
    ("domestic_ref_min_krw", "INTEGER"),
    ("domestic_ref_max_krw", "INTEGER"),
    ("shop_price_usd", "REAL"),
    ("shop_price_confidence", "TEXT"),
    ("shop_price_note", "TEXT"),
]

OFFER_MIGRATION_COLUMNS = [
    ("savings_vs_domestic_krw", "INTEGER"),
]


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or DATABASE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.executescript(SCHEMA_SQL)
        # Apply additive migrations for existing DB files
        existing_wine_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(wines)").fetchall()
        }
        for col_name, col_type in WINE_MIGRATION_COLUMNS:
            if col_name not in existing_wine_cols:
                conn.execute(f"ALTER TABLE wines ADD COLUMN {col_name} {col_type}")

        existing_offer_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(offers)").fetchall()
        }
        for col_name, col_type in OFFER_MIGRATION_COLUMNS:
            if col_name not in existing_offer_cols:
                conn.execute(f"ALTER TABLE offers ADD COLUMN {col_name} {col_type}")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_wines_sub_region ON wines(sub_region)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_wines_country ON wines(country)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_wines_vivino_wid ON wines(vivino_wine_id)")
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
