"""v10: EU retail shelf-price collector (Millesima FR / Tannico IT) + early Vivino ID discovery.

The HTML fixtures mirror the live Dec 2026 page structure:

* Millesima ``GET /search?searchTerm=...`` → ``data-rbf="listing-product-card"`` cards.
  NOTE the shown card price can be a case price (``a box of 6 Bottles (75cl) - €444.00``)
  while ``1 Bottle (75cL) - €76.00`` is a separate ``<option>`` of the format select.
* Tannico ``GET /search?q=...&country=IT`` → 301 to ``www.tannico.it`` (EUR). Cards are
  ``<product-card>`` blocks with ``a.product-card__link``, ``span.card-brand``,
  ``span[data-product-price]`` (``"145,00 €"``) and ``span.pc-specs`` (year / ABV / volume).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json

import pytest

from app import database as db_mod
from app.services import enrichment as enr_mod
from app.services import eu_retail as eu_mod
from app.services import pipeline as pip_mod
from app.services.enrichment import EnrichmentData, reset_vivino_state, vivino_paused
from app.services.eu_retail import (
    EuRetailQuote,
    build_eu_retail_basis,
    clean_retail_query,
    combine_quotes,
    fetch_shop_search,
    find_shop_match,
    millesima_single_bottle_price,
    normalize_volume_cl,
    parse_eur_amount,
    parse_millesima_cards,
    parse_tannico_cards,
    reset_eu_retail_state,
    retail_candidate_matches,
    run_eu_retail_sync,
    shop_paused,
    tannico_single_bottle_ok,
)
from app.services.overseas_sync import export_overseas, import_overseas


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    reset_vivino_state()
    reset_eu_retail_state()
    monkeypatch.setattr(enr_mod, "VIVINO_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(enr_mod, "VIVINO_REFUSAL_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(enr_mod, "VIVINO_REFUSAL_LIMIT", 3)
    monkeypatch.setattr(eu_mod, "EU_RETAIL_MIN_INTERVAL", 0.0)
    yield
    reset_vivino_state()
    reset_eu_retail_state()


def _init_temp_db(tmp_path, monkeypatch, name="v10_test.db"):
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
    vintage: int | None = 2000,
    is_nv: int = 0,
    wine_type: str = "Red",
    store_code: str = "directwine",
    ext_id: str | None = None,
    landed_krw: int = 150000,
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
# Captured-structure HTML fixtures
# ---------------------------------------------------------------------------

def _mil_card(
    title: str,
    *,
    producer: str,
    href: str,
    options: list[str],
    shown_price: str,
    availability: str = "In Stock",
) -> str:
    opts = "".join(
        f'<option value="v{i}"{" selected" if i == 0 else ""}>{o.replace(" - ", "<!-- --> -<!-- --> <!-- -->")}</option>'
        for i, o in enumerate(options)
    )
    return (
        '<div class="ICTOOq_product-card-wrapper"><div class="zbyVWG_container " data-rbf="listing-product-card">'
        f'<a href="{href}" class="zbyVWG_image-link" data-rbf="listing-product-card-image-link"><img alt="{title}"/></a>'
        f'<div class="zbyVWG_name"><a href="{href}" class="typography_module_root zbyVWG_name-link" '
        f'data-rbf="listing-product-card-name-link">{title}</a></div>'
        '<div class="zbyVWG_details"><a href="/x.html" data-rbf="listing-product-card-region-link">Bordeaux</a>'
        f'<span> - </span><a href="/producer-x.html" data-rbf="listing-product-card-producer-link">{producer}</a></div>'
        f'<div class="zbyVWG_price"><div class="price_module_price" data-rbf="listing-product-card-price">'
        f'<div class="price_module_priceRow"><p class="price_module_amount">{shown_price}</p>'
        '<span class="price_module_ttcLabel">Incl. VAT</span></div>'
        f'<div class="price_module_subline"><span>({shown_price} / unit)</span></div></div></div>'
        f'<div class="zbyVWG_format-select"><select class="select_module_select" data-rbf="listing-product-card-format">{opts}</select></div>'
        f'<div class="zbyVWG_availability" data-rbf="listing-product-card-availability">'
        f'<span class="badge_dot_module"></span><span class="typography_module_paragraphMedium">{availability}</span></div>'
        '</div></div>'
    )


def millesima_fixture() -> str:
    return (
        "<html><body><div class='listing'>"
        + _mil_card(
            "Château Margaux 2000", producer="Château Margaux", href="/chateau-margaux-2000.html",
            options=["Bottle (75cL) - €1,690.00"], shown_price="€1,690.00",
        )
        + _mil_card(
            "Pavillon Rouge 2000", producer="Château Margaux", href="/pavillon-rouge-2000.html",
            options=["Bottle (75cL) - €340.00"], shown_price="€340.00",
        )
        + _mil_card(
            "Billecart-Salmon : Vintage 2013", producer="Billecart-Salmon",
            href="/champagne-billecart-salmon-vintage-2013.html",
            options=[
                "a box of 6 Bottles with their gift boxes (75cl) - €444.00",
                "1 Bottle (75cL) - €76.00",
                "Magnum (1.5L) - €151.00",
            ],
            shown_price="€444.00",
        )
        + _mil_card(
            "Billecart-Salmon : Vintage 2016", producer="Billecart-Salmon",
            href="/champagne-billecart-salmon-vintage-2016.html",
            options=["Magnum (1.5L) - €147.00"], shown_price="€147.00",
        )
        + _mil_card(
            "Château Mouton Rothschild 2000", producer="Château Mouton Rothschild",
            href="/chateau-mouton-rothschild-2000.html",
            options=["A case of 3 bottles - €6,450.00"], shown_price="€6,450.00",
        )
        + _mil_card(
            "Charles Heidsieck : Blanc des Millénaires 2006", producer="Charles Heidsieck",
            href="/champagne-charles-heidsieck-blanc-des-millenaires-2006.html",
            options=["Bottle in presentation case (75 cL) - €245.00"], shown_price="€245.00",
        )
        + "</div></body></html>"
    )


def _tan_card(
    title: str,
    *,
    brand: str,
    href: str,
    price_text: str,
    specs: list[str],
) -> str:
    spec_html = "".join(f"<span>{s}</span>" for s in specs)
    return (
        '<product-card class="product-card" data-image-style="bottle">'
        '<div class="product-card__main"><div class="product-card__details">'
        f'<span class="tw:card-brand">{brand}</span>'
        f'<h3><a href="{href}" class="product-card__link" ref="productCardLink">{title}</a></h3>'
        f'<span class="pc-specs tw:tabular-nums">{spec_html}</span>'
        f'<span data-product-price class="tw:text-xl tw:font-bold">{price_text}</span>'
        "</div></div></product-card>"
    )


def tannico_fixture() -> str:
    return (
        '<html><head><script>Shopify.currency = {"active":"EUR","rate":"1.0"};'
        "Shopify.country = \"IT\";</script></head><body><ul class='product-grid'>"
        + _tan_card(
            'Toscana Rosso IGT "Tignanello" 2023 - Tenuta Tignanello, Antinori',
            brand="Antinori", href="/it/products/tignanello-2023?_pos=1&_sid=abc&_ss=r",
            price_text="145,00 €", specs=["2023", "14%", "0,75 L"],
        )
        + _tan_card(
            "Champagne Brut Rosé - Billecart-Salmon (0.375l)",
            brand="Billecart-Salmon", href="/it/products/champagne-brut-rose-billecart-salmon-0-375l",
            price_text="50,00 €", specs=["NV", "12,5%", "0,375 L"],
        )
        + _tan_card(
            'Champagne Brut "Cristal" 2013 Magnum - Louis Roederer',
            brand="Louis Roederer", href="/it/products/champagne-brut-cristal-2013-magnum-louis-roederer",
            price_text="895,00 €", specs=["2013", "12%", "1,5 L"],
        )
        + _tan_card(
            'Champagne Brut Millésimé 2018 - Louis Roederer (astuccio deluxe)',
            brand="Louis Roederer", href="/it/products/champagne-brut-millesime-2018-louis-roederer-astuccio-deluxe",
            price_text="99,90 €", specs=["2018", "12,5%", "0,75 L"],
        )
        + _tan_card(
            "Champagne Brut Millésimé Vintage 2018 - Louis Roederer (Astuccio)",
            brand="Louis Roederer", href="/it/products/champagne-brut-millesime-vintage-2018-louis-roederer-astuccio",
            price_text="96,00 €", specs=["2018", "12,5%", "0,75 L"],
        )
        + _tan_card(
            'Bolgheri Sassicaia DOC "Sassicaia" 2023 - Tenuta San Guido',
            brand="Tenuta San Guido", href="/it/products/sassicaia-2023",
            price_text="$320.00", specs=["2023", "13,5%", "0,75 L"],
        )
        + "</ul></body></html>"
    )


# ---------------------------------------------------------------------------
# 1. Parsers (Millesima / Tannico)
# ---------------------------------------------------------------------------

def test_eur_amount_and_volume_helpers():
    assert parse_eur_amount("€1,690.00") == 1690.0
    assert parse_eur_amount("74,24 €") == 74.24
    assert parse_eur_amount("1.690,00 €") == 1690.0
    assert parse_eur_amount("$34.00") is None
    assert normalize_volume_cl("0,75 L") == 75.0
    assert normalize_volume_cl("75cL") == 75.0
    assert normalize_volume_cl("750 ml") == 75.0
    assert normalize_volume_cl("1.5L") == 150.0
    assert normalize_volume_cl("0.375l") == 37.5


def test_millesima_parser_selects_single_75cl_bottle_not_case_or_magnum():
    cards = parse_millesima_cards(millesima_fixture())
    assert len(cards) == 6
    by_title = {c["title"]: c for c in cards}

    margaux = by_title["Château Margaux 2000"]
    assert margaux["producer"] == "Château Margaux"
    assert margaux["vat_included"] is True
    assert millesima_single_bottle_price(margaux) == (1690.0, "Bottle (75cL)")

    # Shown price is the 6-bottle case (€444) — must pick "1 Bottle (75cL) - €76.00".
    bill_2013 = by_title["Billecart-Salmon : Vintage 2013"]
    assert bill_2013["shown_price_eur"] == 444.0
    assert millesima_single_bottle_price(bill_2013) == (76.0, "1 Bottle (75cL)")

    # Magnum-only and case-only cards have NO single 75cl bottle price.
    assert millesima_single_bottle_price(by_title["Billecart-Salmon : Vintage 2016"]) == (None, "")
    assert millesima_single_bottle_price(by_title["Château Mouton Rothschild 2000"]) == (None, "")

    # "Bottle in presentation case (75 cL)" is a single 75cl bottle (gift packaging).
    ch = by_title["Charles Heidsieck : Blanc des Millénaires 2006"]
    assert millesima_single_bottle_price(ch) == (245.0, "Bottle in presentation case (75 cL)")


def test_millesima_find_shop_match_exact_vintage_and_second_wine_guards():
    body = millesima_fixture()
    m = find_shop_match(
        body, "millesima", wine_name="Chateau Margaux 2000", producer="Chateau Margaux", vintage=2000
    )
    assert m is not None
    assert m["price_eur"] == 1690.0
    assert m["title"] == "Château Margaux 2000"
    assert m["url"] == "https://www.millesima.com/chateau-margaux-2000.html"

    # Second wine "Pavillon Rouge 2000" (same producer, same vintage) must never match.
    assert find_shop_match(
        body, "millesima", wine_name="Chateau Margaux 2000", producer="Chateau Margaux", vintage=2000
    )["title"] != "Pavillon Rouge 2000"

    # Exact-vintage guard: Billecart 2014 is not on the page (2013/2016 are).
    assert find_shop_match(
        body, "millesima", wine_name="Billecart-Salmon, Vintage 2014", producer="Billecart-Salmon", vintage=2014
    ) is None
    # 2013 matches and takes the single-bottle option price €76, not the €444 case.
    b13 = find_shop_match(
        body, "millesima", wine_name="Billecart-Salmon, Vintage 2013", producer="Billecart-Salmon", vintage=2013
    )
    assert b13 is not None and b13["price_eur"] == 76.0
    # 2016 only has a magnum → rejected by the 75cl format guard.
    assert find_shop_match(
        body, "millesima", wine_name="Billecart-Salmon, Vintage 2016", producer="Billecart-Salmon", vintage=2016
    ) is None
    # Mouton 2000 has only a 3-bottle case → rejected.
    assert find_shop_match(
        body, "millesima", wine_name="Chateau Mouton Rothschild 2000",
        producer="Chateau Mouton Rothschild", vintage=2000,
    ) is None


def test_tannico_parser_and_matcher_midrange_samples():
    body = tannico_fixture()
    cards = parse_tannico_cards(body)
    assert len(cards) == 6
    tig = cards[0]
    assert tig["producer"] == "Antinori"
    assert tig["price_eur"] == 145.0
    assert tig["year"] == 2023 and tig["volume_cl"] == 75.0
    assert tannico_single_bottle_ok(tig) is True

    # Half bottle, magnum and a USD-priced card are all rejected.
    assert tannico_single_bottle_ok(cards[1]) is False  # 0,375 L
    assert tannico_single_bottle_ok(cards[2]) is False  # 1,5 L Magnum
    assert cards[5]["price_eur"] is None  # "$320.00" is not EUR

    # 10~20만원 target sample: Tignanello 2023 (€145 → ex-VAT €118.85 → ~176k KRW).
    t = find_shop_match(
        body, "tannico",
        wine_name="Antinori, Tignanello Toscana IGT 2023", producer="Antinori", vintage=2023,
    )
    assert t is not None
    assert t["price_eur"] == 145.0
    assert t["url"] == "https://www.tannico.it/it/products/tignanello-2023"

    # Same wine with packaging suffix "(astuccio deluxe)" still matches; the cheaper of the
    # two packaging variants (€96.00) is chosen; URL drops _pos/_sid tracking params.
    r = find_shop_match(
        body, "tannico",
        wine_name="Louis Roederer, Champagne Brut Millesime 2018",
        producer="Louis Roederer", vintage=2018,
    )
    assert r is not None
    assert r["price_eur"] == 96.0
    assert "?" not in r["url"]
    # Wrong vintage (1990) → no match.
    assert find_shop_match(
        body, "tannico",
        wine_name="Louis Roederer, Cristal Brut Champagne 1990",
        producer="Louis Roederer", vintage=1990,
    ) is None


def test_retail_matcher_rejects_other_producer_and_accepts_appellation_extra():
    # Live Tannico card: producer is another estate (Vietti vs Burlotto), same cuvée & vintage.
    ok, reason, _ = retail_candidate_matches(
        wine_name="G.B. Burlotto, Barolo Monvigliero 2019", producer="G.B. Burlotto", vintage=2019,
        candidate_title="Barolo Monvigliero DOCG 2019 - Vietti", candidate_producer="Vietti",
    )
    assert ok is False and reason == "producer_mismatch"

    ok, reason, _ = retail_candidate_matches(
        wine_name="G.B. Burlotto, Barolo Monvigliero 2019", producer="G.B. Burlotto", vintage=2019,
        candidate_title="Barolo Monvigliero DOCG 2019 - G.B. Burlotto", candidate_producer="G.B. Burlotto",
    )
    assert ok is True, reason

    # Appellation/estate words added by the shop title are allowed ("Toscana", "Tenuta").
    ok, reason, overlap = retail_candidate_matches(
        wine_name="Antinori, Tignanello 2023", producer="Antinori", vintage=2023,
        candidate_title='Toscana Rosso IGT "Tignanello" 2023 - Tenuta Tignanello, Antinori',
        candidate_producer="Antinori", candidate_year=2023,
    )
    assert ok is True and overlap >= 0.75, reason

    # A candidate cuvée word not in our name rejects the card ("Late Release", "Collection").
    ok, reason, _ = retail_candidate_matches(
        wine_name="Louis Roederer, Cristal Brut Champagne 2008", producer="Louis Roederer", vintage=2008,
        candidate_title="Louis Roederer : Cristal Late Release 2008", candidate_producer="Louis Roederer",
    )
    assert ok is False and reason.startswith("extra_tokens")

    ok, reason, _ = retail_candidate_matches(
        wine_name="Charles Heidsieck, Blanc des Millénaires 2006", producer="Charles Heidsieck", vintage=2006,
        candidate_title="Charles Heidsieck : Blanc des Millénaires Collection Crayères 2006",
        candidate_producer="Charles Heidsieck",
    )
    assert ok is False and reason.startswith("extra_tokens")

    # Rosé vs non-rosé is rejected by is_cuvee_compatible.
    ok, reason, _ = retail_candidate_matches(
        wine_name="Louis Roederer, Cristal Brut Champagne 2014", producer="Louis Roederer", vintage=2014,
        candidate_title='Champagne Brut Rosè "Cristal" 2014 - Louis Roederer', candidate_producer="Louis Roederer",
    )
    assert ok is False and reason == "cuvee_incompatible"


def test_clean_retail_query_strips_vintage_and_korean():
    q = clean_retail_query("Domaine Leroy, Vosne-Romanee 1er cru 'Les Beaux Monts' 2011", "Domaine Leroy")
    assert "2011" not in q and "Leroy" in q and "Beaux Monts" in q
    assert clean_retail_query("Château Margaux 2000", "Château Margaux") == "Château Margaux"
    assert clean_retail_query("와인", "도멘") == ""


# ---------------------------------------------------------------------------
# 2. 403 / challenge / non-EUR safety
# ---------------------------------------------------------------------------

def test_403_pauses_shop_immediately_and_no_retry():
    class _Resp:
        status_code = 403
        text = ""

    class _Client:
        def __init__(self):
            self.calls = 0

        async def get(self, url, **kwargs):
            self.calls += 1
            return _Resp()

    client = _Client()
    assert asyncio.run(fetch_shop_search(client, "millesima", "Chateau Margaux")) is None
    assert client.calls == 1
    assert shop_paused("millesima") is True
    assert shop_paused("tannico") is False
    assert eu_mod.EU_RETAIL_STATS["millesima_http_403"] == 1
    # Politely stopped: no further requests to that shop.
    assert asyncio.run(fetch_shop_search(client, "millesima", "Chateau Margaux")) is None
    assert client.calls == 1
    assert eu_mod.EU_RETAIL_STATS["millesima_skipped_paused"] >= 1


def test_cloudflare_challenge_page_pauses_and_non_eur_tannico_is_rejected():
    class _Resp:
        def __init__(self, text, status_code=200):
            self.status_code = status_code
            self.text = text

    class _Client:
        def __init__(self, text):
            self.text = text

        async def get(self, url, **kwargs):
            return _Resp(self.text)

    challenge = "<html><head><title>Verifying your connection...</title></head></html>"
    assert asyncio.run(fetch_shop_search(_Client(challenge), "tannico", "Sassicaia")) is None
    assert shop_paused("tannico") is True
    assert eu_mod.EU_RETAIL_STATS["tannico_challenge"] == 1

    reset_eu_retail_state()
    # Tannico from a US IP answers USD (Shopify.currency active USD) → rejected, never used.
    usd_page = '<html><script>Shopify.currency = {"active":"USD","rate":"1.089"};</script>...</html>'
    assert asyncio.run(fetch_shop_search(_Client(usd_page), "tannico", "Sassicaia")) is None
    assert eu_mod.EU_RETAIL_STATS["tannico_currency_USD"] == 1
    assert shop_paused("tannico") is False


# ---------------------------------------------------------------------------
# 3. Sync storage policy + overseas_sync round trip
# ---------------------------------------------------------------------------

def test_run_eu_retail_sync_fills_only_unpriced_targets_with_vat_removed(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch, "v10_sync.db")
    fx = {"USD": 1400.0, "EUR": 1520.0}

    with db_mod.get_conn(db_path) as conn:
        cheap = _insert_wine_with_offer(
            conn, wine_key="chateau-margaux-2000", canonical_name="Chateau Margaux 2000",
            english_name="Chateau Margaux 2000", producer="Chateau Margaux", vintage=2000,
            landed_krw=250000, list_price_fx=180.0,
        )
        vivino_priced = _insert_wine_with_offer(
            conn, wine_key="vivino-priced-2000", canonical_name="Vivino Priced Wine 2000",
            vintage=2000, landed_krw=200000, list_price_fx=150.0,
            vivino_price_usd=500.0, vivino_market_country="US",
            fair_price_krw=700000, fair_price_source="vivino_api_median", fair_price_confidence="high",
        )
        too_expensive = _insert_wine_with_offer(
            conn, wine_key="expensive-2000", canonical_name="Expensive Wine 2000",
            vintage=2000, landed_krw=1500000, list_price_fx=1100.0,
        )
        already_idealwine = _insert_wine_with_offer(
            conn, wine_key="idealwine-2000", canonical_name="Auction Wine 2000",
            vintage=2000, landed_krw=900000, list_price_fx=650.0,
            vivino_price_usd=800.0, vivino_market_country="EU",
            fair_price_krw=1120000, fair_price_source="idealwine_eu", fair_price_confidence="low",
        )
        nv_wine = _insert_wine_with_offer(
            conn, wine_key="nv-wine", canonical_name="Chateau Margaux NV",
            vintage=None, is_nv=1, landed_krw=150000, list_price_fx=100.0,
        )

    queries: list[tuple[str, str]] = []

    async def fake_search(client, shop, query):
        queries.append((shop, query))
        return millesima_fixture() if shop == "millesima" else tannico_fixture()

    monkeypatch.setattr(eu_mod, "fetch_shop_search", fake_search)

    res = asyncio.run(run_eu_retail_sync(limit=20, fx_rates=fx))
    assert res["status"] == "ok"
    assert res["priced"] == 1
    assert res["candidates"] == 1  # only the cheap unpriced wine is a target
    assert [q[0] for q in queries] == ["millesima", "tannico"]  # both shops queried once
    assert "Chateau Margaux" in queries[0][1] and "2000" not in queries[0][1]
    assert res["matched_by_shop"] == {"millesima": 1}  # Tannico fixture has no Margaux card

    with db_mod.get_conn(db_path) as conn:
        r = conn.execute(
            "SELECT vivino_price_usd, vivino_price_krw, vivino_market_country, vivino_price_basis, "
            "fair_price_krw, fair_price_source, fair_price_confidence, benchmark_sources_json "
            "FROM wines WHERE id = ?", (cheap,),
        ).fetchone()
        # €1,690 incl. French VAT 20% → €1,408.33 ex-VAT → ×1520/1400 = $1,529.04
        assert r["vivino_price_usd"] == 1529.04
        assert r["vivino_market_country"] == "EU"
        assert r["fair_price_source"] == "millesima_eu"
        assert r["fair_price_confidence"] == "medium"
        assert r["fair_price_krw"] == int(round(1529.04 * 1400.0))
        assert "eu_retail_eur" in r["vivino_price_basis"]
        assert "€1,690.00" in r["vivino_price_basis"] and "VAT 20% 포함" in r["vivino_price_basis"]
        assert "세전 €1,408.33" in r["vivino_price_basis"]
        srcs = json.loads(r["benchmark_sources_json"])
        assert srcs[0]["shop"] == "millesima" and srcs[0]["price_eur"] == 1690.0
        assert srcs[0]["price_eur_ex_vat"] == 1408.33

        # Rescored offer uses the retail benchmark at medium confidence (not low like auction).
        offer = conn.execute(
            "SELECT benchmark_krw, benchmark_source, score_breakdown_json FROM offers WHERE wine_id = ?",
            (cheap,),
        ).fetchone()
        assert offer["benchmark_source"] == "millesima_eu"
        assert offer["benchmark_krw"] == int(round(1529.04 * 1400.0))
        assert json.loads(offer["score_breakdown_json"])["price_confidence"] == "medium"

        # Existing overseas prices and out-of-range/NV wines are untouched.
        v = conn.execute("SELECT vivino_price_usd, fair_price_source FROM wines WHERE id = ?", (vivino_priced,)).fetchone()
        assert (v["vivino_price_usd"], v["fair_price_source"]) == (500.0, "vivino_api_median")
        e = conn.execute("SELECT vivino_price_usd, fair_price_source FROM wines WHERE id = ?", (too_expensive,)).fetchone()
        assert (e["vivino_price_usd"], e["fair_price_source"]) == (None, None)
        iw = conn.execute("SELECT vivino_price_usd, fair_price_source FROM wines WHERE id = ?", (already_idealwine,)).fetchone()
        assert (iw["vivino_price_usd"], iw["fair_price_source"]) == (800.0, "idealwine_eu")
        nv = conn.execute("SELECT vivino_price_usd FROM wines WHERE id = ?", (nv_wine,)).fetchone()
        assert nv["vivino_price_usd"] is None


def test_run_eu_retail_sync_consensus_across_two_shops(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch, "v10_consensus.db")
    fx = {"USD": 1400.0, "EUR": 1520.0}
    with db_mod.get_conn(db_path) as conn:
        wid = _insert_wine_with_offer(
            conn, wine_key="luis-roederer-millesime-2018", canonical_name="Louis Roederer Brut Millesime 2018",
            english_name="Louis Roederer, Champagne Brut Millesime 2018", producer="Louis Roederer",
            vintage=2018, landed_krw=150000, list_price_fx=110.0,
        )

    async def fake_search(client, shop, query):
        return millesima_fixture() if shop == "millesima" else tannico_fixture()

    monkeypatch.setattr(eu_mod, "fetch_shop_search", fake_search)
    # Only Tannico has this wine in the fixtures → add a Millesima card for the same wine?
    # Instead test combine_quotes directly for consensus, and single-shop here (Tannico).
    res = asyncio.run(run_eu_retail_sync(limit=5, fx_rates=fx))
    assert res["priced"] == 1
    with db_mod.get_conn(db_path) as conn:
        r = conn.execute(
            "SELECT vivino_price_usd, fair_price_source, fair_price_confidence, vivino_market_country "
            "FROM wines WHERE id = ?", (wid,),
        ).fetchone()
        # Tannico €96.00 incl. Italian VAT 22% → €78.69 ex-VAT → $85.43
        assert r["fair_price_source"] == "tannico_eu"
        assert r["fair_price_confidence"] == "medium"
        assert r["vivino_price_usd"] == 85.43
        assert r["vivino_market_country"] == "EU"

    def _q(shop, usd, krw):
        return EuRetailQuote(
            shop=shop, title="t", producer="p", vintage=2018, price_eur=usd, vat_rate=0.2,
            price_eur_ex_vat=usd, price_usd=usd, price_krw=krw,
            url="https://x", match_score=1.0, basis="b",
        )

    near = combine_quotes([_q("millesima", 85.0, 119000), _q("tannico", 90.0, 126000)], 2018)
    assert near["source"] == "eu_retail_consensus"
    assert near["confidence"] == "high"
    assert near["price_usd"] == 87.5
    far = combine_quotes([_q("millesima", 60.0, 84000), _q("tannico", 140.0, 196000)], 2018)
    assert far["source"] == "millesima_eu"  # cheaper (conservative) quote, medium confidence
    assert far["confidence"] == "medium"
    assert far["price_usd"] == 60.0


def test_retail_sync_protects_existing_vivino_in_export_import_roundtrip(tmp_path, monkeypatch):
    db1 = _init_temp_db(tmp_path, monkeypatch, "v10_src.db")
    fx = {"USD": 1400.0, "EUR": 1520.0}
    with db_mod.get_conn(db1) as conn:
        _insert_wine_with_offer(
            conn, wine_key="chateau-margaux-2000", canonical_name="Chateau Margaux 2000",
            english_name="Chateau Margaux 2000", producer="Chateau Margaux", vintage=2000,
            landed_krw=400000, list_price_fx=300.0,
        )

    async def fake_search(client, shop, query):
        return millesima_fixture() if shop == "millesima" else tannico_fixture()

    monkeypatch.setattr(eu_mod, "fetch_shop_search", fake_search)
    asyncio.run(run_eu_retail_sync(limit=5, fx_rates=fx, shops=["millesima"]))
    with db_mod.get_conn(db1) as conn:
        payload = export_overseas(conn)
    assert payload["priced"] == 1
    entry = payload["wines"]["chateau-margaux-2000"]
    assert entry["fair_price_source"] == "millesima_eu"
    assert entry["vivino_market_country"] == "EU"
    assert entry["fair_price_confidence"] == "medium"
    assert entry["vivino_price_usd"] == 1529.04

    # Import into a fresh DB with no price: the retail benchmark fills it.
    db2 = _init_temp_db(tmp_path, monkeypatch, "v10_dst.db")
    with db_mod.get_conn(db2) as conn:
        _insert_wine_with_offer(
            conn, wine_key="chateau-margaux-2000", canonical_name="Chateau Margaux 2000",
            english_name="Chateau Margaux 2000", vintage=2000, landed_krw=400000,
        )
        res = import_overseas(conn, payload)
        assert res["priced"] == 1
        r = conn.execute(
            "SELECT vivino_price_usd, fair_price_source, vivino_market_country FROM wines "
            "WHERE wine_key = 'chateau-margaux-2000'"
        ).fetchone()
        assert (r["vivino_price_usd"], r["fair_price_source"], r["vivino_market_country"]) == (
            1529.04, "millesima_eu", "EU",
        )

    # Import must NOT overwrite an existing Vivino US api median.
    db3 = _init_temp_db(tmp_path, monkeypatch, "v10_dst_priced.db")
    with db_mod.get_conn(db3) as conn:
        _insert_wine_with_offer(
            conn, wine_key="chateau-margaux-2000", canonical_name="Chateau Margaux 2000",
            vintage=2000, landed_krw=400000, vivino_price_usd=900.0, vivino_market_country="US",
            fair_price_source="vivino_api_median", fair_price_confidence="high",
        )
        res3 = import_overseas(conn, payload)
        assert res3["priced"] == 0
        r3 = conn.execute(
            "SELECT vivino_price_usd, fair_price_source FROM wines WHERE wine_key = 'chateau-margaux-2000'"
        ).fetchone()
        assert (r3["vivino_price_usd"], r3["fair_price_source"]) == (900.0, "vivino_api_median")


# ---------------------------------------------------------------------------
# 4. Vivino ID discovery must survive a 403 pause in the price stage
# ---------------------------------------------------------------------------

def test_early_search_id_discovery_runs_before_price_batches_despite_403_pause(tmp_path, monkeypatch):
    db_path = _init_temp_db(tmp_path, monkeypatch, "v10_ids.db")
    with db_mod.get_conn(db_path) as conn:
        w1 = _insert_wine_with_offer(
            conn, wine_key="idless-wine-a-2015", canonical_name="Domaine Example Cuvée A 2015",
            english_name="Domaine Example Cuvee A 2015", vintage=2015,
            landed_krw=150000, list_price_fx=90.0,
        )
        w2 = _insert_wine_with_offer(
            conn, wine_key="idless-wine-b-2016", canonical_name="Domaine Example Cuvée B 2016",
            english_name="Domaine Example Cuvee B 2016", vintage=2016,
            landed_krw=140000, list_price_fx=85.0,
        )

    monkeypatch.setattr(pip_mod, "get_cached_fx_rates", lambda: {"USD": 1400.0, "EUR": 1520.0})

    async def fake_store_page(client, store_code, url):
        return EnrichmentData()

    monkeypatch.setattr(pip_mod, "extract_store_page_metadata", fake_store_page)

    search_calls: list[str] = []

    async def fake_search(client, english_name, vintage, country_hint, fx_rates, producer=None, **kw):
        search_calls.append(english_name)
        wid = 111111 if "A" in english_name else 222222
        data = EnrichmentData(
            vivino_wine_id=wid,
            vivino_url=f"https://www.vivino.com/w/{wid}",
            vivino_vintage_id=wid + 1,
            vivino_vintages={int(vintage): wid + 1},
            vivino_rating=4.5,
        )
        return data, None

    monkeypatch.setattr(pip_mod, "fetch_vivino_enrichment", fake_search)

    async def fake_price_batches(client, vintage_ids, fx_rates):
        # Simulate Vivino's WAF refusing every price request in this run.
        for _ in range(3):
            enr_mod._note_vivino_refusal(403)
        return {}, None

    monkeypatch.setattr(pip_mod, "fetch_vivino_batch_prices", fake_price_batches)

    res = asyncio.run(
        pip_mod.run_vivino_two_stage_sync(
            harvest_store_limit=0, wine_page_limit=0, search_limit=6, price_batches=2
        )
    )
    assert vivino_paused() is True
    # Early ID discovery (first third of the search budget: 6 // 3 = 2) ran BEFORE the price
    # batches were refused, so the run still matched IDs instead of losing everything.
    assert res["searches_run"] == 2
    assert res["search_matched"] == 2
    assert len(search_calls) == 2

    with db_mod.get_conn(db_path) as conn:
        a = conn.execute("SELECT vivino_wine_id, vivino_vintage_id, vivino_url FROM wines WHERE id = ?", (w1,)).fetchone()
        b = conn.execute("SELECT vivino_wine_id, vivino_vintage_id, vivino_url FROM wines WHERE id = ?", (w2,)).fetchone()
    assert a["vivino_wine_id"] == 111111 and a["vivino_vintage_id"] == 111112
    assert b["vivino_wine_id"] == 222222 and b["vivino_vintage_id"] == 222223
    assert a["vivino_url"] and b["vivino_url"]


def test_build_eu_retail_basis_shows_vat_and_exvat_amounts():
    basis = build_eu_retail_basis("millesima", "Château Margaux 2000", 1690.0, 0.20, 1408.33, 1529.04, 2000)
    assert basis.startswith("eu_retail_eur")
    assert "Millesima" in basis and "€1,690.00" in basis and "VAT 20% 포함" in basis
    assert "세전 €1,408.33" in basis and "$1,529.04" in basis and "75cl 1병" in basis
