"""Custom REST API collector for hiddenwine.co.kr."""

from __future__ import annotations

import logging

import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)


class HiddenWineCollector(BaseCollector):
    """Collects wines from hiddenwine.co.kr public /api/products/ JSON endpoint."""

    async def fetch_offers(self, max_items: int = 60) -> list[RawOffer]:
        offers: list[RawOffer] = []
        page = 1
        page_size = min(48, max(20, max_items))

        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            while len(offers) < max_items and page <= 12:
                url = f"{self.config.base_url}/api/products/?page={page}&page_size={page_size}"
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    payload = resp.json()
                except Exception as exc:
                    logger.warning("[hiddenwine] page %d fetch error: %s", page, exc)
                    break

                products = payload.get("products") or []
                if not products:
                    break

                for prod in products:
                    offer = self._parse_product(prod)
                    if offer:
                        offers.append(offer)
                    if len(offers) >= max_items:
                        break

                pag = payload.get("pagination") or {}
                total_pages = int(pag.get("totalPages") or pag.get("total_pages") or 1)
                if page >= total_pages or len(products) < page_size:
                    break
                page += 1

        return offers[:max_items]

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
            url=f"{self.config.base_url}/wines/{pid}",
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
