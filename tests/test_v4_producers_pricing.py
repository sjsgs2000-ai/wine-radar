"""Tests for producer recognition, provisional scoring, the enrichment backlog and price tracking."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

from fastapi.testclient import TestClient
import pytest

import app.database as db
import app.main as main_mod
from app.services import pipeline
from app.services.enrichment import EnrichmentData, GENERIC_WINE_TOKENS, _distinct, _norm_tokens, with_producer
from app.services.geography import _label_index, match_text
from app.services.normalizer import normalize_wine
from app.services.producers import PRODUCERS, infer_producers, leading_name, vendor_confirmed
from app.services.recommender import evaluate_offer

# shared fixtures (temp DB, fake collectors, fake FX)
from test_fixes import FakeCollector, _offer, _run, fake_world, temp_db  # noqa: F401


# ---------------------------------------------------------------- producers


def test_producer_table_points_at_real_taxonomy_nodes():
    idx = _label_index()
    for name, _aliases, geo in PRODUCERS:
        key = tuple(x for x in geo if x)
        assert key in idx, (name, key)


@pytest.mark.parametrize(
    "vendor, title, store, expected",
    [
        ("townwine US-OR", "Peter Michael Mon Plaisir 2022", "townwine", None),  # store's own label
        ("ZIPUP", "Kenzo Estate Rindo 2022", "winezip", None),  # internal code
        ("MG", "De Venoge Louis XV Brut 2012", "selectwine", None),  # importer code
        ("Millesimes", "뵈브 클리코 라 그랑 담 2018", "gooddealwine", None),  # importer, not in title
        ("Tua Rita", "Tua Rita Redigaffi 2016", "gooddealwine", "Tua Rita"),  # confirmed by title
        ("Reynaud Family", "도멘 데 뚜르, 보클뤼즈 루즈 2015", "directwine", "Reynaud Family"),  # trusted store
        ("Julian Haart (율리앙 하트)", "율리앙 하트 하트리슬링 2025", "xwine", "Julian Haart"),
    ],
)
def test_vendor_is_only_used_when_it_is_the_producer(vendor, title, store, expected):
    assert vendor_confirmed(vendor, title, store) == expected


def test_producer_dictionary_gives_producer_and_place():
    n = normalize_wine("Peter Michael Mon Plaisir 2022 (공동구매)", vendor="townwine US-OR", store_code="townwine")
    assert n.producer == "Peter Michael"
    assert (n.country, n.region, n.sub_region) == ("USA", "California", "Sonoma")

    k = normalize_wine("폴 로저 퀴베 써 윈스턴 처칠 브뤼 2015", vendor="Millesimes", store_code="gooddealwine")
    assert k.producer == "Pol Roger"
    assert k.region == "Champagne"
    assert k.english_name != "Millesimes 2015"  # importer name must not become the wine name


def test_producer_never_adds_a_guessed_village():
    # Coche-Dury lives in Meursault, but this is a regional Bourgogne
    n = normalize_wine("Bourgogne Rouge Coche-Dury 2020")
    assert (n.country, n.region, n.sub_region) == ("France", "Burgundy", None)


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Domaine Berthaut Gerbet Cotes de Nuits Villages Rouge 2023", ("France", "Burgundy")),
        ("M. Chapoutier Ermitage Le Meal Rouge 2003", ("France", "Rhône")),
        ("제나토 키아레토 바르돌리노 DOC 2026", ("Italy", "Veneto")),
        ("Réserve de la Maison Merlot Vin de Pays d&#8217;Oc", ("France", "Languedoc-Roussillon")),
        ("Chateau Pajzos Esszencia 2017 (375ml)", ("Hungary", "Tokaj")),
    ],
)
def test_appellation_coverage(title, expected):
    n = normalize_wine(title)
    assert (n.country, n.region) == expected


def test_leading_name_stops_at_places_and_quotes():
    assert leading_name("Pauillac 1986 CHÂTEAU LYNCH BAGES") is None
    assert leading_name("Waris-Larmandier 'Particules Crayeuses' Grand Cru") == "Waris-Larmandier"
    assert leading_name("Chateau Cos d'Estournel Blanc 2023") == "Chateau Cos d'Estournel"
    assert leading_name("JACOB Nicolas Côtes du Jura Les Chazaux") == "JACOB Nicolas"


def test_catalogue_inference_uses_shared_prefixes():
    titles = {
        1: "Aubert Vineyards Chardonnay CIX Vineyard 2022",
        2: "Aubert Vineyards Pinot Noir UV-SL Vineyard 2015",
        3: "도멘 고비 깔시네르 루즈 2023",
        4: "도멘 고비, 비에이 비뉴 루즈 2021",
        5: "Torre Oria Bobal Rosado",
        6: "Torre de la Pobleta Vino tinto dulce",
        7: "Domaine Pierre Boisson Meursault 2020",
        8: "Domaine Pierre Deville Grand Cru 2022",
        9: "Allegranza Tempranillo",
    }
    got = infer_producers(titles)
    assert got[1] == got[2] == "Aubert Vineyards"
    assert got[3] == got[4] == "도멘 고비"
    assert got.get(5) != "Torre" and got.get(6) != "Torre"
    assert got[7] == "Domaine Pierre Boisson"
    assert got[8] == "Domaine Pierre Deville"
    assert got[9] == "Allegranza"


def test_catalogue_resolver_fills_producer_and_place(fake_world):
    FakeCollector.catalog = {
        "wcellar": [
            _offer("wcellar", "a", "Fish Wives Club Chardonnay", 12.0, "EUR"),
            _offer("wcellar", "b", "Fish Wives Club Merlot", 12.0, "EUR"),
            _offer("wcellar", "c", "Fish Wives Club Shiraz Western Cape", 12.0, "EUR"),
            _offer("wcellar", "d", "Fish Wives Club Chenin Blanc Western Cape", 12.0, "EUR"),
        ]
    }
    _run(store_codes=["wcellar"])
    with db.get_conn() as conn:
        rows = conn.execute("SELECT producer, country FROM wines").fetchall()
    assert {r["producer"] for r in rows} == {"Fish Wives Club"}
    # two titles say Western Cape -> the producer's other wines get South Africa too
    assert {r["country"] for r in rows} == {"South Africa"}


def test_geo_text_handles_plurals_and_entities():
    assert match_text("Côtes de Nuits-Villages").region == "Burgundy"
    assert match_text("Nuit St Georges 1er Cru").sub_region == "Nuits-Saint-Georges"


# ---------------------------------------------------------------- vivino matching helpers


def test_generic_tokens_do_not_count_as_identity():
    assert _distinct(_norm_tokens("Pacific Pinot Pinot Noir")) == {"pacific"}
    assert "pinot" in GENERIC_WINE_TOKENS
    assert with_producer("Meursault Perrieres", "Maison Leroy") == "Maison Leroy Meursault Perrieres"
    assert with_producer("Domaine Ponsot Clos de la Roche", "Domaine Ponsot") == "Domaine Ponsot Clos de la Roche"
    # Korean titles are left to the Dotori English-name fallback
    assert with_producer("뵈브 클리코 2018", "Veuve Clicquot") == "뵈브 클리코 2018"


# ---------------------------------------------------------------- provisional scoring


def test_domestic_only_price_never_beats_a_verified_good_deal():
    dom_only = evaluate_offer(landed_krw=100_000, benchmark_krw=None, domestic_krw=300_000)
    verified = evaluate_offer(landed_krw=100_000, benchmark_krw=80_000)  # 1.25x overseas
    unknown = evaluate_offer(landed_krw=100_000, benchmark_krw=None)
    assert dom_only.provisional and unknown.provisional and not verified.provisional
    assert dom_only.price_score < verified.price_score
    assert unknown.price_score == 22.0
    assert dom_only.price_score <= 22.0 + (50.0 - 22.0) * 0.6 + 0.01
    # an unrated wine is neutral, not penalised
    assert unknown.vivino_score == 11.5


# ---------------------------------------------------------------- enrichment backlog


def _fake_enrich(found_names: set[str]):
    """Offline stand-in for Vivino/Dotori: finds a price only for the named wines."""

    async def fake(client, *, store_code, offer_url, english_name, vintage, fx_rates,
                   country_hint=None, korean_name=None, producer=None):
        data = EnrichmentData()
        if any(k in english_name for k in found_names):
            data.vivino_price_usd = 100.0
            data.vivino_rating = 4.2
            data.fair_price_krw = 140_000
            data.producer = "Vivino Winery"
        return data

    return fake


def test_backlog_enriches_and_backs_off(fake_world, monkeypatch):
    _run(store_codes=["townwine", "wcellar"])  # enrich_limit=0: nothing enriched yet
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM wines WHERE enriched_at IS NULL").fetchone()[0] == 4

    monkeypatch.setattr(pipeline, "enrich_wine_record", _fake_enrich({"Opus One", "Latour"}))
    res = asyncio.run(pipeline.run_enrichment_backlog(limit=10))
    assert res["status"] == "ok" and res["processed"] == 4

    with db.get_conn() as conn:
        rows = {
            r["english_name"]: r
            for r in conn.execute(
                "SELECT english_name, vivino_price_usd, enrich_attempts, enrich_next_at, enriched_at FROM wines"
            ).fetchall()
        }
    opus = next(v for k, v in rows.items() if "Opus" in k)
    gaja = next(v for k, v in rows.items() if "Gaja" in k)
    assert opus["vivino_price_usd"] == 100.0 and opus["enrich_attempts"] == 0 and opus["enrich_next_at"] is None
    assert gaja["vivino_price_usd"] is None and gaja["enrich_attempts"] == 1 and gaja["enrich_next_at"]

    # failed wines wait for their retry time: the next batch has nothing due
    res2 = asyncio.run(pipeline.run_enrichment_backlog(limit=10))
    assert res2["status"] == "idle" and res2["due"] == 0


def test_backlog_skips_while_collection_runs(fake_world):
    async def scenario():
        async with pipeline._pipeline_lock:
            return await pipeline.run_enrichment_backlog(limit=5)

    assert asyncio.run(scenario())["status"] == "busy"


# ---------------------------------------------------------------- price tracking API


def _add_history(offer_id: int, prices: list[tuple[int, float]]):
    with db.get_conn() as conn:
        for days_ago, price in prices:
            d = (date.today() - timedelta(days=days_ago)).isoformat()
            conn.execute(
                """INSERT OR REPLACE INTO price_snapshots
                   (offer_id, snapshot_date, list_price_fx, landed_krw, in_stock, buy_score, captured_at)
                   VALUES (?, ?, ?, ?, 1, 0, ?)""",
                (offer_id, d, price, int(price * 1500), d),
            )


def test_price_changes_endpoint_reports_drops_in_store_currency(fake_world):
    _run(store_codes=["wcellar"])
    with db.get_conn() as conn:
        opus = conn.execute("SELECT id FROM offers WHERE raw_title LIKE 'Opus%'").fetchone()["id"]
        gaja = conn.execute("SELECT id FROM offers WHERE raw_title LIKE 'Gaja%'").fetchone()["id"]
    _add_history(opus, [(10, 460.0), (5, 450.0), (3, 450.0)])  # now 400 -> -11.1%
    _add_history(gaja, [(10, 300.0), (5, 300.0)])  # unchanged

    client = TestClient(main_mod.app)
    res = client.get("/api/price-changes?days=7&direction=down").json()
    assert [i["id"] for i in res["items"]] == [opus]
    item = res["items"][0]
    assert item["change_pct"] == pytest.approx(-11.1, abs=0.1)
    assert item["prev_list_price_fx"] == 450.0
    assert item["new_low"] is True
    assert len(item["spark"]) >= 3

    assert client.get("/api/price-changes?days=7&direction=up").json()["items"] == []


def test_offer_detail_has_history_and_vintage_compare(fake_world):
    FakeCollector.catalog = {
        "wcellar": [
            _offer("wcellar", "o19", "Opus One 2019 Napa Valley", 400.0, "EUR"),
            _offer("wcellar", "o18", "Opus One 2018 Napa Valley", 420.0, "EUR"),
        ],
        "townwine": [_offer("townwine", "o19b", "Opus One 2019 Napa Valley", 3000.0, "HKD")],
    }
    _run(store_codes=["wcellar", "townwine"])
    with db.get_conn() as conn:
        oid = conn.execute(
            "SELECT id FROM offers WHERE store_code='wcellar' AND raw_title LIKE '%2019%'"
        ).fetchone()["id"]
    client = TestClient(main_mod.app)
    d = client.get(f"/api/offers/{oid}").json()
    assert d["price_verified"] is False
    assert d["vintage_compare"]["chart"]["key"] == "california_red"
    assert [v["vintage"] for v in d["vintage_compare"]["vintages"]] == [2018, 2019]
    assert {s["store_code"] for s in d["wine_price_history"]} == {"wcellar", "townwine"}
    assert d["idealwine_url"].startswith("https://www.idealwine.com/fr/acheter-du-vin/recherche-")

    charts = client.get("/api/vintage-charts").json()["charts"]
    assert len(charts) >= 10 and all(c["points"] for c in charts)


def test_health_reports_enrichment_backlog(fake_world):
    _run(store_codes=["wcellar"])
    h = TestClient(main_mod.app).get("/api/health").json()
    assert h["enrichment_backlog"]["never"] == 2
