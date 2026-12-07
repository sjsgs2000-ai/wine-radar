"""Cafe24 HTML catalog collector (used for bibiwine.kr and other Cafe24 wine shops)."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)

PRICE_RE = re.compile(r"([\d,]+)\s*원")
PRODUCT_NO_RE = re.compile(r"/product/[^/]+/(\d+)/|product_no=(\d+)")


class Cafe24Collector(BaseCollector):
    """Collects wine listings from Cafe24 category pages."""

    async def fetch_offers(self, max_items: int = 1000) -> list[RawOffer]:
        unlimited = max_items <= 0
        offers: list[RawOffer] = []
        seen_ids: set[str] = set()
        categories = self.config.categories or (("All", "/"),)
        per_cat_target = 500 if unlimited else max(40, (max_items // max(1, len(categories))) + 20)

        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as client:
            for raw_type, path in categories:
                cat_collected = 0
                for page in range(1, 21):
                    if (not unlimited and len(offers) >= max_items) or cat_collected >= per_cat_target:
                        break
                    sep = "&" if "?" in path else "?"
                    url = f"{self.config.base_url}{path}{sep}page={page}"
                    try:
                        resp = await client.get(url)
                        if resp.status_code != 200:
                            break
                        parsed = self._parse_page(resp.text, raw_type=raw_type)
                    except Exception as exc:
                        logger.warning("[%s] %s p%d error: %s", self.config.code, path, page, exc)
                        break

                    if not parsed:
                        break

                    added_this_page = 0
                    for item in parsed:
                        if item.external_id in seen_ids:
                            continue
                        seen_ids.add(item.external_id)
                        offers.append(item)
                        cat_collected += 1
                        added_this_page += 1
                        if not unlimited and len(offers) >= max_items:
                            break
                    if added_this_page == 0:
                        break

        return offers if unlimited else offers[:max_items]

    def _parse_page(self, html_text: str, raw_type: str) -> list[RawOffer]:
        soup = BeautifulSoup(html_text, "html.parser")
        nodes = soup.select('li[id^="anchorBoxId_"]')
        results: list[RawOffer] = []

        for li in nodes:
            link = li.select_one('a[href*="/product/"]')
            if not link:
                continue
            href = str(link.get("href") or "")
            m_id = PRODUCT_NO_RE.search(href)
            ext_id = (m_id.group(1) or m_id.group(2)) if m_id else li.get("id", "").replace("anchorBoxId_", "")
            if not ext_id:
                continue

            img = li.select_one("img[alt]")
            title = ""
            name_el = li.select_one(".name a, .name span:last-child, strong.name")
            if name_el:
                title = name_el.get_text(" ", strip=True)
                title = re.sub(r"^상품명\s*:?\s*", "", title).strip()
            if not title and img and img.get("alt"):
                title = str(img.get("alt")).strip()
            if not title:
                continue

            text_all = li.get_text(" ", strip=True)
            valid_prices: list[int] = []
            for attr_key in ("data-price", "data-custom"):
                raw_attr = str(li.get(attr_key) or "").replace(",", "").strip()
                if raw_attr.isdigit() and int(raw_attr) >= 10000:
                    valid_prices.append(int(raw_attr))
            for p_str in PRICE_RE.findall(text_all):
                val = int(p_str.replace(",", ""))
                if val >= 10000:
                    valid_prices.append(val)
            if not valid_prices:
                continue

            sale_price = min(valid_prices)
            regular_price = max(valid_prices) if max(valid_prices) > sale_price else None

            # Detect sold-out badge/icon
            html_snip = str(li).lower()
            is_soldout = (
                "품절" in text_all
                or "soldout" in html_snip
                or "sold_out" in html_snip
                or "icon_global_soldout" in html_snip
            )

            img_src = None
            if img:
                raw_src = img.get("data-src") or img.get("ec-data-src") or img.get("src")
                if raw_src and "empty_thumb" not in str(raw_src):
                    s = str(raw_src)
                    img_src = f"https:{s}" if s.startswith("//") else urljoin(self.config.base_url, s)

            wine_type_hint = None if raw_type in ("All", "GroupBuy") else raw_type
            full_title = f"{title} (공동구매)" if raw_type == "GroupBuy" and "공구" not in title else title

            results.append(
                RawOffer(
                    store_code=self.config.code,
                    external_id=str(ext_id),
                    raw_title=full_title,
                    url=urljoin(self.config.base_url, href),
                    currency=self.config.currency,
                    list_price_fx=float(sale_price),
                    regular_price_fx=float(regular_price) if regular_price else None,
                    in_stock=not is_soldout,
                    image_url=img_src,
                    raw_type=wine_type_hint,
                    tags=[raw_type] if raw_type else [],
                )
            )
        return results
