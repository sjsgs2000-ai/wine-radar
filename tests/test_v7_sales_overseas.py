"""국내와인구매 tab (도토리와인 promotions) and the overseas-server Vivino price sync."""
from datetime import date, timedelta

from app.database import get_conn, init_db
from app.services.domestic_sales import list_domestic_sales, parse_sale_item, score_sale, store_domestic_sales
from app.services.enrichment import EnrichmentData
from app.services.overseas_sync import export_overseas, import_overseas
from app.services.pipeline import apply_enrichment

RAW_SALE = {
    "wine_name": "또깟 데 라라 엠포르다",
    "wine_name_eng": "Tocat de l'Ala",
    "mart_name": "코스트코",
    "mart_id": 1,
    "wine_id": 777,
    "sale_price": 15990,
    "normal_price": 24990,
    "price_min": 15990,
    "price_avg": 20490,
    "price_max": 24990,
    "from_date": "2026.12.06",
    "to_date": "2099.12.26",
    "country_kor": "스페인",
    "product_cnt": 12,
}


def _db(tmp_path):
    path = tmp_path / "t.db"
    init_db(path)
    return path


def test_parse_sale_item():
    row = parse_sale_item(RAW_SALE)
    assert row["dotori_wine_id"] == 777 and row["sale_price_krw"] == 15990
    assert row["from_date"] == "2026-12-06" and row["to_date"] == "2099-12-26"
    assert parse_sale_item({**RAW_SALE, "sale_price": 0}) is None
    assert parse_sale_item({**RAW_SALE, "wine_id": None}) is None


def test_score_rewards_discount_and_low_price():
    big, reasons = score_sale(sale=15990, normal=24990, market_avg=20490, market_min=15990, vivino_rating=4.1, direct_import_krw=None)
    small, _ = score_sale(sale=24000, normal=24990, market_avg=20490, market_min=15990, vivino_rating=None, direct_import_krw=None)
    assert big > small
    assert any("최저" in r for r in reasons)
    # direct import much cheaper → said so
    _, r2 = score_sale(sale=50000, normal=55000, market_avg=None, market_min=None, vivino_rating=None, direct_import_krw=30000)
    assert any("직구가 더 저렴" in r for r in r2)


def test_store_and_list_with_direct_import_match(tmp_path):
    path = _db(tmp_path)
    with get_conn(path) as conn:
        store_domestic_sales(conn, [parse_sale_item(RAW_SALE)])
        # same Dotori wine sold by a direct-import store
        conn.execute(
            "INSERT INTO wines (wine_key, canonical_name, dotori_wine_id, vivino_rating, updated_at) VALUES ('k', 'x', 777, 4.2, 'now')"
        )
        wid = conn.execute("SELECT id FROM wines WHERE wine_key='k'").fetchone()[0]
        conn.execute(
            "INSERT INTO offers (store_code, external_id, wine_id, raw_title, url, currency, list_price_fx, landed_krw, first_seen_at, last_seen_at)"
            " VALUES ('wcellar', 'e1', ?, 't', 'u', 'EUR', 10, 14000, 'now', 'now')",
            (wid,),
        )
        res = list_domestic_sales(conn)
        # an expired promotion is hidden from the current list
        old = {**parse_sale_item(RAW_SALE), "dotori_wine_id": 778, "to_date": (date.today() - timedelta(days=3)).isoformat()}
        store_domestic_sales(conn, [old])
        assert list_domestic_sales(conn)["total"] == 1
    item = res["items"][0]
    assert item["vivino_rating"] == 4.2 and item["direct_import_krw"] == 14000
    assert item["discount_pct"] == 36.0
    assert res["marts"] == [{"name": "코스트코", "count": 1}]


def test_overseas_round_trip_fills_only_missing_prices(tmp_path):
    server = init_db(tmp_path / "server.db")
    local = init_db(tmp_path / "local.db")
    with get_conn(server) as conn:
        conn.execute(
            "INSERT INTO wines (wine_key, canonical_name, vivino_price_usd, vivino_market_country, fair_price_krw, vivino_rating, updated_at)"
            " VALUES ('a', 'A', 50.0, 'US', 60000, 4.1, 'now'), ('b', 'B', 99.0, 'KR', NULL, 3.9, 'now')"
        )
        payload = export_overseas(conn)
    assert payload["wines"]["a"]["vivino_price_usd"] == 50.0
    assert "vivino_price_usd" not in payload["wines"]["b"]  # Korean price is not exported

    with get_conn(local) as conn:
        conn.execute(
            "INSERT INTO wines (wine_key, canonical_name, vivino_price_usd, vivino_market_country, updated_at)"
            " VALUES ('a', 'A', 120.0, 'KR', 'now'), ('b', 'B', NULL, NULL, 'now')"
        )
        res = import_overseas(conn, payload)
        a = conn.execute("SELECT * FROM wines WHERE wine_key='a'").fetchone()
        b = conn.execute("SELECT * FROM wines WHERE wine_key='b'").fetchone()
    assert res == {"matched": 2, "priced": 1}
    assert a["vivino_price_usd"] == 50.0 and a["vivino_market_country"] == "US" and a["fair_price_krw"] == 60000
    assert b["vivino_price_usd"] is None and b["vivino_rating"] == 3.9


def test_korean_market_lookup_keeps_imported_overseas_price(tmp_path):
    path = _db(tmp_path)
    with get_conn(path) as conn:
        conn.execute(
            "INSERT INTO wines (wine_key, canonical_name, vivino_price_usd, vivino_market_country, fair_price_krw, updated_at)"
            " VALUES ('a', 'A', 50.0, 'US', 60000, 'now')"
        )
        wid = conn.execute("SELECT id FROM wines").fetchone()[0]
        apply_enrichment(conn, wid, EnrichmentData(vivino_price_usd=130.0, vivino_market_country="KR", vivino_rating=4.0), 1400.0)
        row = conn.execute("SELECT * FROM wines").fetchone()
    assert row["vivino_price_usd"] == 50.0 and row["vivino_market_country"] == "US"
    assert row["vivino_rating"] == 4.0
