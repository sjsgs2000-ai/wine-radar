"""Shopify JSON collectors for WineZip, DirectWine.shop, XWine, and Town.Wine."""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

from bs4 import BeautifulSoup
import httpx

from app.collectors.base import BaseCollector, RawOffer
from app.config import USER_AGENT

logger = logging.getLogger(__name__)


def _html_to_text(raw_html: str | None) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text("\n", strip=True)
    return re.sub(r"\n{2,}", "\n", text)


def _safe_float(val: object) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(str(val).replace(",", "").strip())
        return num if num > 0 else None
    except ValueError:
        return None


class ShopifyCollector(BaseCollector):
    """Collects product catalogs via Shopify's public /products.json endpoint."""

    async def fetch_offers(self, max_items: int = 1000) -> list[RawOffer]:
        offers: list[RawOffer] = []
        page = 1
        unlimited = max_items <= 0
        per_page = 250 if (unlimited or max_items >= 250) else max(50, max_items)
        max_pages = 40

        async with httpx.AsyncClient(
            timeout=25.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            while (unlimited or len(offers) < max_items) and page <= max_pages:
                url = f"{self.config.base_url}/products.json?limit={per_page}&page={page}"
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    payload = resp.json()
                except Exception as exc:
                    logger.warning("[%s] page %d fetch error: %s", self.config.code, page, exc)
                    break

                products = payload.get("products") or []
                if not products:
                    break

                for prod in products:
                    parsed = self._parse_product(prod)
                    offers.extend(parsed)
                    if not unlimited and len(offers) >= max_items:
                        break

                if len(products) < per_page:
                    break
                page += 1

        return offers if unlimited else offers[:max_items]

    def _parse_product(self, prod: dict) -> list[RawOffer]:
        variants = prod.get("variants") or []
        if not variants:
            return []

        # Pick first available variant, or fallback to first variant
        chosen = next((v for v in variants if v.get("available")), variants[0])
        price = _safe_float(chosen.get("price"))
        if not price:
            return []

        regular = _safe_float(chosen.get("compare_at_price"))
        if regular and regular <= price:
            regular = None

        images = prod.get("images") or []
        img_url = images[0].get("src") if images else None
        handle = prod.get("handle") or ""
        product_url = f"{self.config.base_url}/products/{quote(handle)}" if handle else self.config.base_url

        return [
            RawOffer(
                store_code=self.config.code,
                external_id=str(prod.get("id")),
                raw_title=str(prod.get("title") or "").strip(),
                url=product_url,
                currency=self.config.currency,
                list_price_fx=price,
                regular_price_fx=regular,
                in_stock=bool(chosen.get("available", True)),
                image_url=img_url,
                vendor=prod.get("vendor"),
                raw_type=prod.get("product_type"),
                body_text=_html_to_text(prod.get("body_html")),
                tags=list(prod.get("tags") or []),
            )
        ]


class TownWineCollector(ShopifyCollector):
    """Specialized collector for town.wine where collector 'pick' drops list individual wines as variants."""

    def _parse_product(self, prod: dict) -> list[RawOffer]:
        variants = prod.get("variants") or []
        if not variants:
            return []

        prod_title = str(prod.get("title") or "").strip()
        images = prod.get("images") or []
        default_img = images[0].get("src") if images else None
        handle = prod.get("handle") or ""
        product_url = f"{self.config.base_url}/products/{quote(handle)}" if handle else self.config.base_url
        body_text = _html_to_text(prod.get("body_html"))
        tags = list(prod.get("tags") or [])

        # If multi-variant pick drop, expand each variant as an individual wine offer
        has_named_variants = any(
            (v.get("title") or "").strip().lower() not in ("", "default title")
            for v in variants
        )
        if not has_named_variants:
            # Single wine product (e.g. "2026.12.03 와쿠님 pick - Château Calon-Ségur ...")
            v = variants[0]
            price = _safe_float(v.get("price"))
            if not price:
                return []
            clean_title = re.sub(r"^\d{4}\.\d{1,2}\.\d{1,2}\s+[^-]+-\s*", "", prod_title).strip()
            return [
                RawOffer(
                    store_code=self.config.code,
                    external_id=f"{prod.get('id')}_{v.get('id')}",
                    raw_title=clean_title or prod_title,
                    url=product_url,
                    currency=self.config.currency,
                    list_price_fx=price,
                    regular_price_fx=_safe_float(v.get("compare_at_price")),
                    in_stock=bool(v.get("available", False)),
                    image_url=default_img,
                    vendor=prod.get("vendor"),
                    raw_type=prod.get("product_type"),
                    body_text=body_text,
                    tags=tags + ["townwine_pick"],
                )
            ]

        results: list[RawOffer] = []
        for v in variants:
            v_title = str(v.get("title") or "").strip()
            if not v_title or v_title.lower() == "default title":
                continue
            price = _safe_float(v.get("price"))
            if not price:
                continue
            regular = _safe_float(v.get("compare_at_price"))
            if regular and regular <= price:
                regular = None
            feat_img = (v.get("featured_image") or {}).get("src") if isinstance(v.get("featured_image"), dict) else None
            results.append(
                RawOffer(
                    store_code=self.config.code,
                    external_id=f"{prod.get('id')}_{v.get('id')}",
                    raw_title=f"{v_title} (공동구매)",
                    url=f"{product_url}?variant={v.get('id')}",
                    currency=self.config.currency,
                    list_price_fx=price,
                    regular_price_fx=regular,
                    in_stock=bool(v.get("available", False)),
                    image_url=feat_img or default_img,
                    vendor=prod.get("vendor"),
                    raw_type=prod.get("product_type"),
                    body_text=f"{prod_title}\n{body_text}".strip(),
                    tags=tags + ["townwine_pick"],
                )
            )
        return results
