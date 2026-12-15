"""US wine shop product lists as an overseas benchmark."""
import sqlite3

from app.services.domestic_prices import is_cuvee_compatible
from app.services.overseas_shops import (
    OVERSEAS_SHOPS,
    combine_overseas_usd,
    match_overseas_shops,
    parse_shop_product,
    summarise_shop_prices,
)

SHOP = OVERSEAS_SHOPS[0]


def _product(title, price="100.00", ptype="Wine", available=True, vtitle="Default Title"):
    return {
        "id": 1, "title": title, "product_type": ptype, "vendor": "", "handle": "x",
        "variants": [{"title": vtitle, "price": price, "available": available}],
    }


def test_parse_keeps_single_bottles_of_wine_only():
    row = parse_shop_product(SHOP, _product("Chateau Latour: Pauillac, Premier Cru Classe 2019", "749.95"))
    assert row[4] == 2019 and row[5] == 749.95 and row[6].endswith("/products/x")
    assert parse_shop_product(SHOP, _product("Blanton's Bourbon", ptype="Spirits")) is None
    assert parse_shop_product(SHOP, _product("Opus One 2019 1.5L")) is None
    assert parse_shop_product(SHOP, _product("Sauzet Puligny 2022 375ml")) is None
    assert parse_shop_product(SHOP, _product("Opus One 2019", available=False)) is None
    # "&" belongs to many producer names
    assert parse_shop_product(SHOP, _product("Moet & Chandon Imperial Brut")) is not None


def test_bordeaux_classification_is_not_a_tier_and_pradikat_is():
    assert is_cuvee_compatible("Chateau Latour 2019", "Chateau Latour: Pauillac, Premier Cru Classe 2019")
    assert not is_cuvee_compatible("Prum Wehlener Sonnenuhr Spatlese", "Prum Wehlener Sonnenuhr Kabinett")


def _catalog(rows):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE overseas_shop_catalog (shop TEXT, item_id TEXT, title TEXT, vendor TEXT, vintage INTEGER,"
        " price_usd REAL, url TEXT, synced_at TEXT)"
    )
    conn.executemany("INSERT INTO overseas_shop_catalog VALUES (?,?,?,?,?,?,?,'now')", rows)
    return conn


def test_match_prefers_same_vintage_and_respects_colour():
    conn = _catalog([
        ("primoliquors", "1", "Chateau Smith Haut Lafitte Pessac Leognan Blanc 2020 750ml", None, 2020, 199.99, "u1"),
        ("primoliquors", "2", "Chateau Smith Haut Lafitte Pessac Leognan 2020 750ml", None, 2020, 149.99, "u2"),
        ("sothebys", "3", "Chateau Smith Haut Lafitte: Pessac-Leognan 2018", None, 2018, 139.0, "u3"),
    ])
    picks = match_overseas_shops(
        conn, english_name="Chateau Smith Haut Lafitte", producer=None, vintage=2020, wine_type="Red"
    )
    assert {p.item_id for p in picks} == {"2", "3"}
    usd, conf, note = summarise_shop_prices(picks, 2020)
    assert usd == round((149.99 + 139.0) / 2, 2) and conf == "medium" and "2020" in note


def test_nearby_vintage_only_is_low():
    conn = _catalog([("primoliquors", "1", "Chateau Haut Brion Pessac Leognan 2009 750ml", None, 2009, 1499.99, "u")])
    picks = match_overseas_shops(conn, english_name="Chateau Haut-Brion", producer=None, vintage=2011)
    usd, conf, _ = summarise_shop_prices(picks, 2011)
    assert usd == 1499.99 and conf == "low"


def test_combine_with_vivino():
    assert combine_overseas_usd(100.0, "medium", 120.0, "medium") == (110.0, "high", "vivino+shops")
    assert combine_overseas_usd(100.0, "medium", 300.0, "medium") == (100.0, "medium", "vivino")
    assert combine_overseas_usd(100.0, "high", 150.0, "low") == (100.0, "high", "vivino")
    assert combine_overseas_usd(None, None, 150.0, "low") == (150.0, "low", "shops")
    assert combine_overseas_usd(None, None, None, None) == (None, None, "")


def test_listing_naming_another_wine_is_rejected():
    conn = _catalog([
        ("primoliquors", "1", "Chateau Cos d Estournel G d Estournel Medoc 2016 750ml", None, 2016, 49.99, "u"),
        ("primoliquors", "2", "Marchesi Antinori Tenuta Guado al Tasso Il Bruciato Bolgheri 750ml", None, None, 32.99, "u"),
        ("shawnfinewine", "3", "Kistler, Chardonnay, Sonoma Mountain, Sonoma County, California 2021", None, 2021, 99.99, "u"),
    ])
    assert match_overseas_shops(conn, english_name="Chateau Cos d'Estournel Blanc", producer=None, vintage=2016) == []
    assert match_overseas_shops(
        conn, english_name="Antinori, Tenuta Guado al Tasso Cont'Ugo Bolgheri", producer=None, vintage=2018
    ) == []
    got = match_overseas_shops(conn, english_name="Kistler Sonoma Mountain Chardonnay", producer="Kistler", vintage=2021)
    assert [p.item_id for p in got] == ["3"]


def test_old_vintage_needs_the_same_year():
    conn = _catalog([("sothebys", "1", "Chateau Lafite Rothschild: Pauillac, Premier Cru Classe 1982", None, 1982, 2295.0, "u")])
    assert match_overseas_shops(conn, english_name="Chateau Lafite Rothschild", producer=None, vintage=1984) == []
    assert len(match_overseas_shops(conn, english_name="Chateau Lafite Rothschild", producer=None, vintage=1982)) == 1
