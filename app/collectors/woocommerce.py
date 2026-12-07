"""WooCommerce Store API collector for wcellar.kr with concurrent pagination."""

from __future__ import annotations

import asyncio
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
    """Collects wines from wcellar.kr via WooCommerce public Store API (per_page=20 limit)."""

    async def fetch_offers(self, max_items: int = 1000) -> list[RawOffer]:
        unlimited = max_items <= 0
        per_page = 20
        offers: list[RawOffer] = []

        async with httpx.AsyncClient(
            timeout=25.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            first_url = f"{self.config.base_url}/wp-json/wc/store/v1/products?per_page={per_page}&page=1&stock_status=instock"
            try:
                resp1 = await client.get(first_url)
                resp1.raise_for_status()
                p1_items = resp1.json()
                total_pages = int(resp1.headers.get("X-WP-TotalPages") or 1)
            except Exception as exc:
                logger.warning("[wcellar] page 1 fetch error: %s", exc)
                return []

            if isinstance(p1_items, list):
                for prod in p1_items:
                    o = self._parse_product(prod)
                    if o:
                        offers.append(o)

            # Cap at 100 pages (2,000 bottles) per run if unlimited to keep runtime polite & fast
            target_pages = min(total_pages, 100 if unlimited else ((max_items // per_page) + 2))
            if target_pages > 1 and (unlimited or len(offers) < max_items):
                sem = asyncio.Semaphore(5)

                async def _fetch_page(p: int) -> list[dict]:
                    async with sem:
                        url = f"{self.config.base_url}/wp-json/wc/store/v1/products?per_page={per_page}&page={p}&stock_status=instock"
                        try:
                            r = await client.get(url)
                            if r.status_code == 200:
                                data = r.json()
                                return data if isinstance(data, list) else []
                        except Exception as exc:
                            logger.warning("[wcellar] page %d fetch error: %s", p, exc)
                        return []

                pages_results = await asyncio.gather(*(_fetch_page(p) for p in range(2, target_pages + 1)))
                for items in pages_results:
                    for prod in items:
                        o = self._parse_product(prod)
                        if o:
                            offers.append(o)
                            if not unlimited and len(offers) >= max_items:
                                break
                    if not unlimited and len(offers) >= max_items:
                        break

        return offers if unlimited else offers[:max_items]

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
