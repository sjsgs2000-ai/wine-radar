"""Regression tests for the geography taxonomy, alert scoping, delisting, security and domestic prices."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient
import pytest

import app.config as cfg
import app.database as db
import app.main as main_mod
from app.collectors.base import BaseCollector, RawOffer
from app.services import pipeline
from app.services.alerts import save_alert_settings
from app.services.domestic_prices import build_domestic_reference_links, recompute_domestic_reference
from app.services.enrichment import adjust_vivino_price_usd
from app.services.geography import TAXONOMY, canonicalize_external, geo_labels, match_text, merge_geo
from app.services.normalizer import normalize_wine
from app.services.recommender import evaluate_offer


# ---------------------------------------------------------------- geography


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Louis Latour Corton-Charlemagne Grand Cru 2019", ("France", "Burgundy", "Corton")),
        ("Chateau Latour 2015", ("France", "Bordeaux", "Pauillac")),
        ("샤또 라투르 2010", ("France", "Bordeaux", "Pauillac")),
        ("Aubert UV-SL Chardonnay Sonoma Coast 2021", ("USA", "California", "Sonoma")),
        ("[공동구매] 도멘 아르망 루소 쥬브레 샹베르탱 2020", ("France", "Burgundy", "Gevrey-Chambertin")),
        ("파비용 루즈 뒤 샤또 마고 2015", ("France", "Bordeaux", "Margaux")),
        ("잔니 갈리아르도 바롤로 2018", ("Italy", "Piedmont", "Barolo")),
        ("Bourgogne Rouge Coche-Dury 2020", ("France", "Burgundy", None)),
        ("Cloudy Bay Sauvignon Blanc 2023", ("New Zealand", "Marlborough", None)),
    ],
)
def test_title_geography(title, expected):
    n = normalize_wine(title)
    assert (n.country, n.region, n.sub_region) == expected


def test_no_false_geography_from_ambiguous_words():
    # "Toro" in Concha y Toro is not the Spanish Toro region; "론" alone is not Rhône
    assert normalize_wine("Concha y Toro Casillero del Diablo Cabernet 2022").country is None
    assert match_text("샤론 스톤 셀렉션 레드 2020").country is None


def test_non_wine_and_type_use_word_boundaries():
    assert not normalize_wine("잔니 갈리아르도 바롤로 2018").is_non_wine  # "잔" (glass) false hit
    assert not normalize_wine("Alain Brumont Chateau Montus Madiran 2016").is_non_wine  # "rum"
    assert normalize_wine("Riedel Veritas Glass").is_non_wine
    assert normalize_wine("Alfred Gratien Brut").wine_type == "Sparkling"  # not "Red" from Alfred


def test_external_place_strings_map_to_taxonomy():
    assert canonicalize_external("프랑스 > 보르도").region == "Bordeaux"
    g = canonicalize_external("보르도 > 포이약")
    assert (g.country, g.region, g.sub_region) == ("France", "Bordeaux", "Pauillac")
    g = canonicalize_external("United States", "Napa Valley")
    assert (g.country, g.region, g.sub_region) == ("USA", "California", "Napa Valley")
    assert geo_labels("Italy", "Piedmont", "Barolo")["geo_path_label"] == "이탈리아 › 피에몬테 › 바롤로"


def test_merge_geo_keeps_title_unless_consistent_refinement():
    title = match_text("Bourgogne Rouge 2020")
    refined = merge_geo(title, canonicalize_external("France", "Gevrey-Chambertin"))
    assert refined.sub_region == "Gevrey-Chambertin"
    conflicting = merge_geo(title, canonicalize_external("Italy", "Barolo"))
    assert conflicting.region == "Burgundy" and conflicting.sub_region is None


def test_korean_names_do_not_collapse_to_same_key():
    a = normalize_wine("도멘 아르망 루소 쥬브레 샹베르탱 1er Cru 2019")
    b = normalize_wine("도멘 퐁소 클로 드 라 로슈 1er Cru 2019")
    assert a.wine_key != b.wine_key


# ---------------------------------------------------------------- pricing


def test_vivino_market_adjustment():
    assert adjust_vivino_price_usd(100.0, "US", "France") == 100.0
    assert adjust_vivino_price_usd(100.0, "US", "USA") == 100.0
    assert adjust_vivino_price_usd(120.0, "FR", "France") == 120.0
    assert adjust_vivino_price_usd(100.0, "KR", "France") is None


def test_sale_discount_counted_once_without_benchmark():
    no_sale = evaluate_offer(landed_krw=100000, benchmark_krw=None, discount_pct=0.0)
    sale = evaluate_offer(landed_krw=100000, benchmark_krw=None, discount_pct=20.0)
    assert sale.price_score == no_sale.price_score
    assert sale.buy_score - no_sale.buy_score == pytest.approx(5.0)


# ---------------------------------------------------------------- pipeline


class FakeCollector(BaseCollector):
    catalog: dict[str, list[RawOffer]] = {}

    async def fetch_offers(self, max_items: int = 60) -> list[RawOffer]:
        return list(self.catalog.get(self.config.code, []))


def _offer(store: str, ext: str, title: str, price: float, currency: str) -> RawOffer:
    return RawOffer(
        store_code=store,
        external_id=ext,
        raw_title=title,
        url=f"https://example.test/{store}/{ext}",
        currency=currency,
        list_price_fx=price,
    )


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    test_db = tmp_path / "wine.db"
    monkeypatch.setattr(cfg, "DATABASE_PATH", test_db)
    monkeypatch.setattr(db, "DATABASE_PATH", test_db)
    db.init_db(test_db)
    return test_db


@pytest.fixture()
def fake_world(temp_db, monkeypatch):
    rates = {"KRW": 1.0, "USD": 1400.0, "EUR": 1500.0, "HKD": 180.0}

    async def fake_fx():
        return dict(rates)

    async def no_push(alerts):
        return {"telegram": "skipped", "discord": "skipped"}

    monkeypatch.setattr(pipeline, "refresh_fx_rates", fake_fx)
    monkeypatch.setattr(pipeline, "dispatch_external_notifications", no_push)
    monkeypatch.setattr(pipeline, "get_collector", lambda code: FakeCollector(cfg.STORES[code]))
    FakeCollector.catalog = {
        "townwine": [
            _offer("townwine", "t1", "Chateau Latour 2015", 9000.0, "HKD"),
            _offer("townwine", "t2", "Domaine Leroy Bourgogne Rouge 2019", 1200.0, "HKD"),
        ],
        "wcellar": [
            _offer("wcellar", "w1", "Opus One 2019 Napa Valley", 400.0, "EUR"),
            _offer("wcellar", "w2", "Gaja Barbaresco 2019", 300.0, "EUR"),
        ],
    }
    save_alert_settings({"min_new_drop_score": 40.0})
    return rates


def _run(**kw):
    return asyncio.run(pipeline.run_collection_pipeline(enrich_limit=0, **kw))


def _alerts():
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT store_code, alert_type FROM alerts").fetchall()]


def test_quick_scan_only_alerts_on_scanned_stores(fake_world):
    _run(store_codes=["townwine", "wcellar"])
    assert _alerts() == []  # first collection: no "new listing" spam

    FakeCollector.catalog["townwine"].append(_offer("townwine", "t3", "Krug Grande Cuvee", 2500.0, "HKD"))
    _run(store_codes=["townwine"], trigger_type="instant_watch")
    alerts = _alerts()
    assert alerts, "the genuinely new TownWine listing should alert"
    assert {a["store_code"] for a in alerts} == {"townwine"}


def test_vanished_listing_is_marked_sold_out(fake_world):
    _run(store_codes=["townwine", "wcellar"])
    FakeCollector.catalog["wcellar"] = FakeCollector.catalog["wcellar"][:1]
    _run(store_codes=["wcellar"])
    with db.get_conn() as conn:
        rows = {r["external_id"]: r["in_stock"] for r in conn.execute("SELECT external_id, in_stock FROM offers")}
    assert rows["w1"] == 1
    assert rows["w2"] == 0
    assert rows["t1"] == 1  # other stores untouched


def test_truncated_catalog_does_not_mark_sold_out(fake_world):
    _run(store_codes=["wcellar"])
    FakeCollector.catalog["wcellar"] = FakeCollector.catalog["wcellar"][:1]
    _run(store_codes=["wcellar"], max_items_per_store=1)  # page limit reached: may be incomplete
    with db.get_conn() as conn:
        assert conn.execute("SELECT in_stock FROM offers WHERE external_id='w2'").fetchone()[0] == 1


def test_fx_drift_alone_is_not_a_price_drop(fake_world):
    _run(store_codes=["wcellar"])
    fake_world["EUR"] = 1400.0  # EUR weakens ~6.7%, listed price unchanged
    _run(store_codes=["wcellar"])
    assert not [a for a in _alerts() if a["alert_type"] == "price_drop"]

    FakeCollector.catalog["wcellar"][0] = _offer("wcellar", "w1", "Opus One 2019 Napa Valley", 360.0, "EUR")
    _run(store_codes=["wcellar"])
    drops = [a for a in _alerts() if a["alert_type"] == "price_drop"]
    assert len(drops) == 1


def test_daily_run_waits_for_running_scan(fake_world):
    async def scenario():
        await pipeline._pipeline_lock.acquire()
        skipped = await pipeline.run_collection_pipeline(store_codes=["wcellar"], enrich_limit=0)
        waiter = asyncio.create_task(
            pipeline.run_collection_pipeline(store_codes=["wcellar"], enrich_limit=0, wait_if_running=True)
        )
        await asyncio.sleep(0.05)
        assert not waiter.done()
        pipeline._pipeline_lock.release()
        return skipped, await waiter

    skipped, waited = asyncio.run(scenario())
    assert skipped["status"] == "already_running"
    assert waited["status"] == "completed"


def test_backfill_maps_legacy_free_text_regions(fake_world):
    _run(store_codes=["townwine"])
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE wines SET country = '프랑스', region = NULL, sub_region = '프랑스 > 보르도' WHERE canonical_name LIKE 'Chateau Latour%'"
        )
        conn.execute("DELETE FROM app_meta")
    pipeline.ensure_geo_backfill()
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT country, region, sub_region FROM wines WHERE canonical_name LIKE 'Chateau Latour%'"
        ).fetchone()
    assert tuple(row) == ("France", "Bordeaux", "Pauillac")


# ---------------------------------------------------------------- domestic prices


def test_domestic_reference_prefers_manual_reports_over_dotori(fake_world):
    _run(store_codes=["wcellar"])
    with db.get_conn() as conn:
        wid = conn.execute("SELECT id FROM wines LIMIT 1").fetchone()[0]
        conn.execute("UPDATE wines SET dotori_price_avg_krw = 500000, domestic_price_count = 3 WHERE id = ?", (wid,))
        assert recompute_domestic_reference(conn, wid) == 500000
        for price in (600000, 620000, 640000):
            conn.execute(
                "INSERT INTO domestic_price_reports (wine_id, channel_name, price_krw, created_at) VALUES (?, '어쏨가이드', ?, '2026-12-01')",
                (wid, price),
            )
        assert recompute_domestic_reference(conn, wid) == 620000
        src = conn.execute("SELECT domestic_price_source FROM wines WHERE id = ?", (wid,)).fetchone()[0]
    assert "어쏨가이드" in src


def test_asommguide_link_searches_the_wine():
    links = build_domestic_reference_links("오퍼스 원 2019", "Opus One 2019")
    assert links["asommguide_url"].startswith("https://asommguide.shop/search-results?q=")
    assert "Opus+One" in links["asommguide_url"]


# ---------------------------------------------------------------- API


def test_regions_tree_and_country_filter(fake_world):
    _run(store_codes=["townwine", "wcellar"])
    client = TestClient(main_mod.app)
    tree = client.get("/api/regions").json()
    by_country = {c["country"]: c for c in tree["countries"]}
    assert {"France", "USA", "Italy"} <= set(by_country)
    france_regions = {r["region"] for r in by_country["France"]["regions"]}
    assert {"Bordeaux", "Burgundy"} <= france_regions
    assert by_country["France"]["label"] == "프랑스"

    all_items = client.get("/api/recommendations").json()
    italy = client.get("/api/recommendations", params={"country": "Italy"}).json()
    piedmont_sub = client.get(
        "/api/recommendations", params={"country": "Italy", "region": "Piedmont", "sub_region": "Barbaresco"}
    ).json()
    assert all_items["total"] == 4  # domestic-price matching never hides wines
    assert italy["total"] == 1
    assert piedmont_sub["items"][0]["geo_path_label"] == "이탈리아 › 피에몬테 › 바르바레스코"


def test_settings_secrets_are_masked(temp_db):
    save_alert_settings({"telegram_bot_token": "123456:ABCDEFSECRET", "telegram_chat_id": "42"})
    client = TestClient(main_mod.app)
    body = client.get("/api/alerts/settings").json()
    assert "SECRET" not in body["telegram_bot_token"]
    assert body["telegram_bot_token"].endswith("CRET")
    assert body["telegram_configured"] is True
    # echoing the mask back keeps the stored secret
    client.put("/api/alerts/settings", json={"telegram_bot_token": body["telegram_bot_token"]})
    from app.services.alerts import get_alert_settings

    assert get_alert_settings()["telegram_bot_token"] == "123456:ABCDEFSECRET"


def test_admin_token_guards_writes(temp_db, monkeypatch):
    monkeypatch.setattr(main_mod, "ADMIN_TOKEN", "s3cret")
    client = TestClient(main_mod.app)
    assert client.put("/api/alerts/settings", json={"enabled": False}).status_code == 401
    assert client.get("/api/alerts/settings").status_code == 401
    ok = client.put("/api/alerts/settings", json={"enabled": False}, headers={"X-Admin-Token": "s3cret"})
    assert ok.status_code == 200
    assert client.get("/api/health").status_code == 200  # reads stay public


def test_public_clients_blocked_without_admin_token(temp_db, monkeypatch):
    monkeypatch.setattr(main_mod, "ADMIN_TOKEN", "")
    client = TestClient(main_mod.app, client=("8.8.8.8", 5000))
    assert client.put("/api/alerts/settings", json={"enabled": False}).status_code == 403
    local = TestClient(main_mod.app, client=("192.168.0.10", 5000))
    assert local.put("/api/alerts/settings", json={"enabled": True}).status_code == 200


def test_japan_regions_split_and_no_country_eq_region():
    for c_key, _c_label, _ca, regions in TAXONOMY:
        for r_key, _r_label, _ra, _subs in regions:
            assert r_key != c_key, f"placeholder region duplicates country {c_key}"

    assert (g := match_text("Agri Coeur 風をまつ 2024")) and (g.country, g.region, g.sub_region) == ("Japan", "Hokkaido", None)
    assert (g := match_text("Domaine Takahiko Nana Tsu Mori 2021")) and (g.country, g.region) == ("Japan", "Hokkaido")
    assert (g := match_text("Rubaiyat Koshu Barrel Aged 2023")) and (g.country, g.region) == ("Japan", "Yamanashi")
    assert (g := match_text("Grace Wine Gris de Koshu 2023")) and (g.country, g.region) == ("Japan", "Yamanashi")
    assert (g := match_text("Shiojiri Nagano Chardonnay 2022")) and (g.country, g.region) == ("Japan", "Nagano")


def test_regions_endpoint_respects_in_stock_only(fake_world):
    FakeCollector.catalog = {
        "wcellar": [
            RawOffer(
                store_code="wcellar",
                external_id="in-1",
                raw_title="Chateau Latour 2015",
                url="https://example.test/wcellar/in-1",
                currency="EUR",
                list_price_fx=500.0,
                in_stock=True,
            ),
            RawOffer(
                store_code="wcellar",
                external_id="out-1",
                raw_title="Vega Sicilia Unico 2012",
                url="https://example.test/wcellar/out-1",
                currency="EUR",
                list_price_fx=400.0,
                in_stock=False,
            ),
        ]
    }
    _run(store_codes=["wcellar"])
    client = TestClient(main_mod.app)

    tree_in = client.get("/api/regions", params={"in_stock_only": "true"}).json()
    countries_in = {c["country"]: c["cnt"] for c in tree_in["countries"]}
    assert countries_in == {"France": 1}

    tree_all = client.get("/api/regions", params={"in_stock_only": "false"}).json()
    countries_all = {c["country"]: c["cnt"] for c in tree_all["countries"]}
    assert countries_all == {"France": 1, "Spain": 1}

    assert client.get("/api/recommendations", params={"country": "Spain", "in_stock_only": "true"}).json()["total"] == 0
    assert client.get("/api/recommendations", params={"country": "Spain", "in_stock_only": "false"}).json()["total"] == 1


def test_wine21_legacy_domestic_price_krw_scrubbed_and_ignored(fake_world):
    _run(store_codes=["wcellar"])
    with db.get_conn() as conn:
        wid = conn.execute("SELECT id FROM wines LIMIT 1").fetchone()[0]
        conn.execute("UPDATE wines SET domestic_price_krw = 999000 WHERE id = ?", (wid,))
        conn.execute("DELETE FROM app_meta WHERE key = 'geo_schema_version'")

    pipeline.ensure_geo_backfill()
    pipeline.rescore_all_offers()

    with db.get_conn() as conn:
        w = conn.execute("SELECT domestic_price_krw, domestic_street_krw FROM wines WHERE id = ?", (wid,)).fetchone()
        o = conn.execute("SELECT savings_vs_domestic_krw FROM offers WHERE wine_id = ?", (wid,)).fetchone()
    assert w["domestic_price_krw"] is None
    assert w["domestic_street_krw"] is None
    assert o["savings_vs_domestic_krw"] is None

