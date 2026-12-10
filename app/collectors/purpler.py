"""Collector for purpler.co.kr (퍼플러, 와인 구매대행).

The site is a Next.js front end over a public JSON API at api.purpler.co.kr.
Every priced wine vintage on sale is listed in the site's collections
(/collection/main → /collection/{id}/list). Prices are in KRW and already
include taxes and shipping ("세금과 배송비가 모두 포함").
"""

from __future__ import annotations

import logging

import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)

API_BASE = "https://api.purpler.co.kr/api"
SITE_BASE = "https://www.purpler.co.kr"
PAGE_SIZE = 100


class PurplerCollector(BaseCollector):
    async def fetch_offers(self, max_items: int = 1000) -> list[RawOffer]:
        unlimited = max_items <= 0
        offers: dict[str, RawOffer] = {}
        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            try:
                resp = await client.get(f"{API_BASE}/collection/main")
                resp.raise_for_status()
                main = resp.json()
            except Exception as exc:
                logger.warning("[purpler] collection index error: %s", exc)
                return []

            collection_ids: list[int] = []
            for key in ("mainCollections", "quickLinks", "banners"):
                for entry in main.get(key) or []:
                    cid = entry.get("collectionId")
                    if cid and entry.get("isEnable", True) and cid not in collection_ids:
                        collection_ids.append(int(cid))

            for cid in collection_ids:
                page = 1
                while True:
                    try:
                        r = await client.get(
                            f"{API_BASE}/collection/{cid}/list",
                            params={"page": page, "pageSize": PAGE_SIZE},
                        )
                        r.raise_for_status()
                        payload = r.json()
                    except Exception as exc:
                        logger.warning("[purpler] collection %s page %d error: %s", cid, page, exc)
                        break
                    data = payload.get("data") or {}
                    for item in data.get("wineWithVintages") or []:
                        offer = self._parse_item(item)
                        if offer and offer.external_id not in offers:
                            offers[offer.external_id] = offer
                    page_count = int((payload.get("pagination") or {}).get("pageCount") or 1)
                    if page >= page_count:
                        break
                    page += 1
                if not unlimited and len(offers) >= max_items:
                    break

        result = list(offers.values())
        return result if unlimited else result[:max_items]

    def _parse_item(self, item: dict) -> RawOffer | None:
        try:
            price = float(item.get("vintagePrice") or 0)
        except (TypeError, ValueError):
            return None
        vintage_id = item.get("vintageId")
        wine_id = item.get("wineId")
        if price <= 0 or not vintage_id or not wine_id:
            return None

        producer = " ".join(
            p for p in (str(item.get("producerTitle") or "").strip(), str(item.get("producerName") or "").strip()) if p
        )
        name = str(item.get("name") or "").strip()
        year = item.get("vintageYear")
        parts = [producer, name]
        if year and str(year) not in name:
            parts.append(str(year))
        title = " ".join(p for p in parts if p).strip()
        if not title:
            return None

        regular = None
        try:
            orig = float(item.get("vintageOriginalPrice") or 0)
            if orig > price:
                regular = orig
        except (TypeError, ValueError):
            pass

        geo = " · ".join(
            str(p) for p in (item.get("country"), item.get("subRegion"), item.get("classification")) if p
        )
        raw_type = " ".join(str(p) for p in (item.get("colour"), item.get("wineType")) if p) or None
        return RawOffer(
            store_code=self.config.code,
            external_id=str(vintage_id),
            raw_title=title,
            url=f"{SITE_BASE}/products/{wine_id}?vintageId={vintage_id}",
            currency="KRW",
            list_price_fx=price,
            regular_price_fx=regular,
            in_stock=not bool(item.get("isSoldOut")),
            image_url=item.get("imageUrl"),
            vendor=producer or None,
            raw_type=raw_type,
            body_text=f"{title}\n{geo}".strip(),
            tags=[t for t in (item.get("colour"), item.get("wineType")) if t],
        )
