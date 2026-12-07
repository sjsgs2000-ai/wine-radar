"""Custom REST API collector for hiddenwine.co.kr with full concurrent pagination."""

from __future__ import annotations

import asyncio
import logging

import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)


class HiddenWineCollector(BaseCollector):
    """Collects wines from hiddenwine.co.kr public /api/products/ JSON endpoint."""

    async def fetch_offers(self, max_items: int = 1000) -> list[RawOffer]:
        unlimited = max_items <= 0
        offers: list[RawOffer] = []

        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            try:
                first_resp = await client.get(f"{self.config.base_url}/api/products/?page=1")
                first_resp.raise_for_status()
                first_payload = first_resp.json()
            except Exception as exc:
                logger.warning("[hiddenwine] page 1 fetch error: %s", exc)
                return []

            pag = first_payload.get("pagination") or {}
            page_count = int(pag.get("pageCount") or pag.get("totalPages") or 1)
            page_size = int(pag.get("pageSize") or 20)
            max_pages = page_count if unlimited else min(page_count, (max_items // max(1, page_size)) + 2)

            for prod in first_payload.get("products") or []:
                offer = self._parse_product(prod)
                if offer:
                    offers.append(offer)

            if max_pages > 1 and (unlimited or len(offers) < max_items):
                sem = asyncio.Semaphore(5)

                async def _fetch_page(p: int) -> list[dict]:
                    async with sem:
                        try:
                            r = await client.get(f"{self.config.base_url}/api/products/?page={p}")
                            if r.status_code == 200:
                                return r.json().get("products") or []
                        except Exception as exc:
                            logger.warning("[hiddenwine] page %d fetch error: %s", p, exc)
                        return []

                pages_data = await asyncio.gather(*(_fetch_page(p) for p in range(2, max_pages + 1)))
                for prods in pages_data:
                    for prod in prods:
                        offer = self._parse_product(prod)
                        if offer:
                            offers.append(offer)
                            if not unlimited and len(offers) >= max_items:
                                break
                    if not unlimited and len(offers) >= max_items:
                        break

        return offers if unlimited else offers[:max_items]

    def _parse_product(self, prod: dict) -> RawOffer | None:
        if prod.get("productKind") and str(prod.get("productKind")).lower() != "wine":
            return None
        if prod.get("isPasswordProtected"):
            return None

        eff = prod.get("effectivePrice") or prod.get("price")
        orig = prod.get("price")
        try:
            price = float(eff)
        except (TypeError, ValueError):
            return None
        if price <= 0:
            return None

        regular = None
        try:
            if orig and float(orig) > price:
                regular = float(orig)
        except (TypeError, ValueError):
            pass

        pid = prod.get("id")
        title = str(prod.get("wineName") or prod.get("name") or "").strip()
        if prod.get("conditionKind") and str(prod.get("conditionKind")).lower() != "normal":
            title = f"[라벨/컨디션 특가] {title}"
        if prod.get("volume") and str(prod.get("volume")) != "750ml":
            title = f"{title} {prod.get('volume')}"

        stock = int(prod.get("stockQuantity") or 0)
        currency = str(prod.get("currency") or self.config.currency).upper()
        region_parts = [
            p for p in (prod.get("country"), prod.get("region"), prod.get("subregion")) if p
        ]
        body_text = f"{title}\n{' · '.join(region_parts)}\n{prod.get('note') or ''}".strip()

        tags = [t for t in (prod.get("badgeLabel"), prod.get("saleBadgeLabel"), prod.get("type")) if t]

        return RawOffer(
            store_code=self.config.code,
            external_id=str(pid),
            raw_title=title,
            url=f"{self.config.base_url}/products/{pid}",
            currency=currency,
            list_price_fx=price,
            regular_price_fx=regular,
            in_stock=stock > 0,
            image_url=prod.get("image"),
            vendor=prod.get("producer"),
            raw_type=prod.get("type"),
            body_text=body_text,
            tags=tags,
        )
