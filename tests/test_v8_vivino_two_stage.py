"""Unit and integration tests for Option A two-stage Vivino overseas median pipeline."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from app import database as db_mod
from app.services import enrichment as enr_mod
from app.services import pipeline as pip_mod
from app.services.enrichment import (
    EnrichmentData,
    ReferenceQuote,
    extract_vivino_wine_id,
    parse_vivino_prices_response,
    parse_vivino_wine_page,
    reset_vivino_state,
    select_api_median_price,
    vivino_paused,
)
from app.services.overseas_sync import download_overseas, export_overseas, import_overseas


@pytest.fixture(autouse=True)
def _clean_vivino_globals(monkeypatch):
    reset_vivino_state()
    monkeypatch.setattr(enr_mod, "VIVINO_MIN_INTERVAL", 0.0)
    yield
    reset_vivino_state()


def _init_temp_db(tmp_path, monkeypatch):
    db_path = tmp_path / "v8_test.db"
    monkeypatch.setattr(db_mod, "DATABASE_PATH", db_path)
    db_mod.init_db(db_path)
    return db_path


def _insert_wine_with_offer(
    conn,
    *,
    wine_key: str,
    canonical_name: str,
    english_name: str | None = None,
    producer: str | None = None,
    country: str | None = "France",
    vintage: int | None = 2018,
    is_nv: int = 0,
    wine_type: str = "White",
    store_code: str = "directwine",
    ext_id: str | None = None,
    landed_krw: int = 120000,
    list_price_fx: float = 80.0,
    currency: str = "USD",
    vivino_url: str | None = None,
    vivino_wine_id: int | None = None,
    vivino_vintage_id: int | None = None,
    vivino_price_usd: float | None = None,
    vivino_market_country: str | None = None,
    fair_price_krw: int | None = None,
    fair_price_source: str | None = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO wines (
            wine_key, canonical_name, english_name, producer, country,
            vintage, is_nv, wine_type, vivino_url, vivino_wine_id, vivino_vintage_id,
            vivino_price_usd, vivino_market_country, fair_price_krw, fair_price_source,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            wine_key,
            canonical_name,
            english_name or canonical_name,
            producer,
            country,
            vintage,
            is_nv,
            wine_type,
            vivino_url,
            vivino_wine_id,
            vivino_vintage_id,
            vivino_price_usd,
            vivino_market_country,
            fair_price_krw,
            fair_price_source,
            now,
        ),
    )
    wid = conn.execute("SELECT id FROM wines WHERE wine_key = ?", (wine_key,)).fetchone()["id"]
    eid = ext_id or f"ext-{wine_key}"
    conn.execute(
        """
        INSERT INTO offers (
            store_code, external_id, wine_id, raw_title, url,
            currency, list_price_fx, landed_krw, pricing_mode,
            in_stock, first_seen_at, last_seen_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ddp', 1, ?, ?)
        """,
        (
            store_code,
            eid,
            wid,
            english_name or canonical_name,
            f"https://example.com/{eid}",
            currency,
            list_price_fx,
            landed_krw,
            now,
            now,
        ),
    )
    return int(wid)


# ---------------------------------------------------------------------------
# Stage 1 & 2 pure parsing tests
# ---------------------------------------------------------------------------


def test_extract_vivino_wine_id():
    assert extract_vivino_wine_id("https://www.vivino.com/US/en/chateau-margaux/w/12345?year=2018") == 12345
    assert extract_vivino_wine_id("https://www.vivino.com/w/98765") == 98765
    assert extract_vivino_wine_id("/some-slug/w/555") == 555
    assert extract_vivino_wine_id("https://www.vivino.com/search/wines?q=margaux") is None
    assert extract_vivino_wine_id(None) is None


def test_vivino_group_key_allows_famous_single_chateaux_and_blocks_generic():
    assert pip_mod._vivino_group_key("Château Margaux 2018") == "chateau margaux"
    assert pip_mod._vivino_group_key("Petrus 2016") == "petrus"
    assert pip_mod._vivino_group_key("Sassicaia 2019") == "sassicaia"
    assert pip_mod._vivino_group_key("Domaine Test Meursault 2018") == "domaine test meursault"
    assert pip_mod._vivino_group_key("Bordeaux 2018") is None
    assert pip_mod._vivino_group_key("Domaine Faiveley 2018") is None
    assert pip_mod._vivino_group_key("QA -1") is None


def test_parse_vivino_wine_page_handles_semicolons_in_json():
    html_body = """
    <html><body><script>
    window.__PRELOADED_STATE__ = window.__PRELOADED_STATE__ || {};
    window.__PRELOADED_STATE__.winePageInformation = {
      "vintage": {
        "id": 90018,
        "year": 2018,
        "image": {"location": "//images.vivino.com/thumbs/abc_pb_600x600.png"}
      },
      "wine": {
        "id": 7777,
        "seo_name": "domaine-test-meursault",
        "note": "Rich citrus; chalky minerality; long finish;",
        "winery": {"name": "Domaine Test; Côte de Beaune"},
        "region": {"name": "Meursault", "country": {"name": "France"}},
        "style": {"grapes": [{"name": "Chardonnay"}]},
        "statistics": {"wine_ratings_average": 4.35, "wine_ratings_count": 1240},
        "vintages": [
          {"id": 90018, "year": 2018},
          {"id": 90019, "year": 2019},
          {"id": 90000, "year": null}
        ]
      }
    };
    window.__OTHER__ = "after";
    </script></body></html>
    """
    parsed = parse_vivino_wine_page(html_body, 7777)
    assert parsed is not None
    assert parsed["vivino_wine_id"] == 7777
    assert parsed["vintages"] == {2018: 90018, 2019: 90019, 0: 90000}
    assert parsed["vivino_url"] == "https://www.vivino.com/domaine-test-meursault/w/7777"
    assert parsed["vivino_rating"] == 4.35
    assert parsed["vivino_ratings_count"] == 1240
    assert parsed["producer"] == "Domaine Test; Côte de Beaune"
    assert parsed["country"] == "France"
    assert parsed["region"] == "Meursault"
    assert parsed["grapes"] == "Chardonnay"
    assert parsed["image_url"] == "https://images.vivino.com/thumbs/abc_pb_600x600.png"


def test_parse_vivino_prices_response_us_eur_and_kr_rejection():
    fx = {"USD": 1380.0, "EUR": 1500.0}

    # US market with official median and merchant fallback
    us_payload = {
        "prices": {
            "market": {"country": "us", "currency": {"code": "USD"}},
            "vintages": {
                "90018": {
                    "vintage": {"id": 90018, "year": 2018},
                    "median": {"amount": 95.5, "type": "market"},
                    "price": {"amount": 110.0, "amount_in_usd": 110.0, "currency": {"code": "USD"}},
                },
                "90019": {
                    "vintage": {"id": 90019, "year": 2019},
                    "median": None,
                    "price": {
                        "amount": 300.0,
                        "unit_amount": 300.0,
                        "currency": {"code": "USD"},
                        "bottle_type": {"volume_ml": 1500},
                    },
                },
            },
        }
    }
    res_us, mc_us = parse_vivino_prices_response(us_payload, fx)
    assert mc_us == "US"
    assert res_us[90018] == {"vintage_id": 90018, "year": 2018, "median_usd": 95.5, "price_usd": 110.0}
    assert res_us[90019]["median_usd"] is None
    assert res_us[90019]["price_usd"] == 150.0  # magnum scaled to 750ml

    # EUR market converted cleanly to USD
    eu_payload = {
        "prices": {
            "market": {"country": "fr", "currency": {"code": "EUR"}},
            "vintages": {
                "8001": {
                    "vintage": {"id": 8001, "year": 2020},
                    "median": {"amount": 100.0, "type": "market"},
                    "price": None,
                }
            },
        }
    }
    res_eu, mc_eu = parse_vivino_prices_response(eu_payload, fx)
    assert mc_eu == "FR"
    assert res_eu[8001]["median_usd"] == round(100.0 * 1500.0 / 1380.0, 2)

    # Korean market rejected strictly
    kr_payload = {
        "prices": {
            "market": {"country": "kr", "currency": {"code": "KRW"}},
            "vintages": {"8001": {"vintage": {"id": 8001, "year": 2020}, "median": {"amount": 250000}}},
        }
    }
    res_kr, mc_kr = parse_vivino_prices_response(kr_payload, fx)
    assert mc_kr == "KR"
    assert res_kr == {}


def test_select_api_median_price_preference_and_fallbacks():
    # Exact vintage median wins over merchant price and neighbor medians
    usd, basis, conf, src = select_api_median_price(
        [
            (2017, 80.0, 90.0),
            (2018, 95.0, 120.0),
            (2019, 105.0, 130.0),
        ],
        target_vintage=2018,
    )
    assert usd == 95.0
    assert "2018" in basis
    assert conf == "high"
    assert src == "vivino_api_median"

    # Without the exact vintage median, a neighbour median is only a LOW-confidence
    # estimate explicitly labelled as such — never a "vivino_api_median" for this vintage.
    usd2, basis2, conf2, src2 = select_api_median_price(
        [
            (2016, 85.0, None),
            (2017, 90.0, None),
            (2018, None, 135.0),
            (2019, 95.0, None),
        ],
        target_vintage=2018,
    )
    assert usd2 == 90.0
    assert conf2 == "low"
    assert src2 == "vivino_api_neighbor_estimate"
    assert "추정" in basis2 and "2018" in basis2

    # Merchant price fallback when no median exists and tiny (<$5) junk ignored
    usd3, _, _, src3 = select_api_median_price(
        [(2018, 1.5, 64.0)],
        target_vintage=2018,
    )
    assert usd3 == 64.0
    assert src3 == "vivino_api_price"


# ---------------------------------------------------------------------------
# Two-stage sync pipeline integration
# ---------------------------------------------------------------------------


def test_run_vivino_two_stage_sync_end_to_end(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch)
    monkeypatch.setattr(pip_mod, "get_cached_fx_rates", lambda: {"USD": 1400.0, "EUR": 1520.0})

    with db_mod.get_conn(db_path) as conn:
        # 1) DirectWine 2018 wine (no vivino_wine_id yet -> Stage 1a harvest)
        w1 = _insert_wine_with_offer(
            conn,
            wine_key="domaine-test-meursault-2018",
            canonical_name="Domaine Test Meursault 2018",
            english_name="Domaine Test Meursault 2018",
            producer="Domaine Test",
            vintage=2018,
            landed_krw=200000,
        )
        # 2) Sibling 2019 vintage of same wine -> should inherit vivino_wine_id=111 via _propagate_vivino_wine_ids
        w2 = _insert_wine_with_offer(
            conn,
            wine_key="domaine-test-meursault-2019",
            canonical_name="Domaine Test Meursault 2019",
            english_name="Domaine Test Meursault 2019",
            producer="Domaine Test",
            vintage=2019,
            store_code="wcellar",
            landed_krw=190000,
        )
        # 3) Different cuvée ("Les Charmes") -> must NOT inherit 111
        w3 = _insert_wine_with_offer(
            conn,
            wine_key="domaine-test-meursault-les-charmes-2019",
            canonical_name="Domaine Test Meursault Les Charmes 2019",
            english_name="Domaine Test Meursault Les Charmes 2019",
            producer="Domaine Test",
            vintage=2019,
            store_code="wcellar",
            landed_krw=185000,
        )
        # 4 & 5) Two vintages of an unmatched wine sharing clean search query "chateau alpha"
        w4 = _insert_wine_with_offer(
            conn,
            wine_key="chateau-alpha-2017",
            canonical_name="Chateau Alpha 2017",
            english_name="Chateau Alpha 2017",
            vintage=2017,
            store_code="townwine",
            landed_krw=160000,
        )
        w5 = _insert_wine_with_offer(
            conn,
            wine_key="chateau-alpha-2018",
            canonical_name="Chateau Alpha 2018",
            english_name="Chateau Alpha 2018",
            vintage=2018,
            store_code="townwine",
            landed_krw=155000,
        )

    calls = {"store": [], "wine_pages": [], "batch_vids": [], "searches": []}

    async def fake_extract_store(client, store_code, url):
        calls["store"].append((store_code, url))
        return EnrichmentData(
            vivino_url="https://www.vivino.com/domaine-test-meursault/w/111",
            vivino_wine_id=111,
            vivino_rating=4.3,
        )

    async def fake_wine_vintages(client, wine_id):
        calls["wine_pages"].append(wine_id)
        if wine_id == 111:
            return {
                "vivino_wine_id": 111,
                "vintages": {2018: 111018, 2019: 111019},
                "vivino_url": "https://www.vivino.com/domaine-test-meursault/w/111",
                "vivino_rating": 4.3,
                "vivino_ratings_count": 500,
                "producer": "Domaine Test",
            }
        return None

    async def fake_batch_prices(client, vintage_ids, fx_rates):
        calls["batch_vids"].append(list(vintage_ids))
        price_table = {
            111018: {"vintage_id": 111018, "year": 2018, "median_usd": 100.0, "price_usd": 115.0},
            111019: {"vintage_id": 111019, "year": 2019, "median_usd": 90.0, "price_usd": 105.0},
            333017: {"vintage_id": 333017, "year": 2017, "median_usd": 75.0, "price_usd": 82.0},
            333018: {"vintage_id": 333018, "year": 2018, "median_usd": 80.0, "price_usd": 88.0},
        }
        return ({vid: price_table[vid] for vid in vintage_ids if vid in price_table}, "US")

    async def fake_search_enrich(client, name, vintage, country, fx_rates, producer=None):
        calls["searches"].append(name)
        if "Les Charmes" in name:
            return EnrichmentData(), None
        # Matched Chateau Alpha -> returns wine_id 333 with multiple vintage IDs
        return (
            EnrichmentData(
                vivino_wine_id=333,
                vivino_vintage_id=333017,
                vivino_vintages={2017: 333017, 2018: 333018},
                vivino_url="https://www.vivino.com/chateau-alpha/w/333",
                vivino_rating=4.1,
                vivino_ratings_count=320,
                vivino_market_country="US",
                vivino_price_usd=75.0,
            ),
            ReferenceQuote("vivino_median", "비비노 US", "US", "USD", 75.0, 105000, "median", "Chateau Alpha 2017"),
        )

    monkeypatch.setattr(pip_mod, "extract_store_page_metadata", fake_extract_store)
    monkeypatch.setattr(pip_mod, "fetch_vivino_wine_vintages", fake_wine_vintages)
    monkeypatch.setattr(pip_mod, "fetch_vivino_batch_prices", fake_batch_prices)
    monkeypatch.setattr(pip_mod, "fetch_vivino_enrichment", fake_search_enrich)

    stats = asyncio.run(
        pip_mod.run_vivino_two_stage_sync(
            harvest_store_limit=10, wine_page_limit=10, search_limit=10, price_batches=5
        )
    )

    assert stats["status"] == "ok"
    assert stats["harvested_directwine"] == 1
    assert stats["propagated_ids"] >= 1
    assert stats["wine_pages_fetched"] == 1
    assert calls["wine_pages"] == [111]  # fetched /w/111 only once for both 2018 and 2019
    # Les Charmes + 1 deduplicated query for Chateau Alpha (2017 & 2018) -> 2 searches total
    assert stats["searches_run"] == 2
    assert stats["search_matched"] == 1

    with db_mod.get_conn(db_path) as conn:
        rows = {
            r["id"]: dict(r)
            for r in conn.execute(
                "SELECT id, vivino_wine_id, vivino_vintage_id, vivino_price_usd, fair_price_krw, fair_price_source "
                "FROM wines"
            ).fetchall()
        }
        assert rows[w1]["vivino_wine_id"] == 111
        assert rows[w1]["vivino_vintage_id"] == 111018
        assert rows[w1]["vivino_price_usd"] == 100.0
        assert rows[w1]["fair_price_krw"] == 140000  # pure ×1.0 (100 * 1400)
        assert rows[w1]["fair_price_source"] == "vivino_api_median"

        # Sibling w2 inherited 111 -> linked to 111019 -> priced in batch
        assert rows[w2]["vivino_wine_id"] == 111
        assert rows[w2]["vivino_vintage_id"] == 111019
        assert rows[w2]["vivino_price_usd"] == 90.0
        assert rows[w2]["fair_price_krw"] == 126000
        assert rows[w2]["fair_price_source"] == "vivino_api_median"

        # Distinct cuvée Les Charmes did NOT inherit Meursault's wine_id
        assert rows[w3]["vivino_wine_id"] is None

        # Sibling Chateau Alpha vintages shared search discovery & got Stage 2 API medians
        assert rows[w4]["vivino_wine_id"] == 333
        assert rows[w4]["vivino_vintage_id"] == 333017
        assert rows[w4]["vivino_price_usd"] == 75.0
        assert rows[w5]["vivino_wine_id"] == 333
        assert rows[w5]["vivino_vintage_id"] == 333018
        assert rows[w5]["vivino_price_usd"] == 80.0
        assert rows[w5]["fair_price_krw"] == 112000
        assert rows[w5]["fair_price_source"] == "vivino_api_median"


def test_run_vivino_two_stage_sync_stops_immediately_on_pause(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch)
    with db_mod.get_conn(db_path) as conn:
        _insert_wine_with_offer(
            conn,
            wine_key="paused-wine-a",
            canonical_name="Paused Wine A 2018",
            vivino_wine_id=501,
            landed_krw=200000,
        )
        _insert_wine_with_offer(
            conn,
            wine_key="paused-wine-b",
            canonical_name="Paused Wine B 2019",
            vivino_wine_id=502,
            landed_krw=150000,
        )

    hit_wids = []

    async def paused_fetch_vintages(client, wid):
        hit_wids.append(wid)
        enr_mod.VIVINO_STATS["http_403"] += 1
        enr_mod._pause_vivino()
        return None

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("Should not run searches once Vivino is paused")

    monkeypatch.setattr(pip_mod, "fetch_vivino_wine_vintages", paused_fetch_vintages)
    monkeypatch.setattr(pip_mod, "fetch_vivino_enrichment", fail_if_called)

    stats = asyncio.run(
        pip_mod.run_vivino_two_stage_sync(
            harvest_store_limit=0, wine_page_limit=10, search_limit=5, price_batches=5
        )
    )
    assert stats["status"] == "paused"
    assert stats["paused"] is True
    assert vivino_paused() is True
    assert hit_wids == [501]  # stopped right after first 403 without hitting 502 or search
    assert stats["searches_run"] == 0


# ---------------------------------------------------------------------------
# overseas_sync v2 + rescore_all_offers pure ×1.0 upgrade
# ---------------------------------------------------------------------------


def test_overseas_sync_v2_roundtrip_and_mark_enriched(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch)
    with db_mod.get_conn(db_path) as conn:
        # Local wine A: URL-only (no price yet) — must stay eligible for Stage 2 when mark_enriched=True
        _insert_wine_with_offer(
            conn,
            wine_key="url-only-wine-2020",
            canonical_name="URL Only Wine 2020",
            vintage=2020,
            vivino_url="https://www.vivino.com/w/888",
            vivino_wine_id=888,
            vivino_vintage_id=88820,
        )
        # Local wine B: priced via API median
        _insert_wine_with_offer(
            conn,
            wine_key="priced-wine-2019",
            canonical_name="Priced Wine 2019",
            vintage=2019,
            vivino_url="https://www.vivino.com/w/999",
            vivino_wine_id=999,
            vivino_vintage_id=99919,
            vivino_price_usd=120.0,
            vivino_market_country="US",
            fair_price_krw=165600,
            fair_price_source="vivino_api_median",
        )
        conn.execute("UPDATE wines SET vivino_ratings_count = 420 WHERE wine_key = 'priced-wine-2019'")
        conn.execute(
            "INSERT INTO vivino_wine_vintages (vivino_wine_id, vintage_year, vivino_vintage_id, updated_at) "
            "VALUES (888, 2020, 88820, '2026-12-01'), (999, 2019, 99919, '2026-12-01')"
        )
        payload = export_overseas(conn)

    assert payload["format"] == 2
    assert payload["wine_ids_count"] == 2
    assert "888" in payload["wine_vintages"]
    assert payload["wine_vintages"]["999"]["2019"] == 99919

    # Import into a fresh DB
    db2_path = tmp_path / "v8_target.db"
    monkeypatch.setattr(db_mod, "DATABASE_PATH", db2_path)
    db_mod.init_db(db2_path)
    with db_mod.get_conn(db2_path) as conn2:
        _insert_wine_with_offer(
            conn2,
            wine_key="url-only-wine-2020",
            canonical_name="URL Only Wine 2020",
            vintage=2020,
        )
        _insert_wine_with_offer(
            conn2,
            wine_key="priced-wine-2019",
            canonical_name="Priced Wine 2019",
            vintage=2019,
            vivino_price_usd=99.0,
            vivino_market_country="US",
            fair_price_source="vivino_median",  # older non-api_median should be upgraded
        )
        res = import_overseas(conn2, payload, mark_enriched=True)
        assert res["matched"] == 2
        assert res["priced"] == 1

        r_a = conn2.execute(
            "SELECT vivino_wine_id, vivino_vintage_id, vivino_price_usd, enriched_at "
            "FROM wines WHERE wine_key = 'url-only-wine-2020'"
        ).fetchone()
        assert r_a["vivino_wine_id"] == 888
        assert r_a["vivino_vintage_id"] == 88820
        assert r_a["vivino_price_usd"] is None
        assert r_a["enriched_at"] is None  # kept un-enriched so Stage 2 prices it

        r_b = conn2.execute(
            "SELECT vivino_price_usd, fair_price_source, vivino_ratings_count, enriched_at "
            "FROM wines WHERE wine_key = 'priced-wine-2019'"
        ).fetchone()
        assert r_b["vivino_price_usd"] == 120.0
        assert r_b["fair_price_source"] == "vivino_api_median"
        assert r_b["vivino_ratings_count"] == 420
        assert r_b["enriched_at"] is not None

        vcache = conn2.execute(
            "SELECT vivino_vintage_id FROM vivino_wine_vintages WHERE vivino_wine_id = 888 AND vintage_year = 2020"
        ).fetchone()
        assert vcache is not None and vcache["vivino_vintage_id"] == 88820


def test_download_overseas_accepts_format_v1_and_v2(monkeypatch):
    class _Resp:
        def __init__(self, body):
            self.status_code = 200
            self._body = body

        def json(self):
            return self._body

    def _make_client_cls(body):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url):
                return _Resp(body)

        return _Client

    monkeypatch.setattr(
        "app.services.overseas_sync.httpx.AsyncClient",
        _make_client_cls({"format": 2, "wines": {"a": {}}}),
    )
    assert asyncio.run(download_overseas("https://example.com/v2.json"))["format"] == 2

    monkeypatch.setattr(
        "app.services.overseas_sync.httpx.AsyncClient",
        _make_client_cls({"format": 1, "wines": {"a": {}}}),
    )
    assert asyncio.run(download_overseas("https://example.com/v1.json"))["format"] == 1


def test_rescore_recomputes_legacy_082_benchmark_to_pure_median_and_rejects_kr(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch)
    with db_mod.get_conn(db_path) as conn:
        # Row 1: legacy US wine with fair_price_krw saved at 0.82 * 100 * 1400 = 114,800
        wid_us = _insert_wine_with_offer(
            conn,
            wine_key="legacy-us-2018",
            canonical_name="Legacy US Benchmark Wine 2018",
            country="France",
            vivino_price_usd=100.0,
            vivino_market_country="US",
            fair_price_krw=114800,
            fair_price_source="vivino_adjusted",
            landed_krw=110000,
        )
        # Row 2: poisoned KR domestic price must NOT be used as benchmark
        wid_kr = _insert_wine_with_offer(
            conn,
            wine_key="kr-market-wine-2018",
            canonical_name="KR Market Wine 2018",
            country="France",
            vivino_price_usd=180.0,
            vivino_market_country="KR",
            fair_price_krw=252000,
            fair_price_source="vivino_adjusted",
            landed_krw=130000,
        )

    pip_mod.rescore_all_offers(fx_rates={"USD": 1400.0}, record_snapshot=False)

    with db_mod.get_conn(db_path) as conn:
        o_us = conn.execute(
            "SELECT benchmark_krw, benchmark_source FROM offers WHERE wine_id = ?", (wid_us,)
        ).fetchone()
        assert o_us["benchmark_krw"] == 140000  # upgraded from 114,800 to pure 1.0x
        assert o_us["benchmark_source"] == "vivino_overseas_median"

        o_kr = conn.execute(
            "SELECT benchmark_krw, benchmark_source FROM offers WHERE wine_id = ?", (wid_kr,)
        ).fetchone()
        assert o_kr["benchmark_krw"] is None
        assert o_kr["benchmark_source"] is None
