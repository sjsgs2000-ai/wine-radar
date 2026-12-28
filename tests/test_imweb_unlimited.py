"""Imweb (vinolution.co.kr) collector: max_items=0 means unlimited, not zero items."""
from __future__ import annotations

import asyncio

import httpx

from app.collectors import get_collector
from app.collectors import imweb as imweb_mod


def _page(idx_from: int, count: int) -> str:
    cards = "".join(
        f"""
        <div class="shop-item">
          <a href="/shop_view/?idx={idx}"><img src="/img/{idx}.jpg"></a>
          <div class="item-detail"><h2>Chateau Test {idx}</h2></div>
          <span class="price">120,000원</span>
        </div>
        """
        for idx in range(idx_from, idx_from + count)
    )
    return f"<html><body>{cards}</body></html>"


def test_imweb_max_items_zero_is_unlimited(monkeypatch):
    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=_page(100, 3))

        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(imweb_mod.httpx, "AsyncClient", fake_client)
    collector = get_collector("vinolution")

    unlimited = asyncio.run(collector.fetch_offers(0))
    assert [o.external_id for o in unlimited] == ["100", "101", "102"]

    limited = asyncio.run(collector.fetch_offers(1))
    assert [o.external_id for o in limited] == ["100"]
