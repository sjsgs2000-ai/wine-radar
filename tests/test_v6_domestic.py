"""Domestic market sources: matcher, 비노봇 catalogue, 데일리샷 parsing, vintage pick."""
import json
import sqlite3

from app.services.domestic_market import (
    MarketPrice,
    _dailyshot_results,
    _pick_by_vintage,
    _vinobot_row,
    _year,
    match_vinobot,
)
from app.services.domestic_prices import name_match_score


def test_year_parsing():
    assert _year("Opus One 2019") == 2019
    assert _year("페트뤼스 13", two_digit_suffix=True) == 2013
    assert _year("샤토 마고 98", two_digit_suffix=True) == 1998
    assert _year("페트뤼스 13") is None
    assert _year("2.5L", two_digit_suffix=True) is None


def test_matcher_rejects_wrong_cuvee_and_colour():
    # Same producer, different cuvée → no match
    assert name_match_score("Gaja Sperss Langhe", None, "Gaja Dagromis Barolo", "", producer="Gaja") == 0
    # Rouge vs blanc of one producer → no match
    assert name_match_score("Bruno Clair Marsannay Rouge", None, "Bruno Clair Marsannay Blanc", "", producer="Bruno Clair") == 0
    # Generic-only names never match
    assert name_match_score("Cabernet Sauvignon", None, "Cabernet Sauvignon Reserve", "") == 0
    # Same wine → match
    assert name_match_score("Chateau Pontet-Canet Pauillac", None, "Chateau Pontet Canet", "") > 0.5


def test_vintage_pick_prefers_same_then_near():
    a = MarketPrice(source="x", item_id="1", title="a", price_krw=100, url="", vintage=2019)
    b = MarketPrice(source="x", item_id="2", title="b", price_krw=200, url="", vintage=2017)
    c = MarketPrice(source="x", item_id="3", title="c", price_krw=300, url="", vintage=2001)
    assert _pick_by_vintage([(1.0, a), (1.0, b)], 2019) == [a]
    assert _pick_by_vintage([(1.0, b), (1.0, c)], 2018) == [b]
    assert _pick_by_vintage([(1.0, c)], 2018) == []


def test_vinobot_row_and_match():
    row = _vinobot_row({
        "id": 7, "title": {"rendered": "오퍼스 원 19"}, "wine_eng_name": ["Opus One"],
        "wine_producer": ["Opus One Winery"], "awine_price": ["690000"], "link": "https://vino-bot.com/wine/7",
    })
    assert row[0] == 7 and row[4] == 690000
    assert _vinobot_row({"id": 8, "title": {"rendered": "x"}, "awine_price": ["0"]}) is None

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE vinobot_catalog (id INTEGER PRIMARY KEY, title TEXT, eng_name TEXT, producer TEXT,"
        " price_krw INTEGER, price_updated TEXT, url TEXT, synced_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO vinobot_catalog VALUES (?,?,?,?,?,?,?,'now')",
        [
            row,
            (9, "오퍼스 원 15", "Opus One", "Opus One Winery", 750000, None, "u9"),
            (10, "오버추어 바이 오퍼스 원", "Overture", "Opus One Winery", 250000, None, "u10"),
        ],
    )
    got = match_vinobot(conn, english_name="Opus One", korean_name=None, producer="Opus One Winery", vintage=2019)
    assert [m.price_krw for m in got] == [690000]
    assert got[0].vintage == 2019


def test_dailyshot_next_data_parsing():
    data = {"props": {"pageProps": {"dehydratedState": {"queries": [
        {"state": {"data": {"pages": [{"results": [{"id": 1, "name": "오퍼스 원", "price": 650000}]}]}}},
        {"state": {"data": {"other": 1}}},
    ]}}}}
    page = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'
    assert _dailyshot_results(page) == [{"id": 1, "name": "오퍼스 원", "price": 650000}]
    assert _dailyshot_results("<html></html>") == []
