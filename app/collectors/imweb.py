"""Imweb HTML catalog collector (used for vinolution.co.kr and similar Korean Imweb wine shops)."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)

PRICE_KRW_RE = re.compile(r"[₩\\]?\s*([\d,]+)\s*원?")
IDX_RE = re.compile(r"idx=(\d+)")


class ImwebCollector(BaseCollector):
    """Collects wine listings from Imweb-based stores (e.g. vinolution.co.kr)."""

    async def fetch_offers(self, max_items: int = 1000) -> list[RawOffer]:
        unlimited = max_items <= 0
        offers: list[RawOffer] = []
        seen_ids: set[str] = set()
        categories = self.config.categories or (("All", "/"),)

        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
                "Referer": self.config.base_url + "/",
            },
        ) as client:
            for raw_type, path in categories:
                if not unlimited and len(offers) >= max_items:
                    break
                url = f"{self.config.base_url}{path}"
                try:
                    resp = await client.get(url)
                    if resp.status_code == 403:
                        logger.info(
                            "[%s] HTTP 403 on %s (해외 서버 IP 차단 가능 — 한국 로컬 실행 시 자동 수집됩니다)",
                            self.config.code,
                            url,
                        )
                        return offers
                    if resp.status_code != 200:
                        continue
                    parsed = self._parse_page(resp.text, raw_type=raw_type)
                    for item in parsed:
                        if item.external_id not in seen_ids:
                            seen_ids.add(item.external_id)
                            offers.append(item)
                            if not unlimited and len(offers) >= max_items:
                                break
                except Exception as exc:
                    logger.warning("[%s] fetch error on %s: %s", self.config.code, url, exc)

        return offers if unlimited else offers[:max_items]

    def _parse_page(self, html_text: str, raw_type: str) -> list[RawOffer]:
        soup = BeautifulSoup(html_text, "html.parser")
        cards = soup.select(".shop-item, ._item, .item-wrap")
        results: list[RawOffer] = []

        for card in cards:
            link = card.select_one("a[href*='idx='], a[href*='shop_view']")
            if not link:
                continue
            href = str(link.get("href") or "")
            m_idx = IDX_RE.search(href)
            ext_id = m_idx.group(1) if m_idx else href
            title_el = card.select_one(".item-detail h2, .shop-title, .item-name, h2")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title:
                continue

            text_all = card.get_text(" ", strip=True)
            nums = [
                int(n.replace(",", ""))
                for n in PRICE_KRW_RE.findall(text_all)
                if n.replace(",", "").isdigit() and int(n.replace(",", "")) >= 10000
            ]
            if not nums:
                continue
            sale_price = min(nums)
            regular_price = max(nums) if max(nums) > sale_price else None
            is_soldout = "soldout" in text_all.lower() or "품절" in text_all

            img = card.select_one("img")
            img_src = None
            if img:
                raw_src = img.get("data-original") or img.get("data-src") or img.get("src")
                if raw_src:
                    img_src = urljoin(self.config.base_url, str(raw_src))

            results.append(
                RawOffer(
                    store_code=self.config.code,
                    external_id=str(ext_id),
                    raw_title=title,
                    url=urljoin(self.config.base_url, href),
                    currency=self.config.currency,
                    list_price_fx=float(sale_price),
                    regular_price_fx=float(regular_price) if regular_price else None,
                    in_stock=not is_soldout,
                    image_url=img_src,
                    raw_type=None if raw_type == "All" else raw_type,
                )
            )
        return results
