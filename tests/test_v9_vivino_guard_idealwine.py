"""v9: Vivino vintage-mismatch guard + 403 backoff + iDealwine EU auction fallback.

The iDealwine fixtures mirror the live Dec 2026 page structure (captured from
https://www.idealwine.com/en/wine-prices/541-1986 and /870-2021): the estimate lives in
<script id="__NEXT_DATA__"> → props.pageProps.results.currentYearRating (integer cents
EUR) and the page shows "(75cl format)". iDealwine's Typesense index (prod_ratings) is
queried live in the smoke test; unit tests use the captured documents.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json

import pytest

from app import database as db_mod
from app.services import enrichment as enr_mod
from app.services import idealwine as iw_mod
from app.services import pipeline as pip_mod
from app.services.enrichment import (
    parse_vivino_prices_response,
    reset_vivino_state,
    select_api_median_price,
    vivino_paused,
)
from app.services.idealwine import (
    IdealwineQuote,
    build_idealwine_basis,
    eur_to_usd_krw,
    fetch_idealwine_quote,
    find_idealwine_product,
    idealwine_candidate_matches,
    idealwine_paused,
    parse_idealwine_price_page,
    reset_idealwine_state,
    search_idealwine_products,
)
from app.services.overseas_sync import export_overseas, import_overseas
from app.services.recommender import evaluate_offer


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    reset_vivino_state()
    reset_idealwine_state()
    monkeypatch.setattr(enr_mod, "VIVINO_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(enr_mod, "VIVINO_REFUSAL_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(enr_mod, "VIVINO_REFUSAL_LIMIT", 3)
    monkeypatch.setattr(iw_mod, "IDEALWINE_MIN_INTERVAL", 0.0)
    yield
    reset_vivino_state()
    reset_idealwine_state()


def _init_temp_db(tmp_path, monkeypatch, name="v9_test.db"):
    db_path = tmp_path / name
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
    vintage: int | None = 2015,
    is_nv: int = 0,
    wine_type: str = "Red",
    store_code: str = "directwine",
    ext_id: str | None = None,
    landed_krw: int = 120000,
    list_price_fx: float = 100.0,
    currency: str = "USD",
    in_stock: int = 1,
    vivino_url: str | None = None,
    vivino_wine_id: int | None = None,
    vivino_vintage_id: int | None = None,
    vivino_price_usd: float | None = None,
    vivino_market_country: str | None = None,
    vivino_price_basis: str | None = None,
    fair_price_krw: int | None = None,
    fair_price_source: str | None = None,
    fair_price_confidence: str | None = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO wines (
            wine_key, canonical_name, english_name, producer, country,
            vintage, is_nv, wine_type, vivino_url, vivino_wine_id, vivino_vintage_id,
            vivino_price_usd, vivino_market_country, vivino_price_basis, fair_price_krw,
            fair_price_source, fair_price_confidence, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            vivino_price_basis,
            fair_price_krw,
            fair_price_source,
            fair_price_confidence,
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
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ddp', ?, ?, ?)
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
            in_stock,
            now,
            now,
        ),
    )
    return int(wid)


# ---------------------------------------------------------------------------
# 1. Vivino vintage mismatch guard
# ---------------------------------------------------------------------------

def test_parse_vivino_prices_keeps_requested_key_and_reports_substituted_year():
    # Live Dec 2026 observation: requesting vintage_id 14180542 (DRC Echezeaux 2015) made
    # /api/prices put vintage {id: 6041010, year: 2014} under the requested key.
    fx = {"USD": 1380.0}
    payload = {
        "prices": {
            "market": {"country": "us", "currency": {"code": "USD"}},
            "vintages": {
                "14241588": {
                    "vintage": {"id": 14241588, "year": 2015},
                    "median": {"amount": 7051.0},
                    "price": {"amount": 7051.0, "amount_in_usd": 7051.0, "currency": {"code": "USD"}},
                },
                "14180542": {
                    "vintage": {"id": 6041010, "year": 2014},
                    "median": {"amount": 7648.0},
                    "price": {"amount": 7648.0, "amount_in_usd": 7648.0, "currency": {"code": "USD"}},
                },
            },
        }
    }
    res, mc = parse_vivino_prices_response(payload, fx)
    assert mc == "US"
    assert res[14241588] == {"vintage_id": 14241588, "year": 2015, "median_usd": 7051.0, "price_usd": 7051.0}
    assert res[14180542]["vintage_id"] == 14180542
    assert res[14180542]["year"] == 2014
    assert res[14180542]["reported_vintage_id"] == 6041010


def test_select_api_median_price_never_labels_substituted_vintage_as_exact():
    usd, basis, conf, src = select_api_median_price([(2014, 7648.0, 7648.0)], target_vintage=2015)
    assert usd == 7648.0
    assert conf == "low"
    assert src == "vivino_api_neighbor_estimate"
    assert "추정" in basis and "2015" in basis and "시세 없음" in basis

    usd_exact, basis_exact, conf_exact, src_exact = select_api_median_price(
        [(2015, 7051.0, 7051.0)], target_vintage=2015
    )
    assert (usd_exact, conf_exact, src_exact) == (7051.0, "high", "vivino_api_median")
    assert "2015 빈티지 공식 해외 중앙값" in basis_exact


def test_run_vivino_price_batches_does_not_store_substitute_or_skip_sold_out(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch)
    monkeypatch.setattr(pip_mod, "get_cached_fx_rates", lambda: {"USD": 1400.0, "EUR": 1520.0})

    with db_mod.get_conn(db_path) as conn:
        # A: 2015 wine, Vivino substitutes a 2014 row under its requested vintage_id.
        w_sub = _insert_wine_with_offer(
            conn,
            wine_key="substitute-2015",
            canonical_name="Substitute Wine 2015",
            vintage=2015,
            vivino_wine_id=83920,
            vivino_vintage_id=14180542,
            landed_krw=900000,
        )
        # B: 2021 wine with an exact 2021 median.
        w_exact = _insert_wine_with_offer(
            conn,
            wine_key="exact-2021",
            canonical_name="Exact Wine 2021",
            vintage=2021,
            vivino_wine_id=83917,
            vivino_vintage_id=167204800,
            landed_krw=800000,
        )
        # C: sold-out (recently seen) 2015 DRC RSV 2015 — the real API has $7,051 for 2015.
        w_soldout = _insert_wine_with_offer(
            conn,
            wine_key="de-la-romanee-conti-romanee-saint-vivant-grand-cru-2015",
            canonical_name="Domaine de La Romanee-Conti Romanee-Saint-Vivant Grand Cru 2015",
            vintage=2015,
            vivino_wine_id=83920,
            vivino_vintage_id=14241588,
            landed_krw=18000000,
            in_stock=0,
        )

    async def fake_batch(client, vintage_ids, fx_rates):
        table = {
            14180542: {"vintage_id": 14180542, "year": 2014, "median_usd": 7648.0, "price_usd": 7648.0,
                        "reported_vintage_id": 6041010},
            167204800: {"vintage_id": 167204800, "year": 2021, "median_usd": 2170.0, "price_usd": 2170.0},
            14241588: {"vintage_id": 14241588, "year": 2015, "median_usd": 7051.0, "price_usd": 7051.0},
        }
        return ({v: table[v] for v in vintage_ids if v in table}, "US")

    monkeypatch.setattr(pip_mod, "fetch_vivino_batch_prices", fake_batch)

    class _Client:
        pass

    stats = asyncio.run(pip_mod._run_vivino_price_batches(_Client(), {"USD": 1400.0}, max_batches=3))
    assert stats["priced"] >= 2

    with db_mod.get_conn(db_path) as conn:
        a = conn.execute(
            "SELECT vivino_price_usd, fair_price_source, fair_price_confidence, vivino_price_basis "
            "FROM wines WHERE id = ?", (w_sub,)
        ).fetchone()
        assert a["fair_price_source"] == "vivino_api_neighbor_estimate"
        assert a["fair_price_confidence"] == "low"
        assert "추정" in a["vivino_price_basis"] and "2015" in a["vivino_price_basis"]
        assert a["fair_price_source"] != "vivino_api_median"

        b = conn.execute(
            "SELECT vivino_price_usd, fair_price_source, fair_price_confidence FROM wines WHERE id = ?",
            (w_exact,),
        ).fetchone()
        assert b["vivino_price_usd"] == 2170.0
        assert b["fair_price_source"] == "vivino_api_median"
        assert b["fair_price_confidence"] == "high"

        c = conn.execute(
            "SELECT vivino_price_usd, fair_price_source, fair_price_confidence FROM wines WHERE id = ?",
            (w_soldout,),
        ).fetchone()
        assert c["vivino_price_usd"] == 7051.0
        assert c["fair_price_source"] == "vivino_api_median"
        assert c["fair_price_confidence"] == "high"


def test_single_403_backs_off_and_retries_but_three_consecutive_pause(monkeypatch):
    class _Resp:
        def __init__(self, status_code):
            self.status_code = status_code

    class _Client:
        def __init__(self, codes):
            self.codes = list(codes)
            self.calls = 0

        async def get(self, url, **kwargs):
            self.calls += 1
            return _Resp(self.codes.pop(0))

    client = _Client([403, 200])
    resp = asyncio.run(enr_mod._vivino_get(client, "https://www.vivino.com/api/prices"))
    assert resp is not None and resp.status_code == 200
    assert client.calls == 2
    assert vivino_paused() is False
    assert enr_mod.VIVINO_STATS["http_403"] == 1

    reset_vivino_state()
    client2 = _Client([403, 403, 403, 200])
    resp2 = asyncio.run(enr_mod._vivino_get(client2, "https://www.vivino.com/api/prices"))
    assert resp2 is None
    assert client2.calls == 3
    assert vivino_paused() is True
    assert enr_mod.VIVINO_STATS["http_403"] == 3
    # A paused source is not called again.
    resp3 = asyncio.run(enr_mod._vivino_get(client2, "https://www.vivino.com/api/prices"))
    assert resp3 is None and client2.calls == 3


# ---------------------------------------------------------------------------
# 2. iDealwine parser / matcher / conversion
# ---------------------------------------------------------------------------

def _next_data_html(results: dict, *, format_text: str = "(75cl format)") -> str:
    nd = {"props": {"pageProps": {"results": results}}, "page": "/prix-vin/[productVintageCode]"}
    return (
        f'<html><head><link rel="canonical" href="https://www.idealwine.com/en/wine-prices/'
        f'{results.get("productVintageCode", "")}-Bottle-test"></head><body>'
        f'<p>Current price estimate</p><div class="CurrentRatingContainer_currentRatingSubtitle__uXANm"> {format_text}</div>'
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></body></html>'
    )


def _petrus_results() -> dict:
    # Captured live values from /en/wine-prices/541-1986 (Dec 28 2026).
    return {
        "productVintageCode": "541-1986",
        "currentYearRating": 169020,
        "productName": "Petrus",
        "productVintage": {
            "id": 100827,
            "year": 1986,
            "code": "541-1986",
            "product": {
                "id": 541,
                "name": "Petrus",
                "appellation": "Pomerol",
                "classification": None,
                "color": "RED",
                "climate": None,
                "region": {"name": "BOURDEAUX"},
                "estate": {"name": "Petrus"},
            },
        },
    }


def _drc_echezeaux_2021_results() -> dict:
    # Captured live values from /en/wine-prices/870-2021 (Dec 28 2026).
    return {
        "productVintageCode": "870-2021",
        "currentYearRating": 217005,
        "productName": "Echezeaux Grand Cru Domaine de la Romanée-Conti",
        "productVintage": {
            "id": 538104,
            "year": 2021,
            "code": "870-2021",
            "product": {
                "id": 870,
                "name": "Echezeaux Grand Cru Domaine de la Romanée-Conti",
                "appellation": "Echezeaux",
                "classification": "GRAND_CRU",
                "color": "RED",
                "climate": None,
                "region": {"name": "BOURGOGNE"},
                "estate": {"name": "La Romanée-Conti"},
            },
        },
    }


def test_parse_idealwine_price_page_extracts_eur_75cl_exact_vintage():
    petrus = parse_idealwine_price_page(_next_data_html(_petrus_results()), product_id=541, vintage=1986)
    assert petrus is not None
    assert petrus["price_eur"] == 1690.0
    assert petrus["vintage"] == 1986
    assert petrus["product_name"] == "Petrus"
    assert petrus["appellation"] == "Pomerol"
    assert petrus["url"].startswith("https://www.idealwine.com/en/wine-prices/541-1986")

    drc = parse_idealwine_price_page(
        _next_data_html(_drc_echezeaux_2021_results()), product_id=870, vintage=2021
    )
    assert drc is not None
    assert drc["price_eur"] == 2170.0
    assert drc["estate_name"] == "La Romanée-Conti"

    # Different vintage requested -> rejected (never store another vintage's estimate).
    assert parse_idealwine_price_page(_next_data_html(_petrus_results()), product_id=541, vintage=1985) is None
    # Wrong product id -> rejected.
    assert parse_idealwine_price_page(_next_data_html(_petrus_results()), product_id=999, vintage=1986) is None
    # Not a 75cl bottle (e.g. magnum) -> rejected.
    assert parse_idealwine_price_page(
        _next_data_html(_petrus_results(), format_text="(150cl format)"), product_id=541, vintage=1986
    ) is None
    # Missing __NEXT_DATA__ -> rejected.
    assert parse_idealwine_price_page("<html><body>€1,690 (75cl format)</body></html>", product_id=541, vintage=1986) is None


def test_idealwine_matcher_accepts_exact_producer_cuvee_and_rejects_neighbours():
    # Live Typesense prod_ratings documents (Dec 2026).
    petrus_doc = {
        "id": "541", "estateName": "Petrus", "productAppellation": "Pomerol", "color": "RED",
        "name": {"en_US": "Petrus Pomerol (Red)", "fr_FR": "Petrus Pomerol (Rouge)"},
    }
    assortment_doc = {
        "id": "503420", "estateName": "Petrus", "productAppellation": "Pomerol", "color": "RED",
        "name": {"en_US": "Assortiment Petrus + Saute Loup Réserve de la Famille Pomerol (Red)"},
    }
    drc_echezeaux_doc = {
        "id": "870", "estateName": "La Romanée-Conti", "productAppellation": "Echezeaux", "color": "RED",
        "name": {"en_US": "Echezeaux Grand Cru Domaine de la Romanée-Conti (Red)"},
    }
    drc_grands_doc = {
        "id": "876", "estateName": "La Romanée-Conti", "productAppellation": "Grands-Echezeaux", "color": "RED",
        "name": {"en_US": "Grands-Echezeaux Grand Cru Domaine de la Romanée-Conti (Red)"},
    }

    assert find_idealwine_product([assortment_doc, petrus_doc], wine_name="Petrus, Pomerol 1986", producer="Petrus") is petrus_doc
    assert find_idealwine_product([petrus_doc], wine_name="Petrus, Pomerol 1986", producer="Petrus")["id"] == "541"
    assert find_idealwine_product(
        [drc_grands_doc, drc_echezeaux_doc],
        wine_name="Domaine de La Romanee-Conti, Echezeaux Grand Cru 2021",
        producer="Domaine de La Romanee-Conti",
    ) is drc_echezeaux_doc
    # Grands-Echezeaux must NOT match Echezeaux.
    assert find_idealwine_product(
        [drc_grands_doc],
        wine_name="Domaine de La Romanee-Conti, Echezeaux Grand Cru 2021",
        producer="Domaine de La Romanee-Conti",
    ) is None
    # A different producer's Romanée-Saint-Vivant must not take DRC's document.
    assert not idealwine_candidate_matches(
        wine_name="Sylvain Cathiard, Romanee Saint Vivant Grand Cru 2015",
        producer="Sylvain Cathiard",
        candidate_name="Romanee-Saint-Vivant Grand Cru Domaine de la Romanée-Conti",
        estate_name="La Romanée-Conti",
        appellation="Romanée-Saint-Vivant",
    )


def test_eur_to_usd_krw_and_auction_basis():
    usd, krw = eur_to_usd_krw(1690.0, {"USD": 1400.0, "EUR": 1520.0})
    assert usd == round(1690.0 * 1520.0 / 1400.0, 2)
    assert usd == 1834.86
    assert krw == int(round(usd * 1400.0))
    basis = build_idealwine_basis(1690.0, 1986)
    assert "idealwine_auction_eur" in basis
    assert "경매" in basis and "75cl" in basis and "1,690" in basis


def test_fetch_idealwine_quote_full_flow_with_fake_http():
    class _Resp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self):
            return self._payload

    class _Client:
        def __init__(self):
            self.post_calls = []
            self.get_calls = []

        async def post(self, url, **kwargs):
            self.post_calls.append((url, kwargs.get("json")))
            docs = [
                {"id": "503420", "estateName": "Petrus", "productAppellation": "Pomerol",
                 "name": {"en_US": "Assortiment Petrus + Saute Loup Reserve de la Famille Pomerol (Red)"}},
                {"id": "541", "estateName": "Petrus", "productAppellation": "Pomerol",
                 "name": {"en_US": "Petrus Pomerol (Red)"}},
            ]
            return _Resp(200, {"results": [{"hits": [{"document": d} for d in docs]}]})

        async def get(self, url, **kwargs):
            self.get_calls.append(url)
            return _Resp(200, text=_next_data_html(_petrus_results()))

    client = _Client()
    quote = asyncio.run(
        fetch_idealwine_quote(
            client,
            wine_name="Petrus, Pomerol 1986",
            producer="Petrus",
            vintage=1986,
            fx_rates={"USD": 1400.0, "EUR": 1520.0},
        )
    )
    assert quote is not None
    assert quote.product_id == 541
    assert quote.price_eur == 1690.0
    assert quote.price_usd == 1834.86
    assert quote.price_krw == int(round(1834.86 * 1400.0))
    assert "경매" in quote.basis and "75cl" in quote.basis
    assert client.post_calls[0][1]["searches"][0]["collection"] == "prod_ratings"
    assert client.get_calls == ["https://www.idealwine.com/en/wine-prices/541-1986"]


# ---------------------------------------------------------------------------
# 3. iDealwine sync storage policy + overseas_sync compatibility
# ---------------------------------------------------------------------------

def test_idealwine_403_pauses_immediately(monkeypatch):
    class _Resp:
        status_code = 403

    class _Client:
        def __init__(self):
            self.calls = 0

        async def post(self, *args, **kwargs):
            self.calls += 1
            return _Resp()

    client = _Client()
    assert asyncio.run(search_idealwine_products(client, "Petrus")) is None
    assert client.calls == 1
    assert idealwine_paused() is True
    assert iw_mod.IDEALWINE_STATS["http_403"] == 1
    # Polite stop: no further requests are sent.
    assert asyncio.run(search_idealwine_products(client, "Petrus")) is None
    assert client.calls == 1
    assert iw_mod.IDEALWINE_STATS["skipped_paused"] >= 1


def test_run_idealwine_sync_only_high_value_and_protects_existing_prices(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch)

    with db_mod.get_conn(db_path) as conn:
        high = _insert_wine_with_offer(
            conn, wine_key="petrus-pomerol-1986", canonical_name="Petrus Pomerol 1986",
            english_name="Petrus, Pomerol 1986", producer="Petrus", vintage=1986,
            landed_krw=3_000_000, list_price_fx=2000.0,
        )
        cheap = _insert_wine_with_offer(
            conn, wine_key="everyday-2018", canonical_name="Everyday Wine 2018",
            english_name="Everyday Wine 2018", vintage=2018,
            landed_krw=150_000, list_price_fx=100.0,
        )
        vivino_priced = _insert_wine_with_offer(
            conn, wine_key="vivino-priced-2015", canonical_name="Vivino Priced Wine 2015",
            vintage=2015, landed_krw=2_000_000, list_price_fx=1500.0,
            vivino_price_usd=7051.0, vivino_market_country="US",
            fair_price_krw=9_871_400, fair_price_source="vivino_api_median",
            fair_price_confidence="high",
        )

    calls = []

    async def fake_quote(client, *, wine_name, producer, vintage, fx_rates):
        calls.append((wine_name, producer, vintage))
        return IdealwineQuote(
            product_id=541, vintage=1986, price_eur=1690.0, price_usd=1834.86, price_krw=2_568_804,
            url="https://www.idealwine.com/en/wine-prices/541-1986-Bottle-Bordeaux-Pomerol-Petrus-red",
            product_name="Petrus", estate_name="Petrus", appellation="Pomerol",
            basis=build_idealwine_basis(1690.0, 1986),
        )

    monkeypatch.setattr(iw_mod, "fetch_idealwine_quote", fake_quote)

    res = asyncio.run(iw_mod.run_idealwine_sync(limit=40, fx_rates={"USD": 1400.0, "EUR": 1520.0}))
    assert res["status"] == "ok"
    assert res["candidates"] == 1
    assert res["priced"] == 1
    assert len(calls) == 1 and calls[0][0].startswith("Petrus")

    with db_mod.get_conn(db_path) as conn:
        h = conn.execute(
            "SELECT vivino_price_usd, vivino_price_krw, vivino_market_country, vivino_price_basis, "
            "fair_price_krw, fair_price_source, fair_price_confidence FROM wines WHERE id = ?",
            (high,),
        ).fetchone()
        assert h["vivino_price_usd"] == 1834.86
        assert h["vivino_market_country"] == "EU"
        assert h["fair_price_source"] == "idealwine_eu"
        assert h["fair_price_confidence"] == "low"
        assert "경매" in h["vivino_price_basis"] and "idealwine_auction_eur" in h["vivino_price_basis"]
        assert h["fair_price_krw"] == 2_568_804

        offer = conn.execute(
            "SELECT benchmark_krw, benchmark_source, score_breakdown_json FROM offers WHERE wine_id = ?",
            (high,),
        ).fetchone()
        assert offer["benchmark_source"] == "idealwine_eu"
        assert offer["benchmark_krw"] == 2_568_804
        breakdown = json.loads(offer["score_breakdown_json"])
        assert breakdown["price_confidence"] == "low"

        c = conn.execute("SELECT vivino_price_usd FROM wines WHERE id = ?", (cheap,)).fetchone()
        assert c["vivino_price_usd"] is None

        v = conn.execute(
            "SELECT vivino_price_usd, fair_price_source FROM wines WHERE id = ?", (vivino_priced,)
        ).fetchone()
        assert v["vivino_price_usd"] == 7051.0
        assert v["fair_price_source"] == "vivino_api_median"


def test_overseas_sync_format2_roundtrip_with_idealwine_eu(tmp_path, monkeypatch):
    db1 = _init_temp_db(tmp_path, monkeypatch, "v9_src.db")
    with db_mod.get_conn(db1) as conn:
        _insert_wine_with_offer(
            conn, wine_key="petrus-pomerol-1986", canonical_name="Petrus Pomerol 1986",
            english_name="Petrus, Pomerol 1986", vintage=1986,
            landed_krw=3_000_000, list_price_fx=2000.0,
            vivino_price_usd=1834.86, vivino_market_country="EU",
            vivino_price_basis=build_idealwine_basis(1690.0, 1986),
            fair_price_krw=2_568_804, fair_price_source="idealwine_eu", fair_price_confidence="low",
        )
        payload = export_overseas(conn)

    assert payload["format"] == 2
    assert payload["priced"] == 1
    entry = payload["wines"]["petrus-pomerol-1986"]
    assert entry["vivino_market_country"] == "EU"
    assert entry["fair_price_source"] == "idealwine_eu"
    assert entry["fair_price_confidence"] == "low"

    # Import into a fresh DB with no price: fills the EU auction fallback.
    db2 = _init_temp_db(tmp_path, monkeypatch, "v9_dst.db")
    with db_mod.get_conn(db2) as conn:
        _insert_wine_with_offer(
            conn, wine_key="petrus-pomerol-1986", canonical_name="Petrus Pomerol 1986", vintage=1986,
        )
        res = import_overseas(conn, payload)
        assert res["priced"] == 1
        r = conn.execute(
            "SELECT vivino_price_usd, vivino_market_country, fair_price_source, fair_price_confidence "
            "FROM wines WHERE wine_key = 'petrus-pomerol-1986'"
        ).fetchone()
        assert r["vivino_price_usd"] == 1834.86
        assert r["vivino_market_country"] == "EU"
        assert r["fair_price_source"] == "idealwine_eu"
        assert r["fair_price_confidence"] == "low"

    # Import must NOT overwrite an existing Vivino US retail price.
    db3 = _init_temp_db(tmp_path, monkeypatch, "v9_dst_priced.db")
    with db_mod.get_conn(db3) as conn:
        _insert_wine_with_offer(
            conn, wine_key="petrus-pomerol-1986", canonical_name="Petrus Pomerol 1986", vintage=1986,
            vivino_price_usd=7051.0, vivino_market_country="US",
            fair_price_source="vivino_api_median", fair_price_confidence="high",
        )
        res3 = import_overseas(conn, payload)
        assert res3["priced"] == 0
        r3 = conn.execute(
            "SELECT vivino_price_usd, vivino_market_country, fair_price_source "
            "FROM wines WHERE wine_key = 'petrus-pomerol-1986'"
        ).fetchone()
        assert r3["vivino_price_usd"] == 7051.0
        assert r3["vivino_market_country"] == "US"
        assert r3["fair_price_source"] == "vivino_api_median"


def test_recommender_pulls_low_confidence_auction_toward_neutral():
    hi = evaluate_offer(landed_krw=100_000, benchmark_krw=100_000, benchmark_confidence="high")
    med = evaluate_offer(landed_krw=100_000, benchmark_krw=100_000, benchmark_confidence="medium")
    low = evaluate_offer(landed_krw=100_000, benchmark_krw=100_000, benchmark_confidence="low")
    assert hi.price_score == 50.0
    assert hi.price_score > med.price_score > low.price_score > 22.0
    assert low.price_confidence == "low"
