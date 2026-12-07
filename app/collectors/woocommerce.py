"""WooCommerce Store API collector for wcellar.kr."""

from __future__ import annotations

import logging
import re

from bs4 import BeautifulSoup
import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)


def _clean_html(raw: str | None) -> str:
    if not raw:
        return ""
    return BeautifulSoup(raw, "html.parser").get_text("\n", strip=True)


class WCellarCollector(BaseCollector):
    """Collects wines from wcellar.kr via WooCommerce public Store API."""

    async def fetch_offers(self, max_items: int = 60) -> list[RawOffer]:
        offers: list[RawOffer] = []
        page = 1
        per_page = min(20, max(1, max_items))
        max_pages = min(25, (max_items // per_page) + 3)

        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            while len(offers) < max_items and page <= max_pages:
                url = f"{self.config.base_url}/wp-json/wc/store/v1/products?per_page={per_page}&page={page}"
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    products = resp.json()
                except Exception as exc:
                    logger.warning("[wcellar] page %d fetch error: %s", page, exc)
                    break

                if not isinstance(products, list) or not products:
                    break

                for prod in products:
                    offer = self._parse_product(prod)
                    if offer:
                        offers.append(offer)
                    if len(offers) >= max_items:
                        break

                if len(products) < per_page:
                    break
                page += 1

        return offers[:max_items]

    def _parse_product(self, prod: dict) -> RawOffer | None:
        prices = prod.get("prices") or {}
        minor = int(prices.get("currency_minor_unit", 2))
        divisor = 10 ** minor

        try:
            sale_raw = float(prices.get("price") or 0)
            regular_raw = float(prices.get("regular_price") or 0)
        except (TypeError, ValueError):
            return None

        price = round(sale_raw / divisor, 2)
        if price <= 0:
            return None

        regular = round(regular_raw / divisor, 2) if regular_raw > sale_raw else None
        currency = str(prices.get("currency_code") or self.config.currency).upper()

        images = prod.get("images") or []
        img_url = images[0].get("src") if images else None
        categories = [c.get("name", "") for c in prod.get("categories") or []]
        tags = [t.get("name", "") for t in prod.get("tags") or []]

        name = re.sub(r"\s+", " ", str(prod.get("name") or "")).strip()
        desc = _clean_html(prod.get("short_description")) or _clean_html(prod.get("description"))

        return RawOffer(
            store_code=self.config.code,
            external_id=str(prod.get("id")),
            raw_title=name,
            url=str(prod.get("permalink") or self.config.base_url),
            currency=currency,
            list_price_fx=price,
            regular_price_fx=regular,
            in_stock=bool(prod.get("is_in_stock", True)),
            image_url=img_url,
            vendor=None,
            raw_type=" ".join(categories) if categories else None,
            body_text=desc,
            tags=tags + categories,
        )
