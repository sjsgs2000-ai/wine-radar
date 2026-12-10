"""퍼플러 (purpler.co.kr) collector: collection index → paged lists → RawOffers."""

from __future__ import annotations

import asyncio

import httpx

from app.collectors import get_collector
from app.collectors import purpler as purpler_mod
from app.services.normalizer import normalize_wine


def _item(vid, *, price=188020, orig=205140, sold=False, year=2018, wine_id=68997):
    return {
        "wineId": wine_id, "vintageId": vid, "producerName": "Thomas Morey", "producerTitle": "",
        "name": "Morgeot Chassagne-Montrachet Premier Cru", "country": "France",
        "subRegion": "Chassagne-Montrachet", "classification": "Premier Cru", "colour": "White",
        "wineType": "Still", "vintageYear": year, "vintagePrice": price,
        "vintageOriginalPrice": orig, "isSoldOut": sold, "imageUrl": "https://img/x.png",
    }


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/collection/main":
        return httpx.Response(200, json={
            "mainCollections": [{"collectionId": 1, "isEnable": True}],
            "quickLinks": [{"collectionId": 1, "isEnable": True}, {"collectionId": 2, "isEnable": True}],
            "banners": [{"collectionId": 3, "isEnable": False}],
        })
    if path == "/api/collection/1/list":
        page = int(request.url.params["page"])
        items = [_item(10)] if page == 1 else [_item(11, sold=True, year=2019)]
        return httpx.Response(200, json={"data": {"wineWithVintages": items}, "pagination": {"page": page, "pageCount": 2}})
    if path == "/api/collection/2/list":
        # duplicate vintage 10 and an unpriced vintage are skipped
        return httpx.Response(200, json={"data": {"wineWithVintages": [_item(10), _item(12, price=0)]}, "pagination": {"pageCount": 1}})
    raise AssertionError(f"unexpected request {request.url}")


def test_purpler_collector_parses_collections(monkeypatch):
    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(purpler_mod.httpx, "AsyncClient", fake_client)
    offers = asyncio.run(get_collector("purpler").fetch_offers(0))

    assert [o.external_id for o in offers] == ["10", "11"]
    first, second = offers
    assert first.raw_title == "Thomas Morey Morgeot Chassagne-Montrachet Premier Cru 2018"
    assert first.currency == "KRW" and first.list_price_fx == 188020 and first.regular_price_fx == 205140
    assert first.in_stock and not second.in_stock
    assert first.url == "https://www.purpler.co.kr/products/68997?vintageId=10"
    assert first.vendor == "Thomas Morey"

    n = normalize_wine(first.raw_title, vendor=first.vendor, raw_type=first.raw_type,
                       body_text=first.body_text, tags=first.tags, store_code="purpler")
    assert (n.country, n.region, n.vintage) == ("France", "Burgundy", 2018)
    assert n.producer == "Thomas Morey"
