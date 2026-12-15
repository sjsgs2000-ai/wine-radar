"""Overseas benchmark from US wine shops' public product lists (no paid API, no login).

Vivino blocks data-centre servers from time to time, so it cannot be the only overseas
source. These US retailers run on Shopify, which publishes every store's catalogue as
``/products.json`` (name, vendor, price, availability). Their robots.txt allows it.

The lists are synced daily into ``overseas_shop_catalog`` (politely paced) and each wine is
matched locally with the same name rules as the domestic sources. US shelf prices exclude
sales tax, like the Vivino US market price, so they are used as is (USD, 750ml).

The result per wine is ``wines.shop_price_usd`` (median across shops) with a confidence:
- medium: the same vintage at one or more shops
- low: only a nearby vintage (±3 years) or an undated listing
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
import statistics
from typing import Any, Callable

import httpx

from app.config import USER_AGENT
from app.services.domestic_market import MATCH_THRESHOLD, MarketPrice, _pick_by_vintage, _year
from app.services.domestic_prices import GENERIC_NAME_TOKENS, _norm_tokens, _stated_colour, name_match_score

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OverseasShop:
    code: str
    name: str
    base_url: str
    country: str = "US"
    max_pages: int = 80


OVERSEAS_SHOPS: tuple[OverseasShop, ...] = (
    OverseasShop("sothebys", "Sotheby's Wine", "https://wine.sothebys.com"),
    OverseasShop("shawnfinewine", "Shawn Fine Wine", "https://www.shawnfinewine.com"),
    OverseasShop("theliquorstore", "The Liquor Store", "https://theliquorstore.com"),
    OverseasShop("primoliquors", "Primo Liquors", "https://primoliquors.com"),
)
SHOP_NAMES = {s.code: s.name for s in OVERSEAS_SHOPS}

PAGE_SIZE = 250
PAGE_DELAY = 1.5  # seconds between pages
SYNC_HOURS = 24
MIN_PRICE_USD = 8.0

NOT_WINE_RE = re.compile(
    r"\b(whisk(e)?y|bourbon|scotch|rye\b|rum|vodka|gin\b|tequila|mezcal|liqueurs?|cordials?|brandy|"
    r"cognac|armagnac|calvados|grappa|spirits?|beer|ale\b|lager|ipa\b|seltzer|mixers?|cocktails?|"
    r"ready to drink|sake|soju|cider|vermouth|aperitifs?|amaro|bitters|books?|accessor|glass(es|ware)?|"
    r"food|gift card|gift set|merch|cigar|non[- ]?alcoholic)\b",
    re.I,
)
# Not one 750ml bottle (English listings; "&" is common in producer names so it is allowed)
NOT_750_RE = re.compile(
    r"(\b\d+\s*-?\s*pack\b|\bcase of\b|\b\d+\s*x\s*\d|\b\d+\s*bottles?\b|\bmagnum\b|\bjeroboam\b|"
    r"\b(1\.5|3|5|6|9|12|15)\s*l(iter|itre)?s?\b|\b1500\s*ml\b|\b375\s*ml\b|\b187\s*ml\b|\b500\s*ml\b|"
    r"\b200\s*ml\b|\b100\s*ml\b|\bhalf bottle\b|\bgift box(ed)?\b|\bset\b|\bvertical\b|\bcollection\b)",
    re.I,
)


# Words a US shop adds to a listing that do not name another wine
SHOP_FILLER_TOKENS = {
    "750ml", "750", "ml", "county", "vintage", "millesime", "fils", "pere", "frere", "freres", "soeurs",
    "vignobles", "savennieres", "serralunga", "crozes", "maremma", "coonawarra", "vdf", "marchesi", "tenuta", "tenute", "famille", "weingut", "bodegas", "bodega", "cantina", "azienda", "agricola", "coast", "central", "north", "south", "russian", "river", "rrv",
    "carneros", "oakville", "rutherford", "stags", "leap", "howell", "mountain", "spring", "veeder",
    "france", "italy", "spain", "germany", "portugal", "austria", "usa", "us", "oregon", "washington",
    "australia", "zealand", "argentina", "chile", "south", "africa", "doc", "docg", "igt", "aoc", "aop",
    "dop", "ava", "private", "client", "offer", "wa", "ws", "jd", "js", "rp", "vm", "jr", "pts", "points",
    "pinot", "noir", "gris", "grigio", "blend", "red", "white", "wine", "dry", "brut", "toscana",
    "tuscany", "piedmont", "piemonte", "veneto", "sicily", "sicilia", "burgundy", "bordeaux", "rhone",
    "loire", "alsace", "champagne", "mosel", "rheingau", "pfalz", "nahe", "napa", "sonoma", "valley",
    "california", "paso", "robles", "santa", "barbara", "rita", "hills", "lucia", "highlands", "cote",
    "cotes", "de", "beaune", "nuits", "medoc", "haut", "pessac", "leognan", "saint", "st", "emilion",
    "pomerol", "pauillac", "margaux", "julien", "estephe", "graves", "sauternes", "barsac", "listrac",
    "moulis", "fronsac", "lalande", "grand", "premier", "1er", "cru", "classe", "superiore", "riserva",
    "estate", "vineyard", "vineyards", "winery", "cellars", "sparkling", "rose", "mendoza", "maipo",
    "colchagua", "barossa", "mclaren", "vale", "margaret", "yarra", "marlborough", "central", "otago",
}


WHITE_GRAPE_RE = re.compile(r"chardonnay|sauvignon blanc|riesling|chenin|viognier|semillon|white|blanc", re.I)


def _names_other_wine(target: str, candidate: str, producer: str | None) -> bool:
    """True when the shop listing names a wine (cuvée word) that ours does not."""
    own = _norm_tokens(f"{target} {producer or ''}")
    extra = {
        t
        for t in _norm_tokens(candidate) - own
        if len(t) >= 3 and not t.isdigit() and t not in GENERIC_NAME_TOKENS and t not in SHOP_FILLER_TOKENS
        and not re.fullmatch(r"\d{2,4}(ml|l|cl)?|\d{2,3}[a-z]{1,3}", t)  # 750ml, 98rp, 100jd
    }
    return bool(extra)


def _variant_price(product: dict) -> float | None:
    """Lowest available variant price (USD); None when nothing is in stock."""
    prices = []
    for v in product.get("variants") or []:
        if v.get("available") is False:
            continue
        title = f"{v.get('title') or ''}"
        if title and title.lower() != "default title" and NOT_750_RE.search(title):
            continue
        try:
            prices.append(float(v.get("price") or 0))
        except (TypeError, ValueError):
            continue
    prices = [p for p in prices if p >= MIN_PRICE_USD]
    return min(prices) if prices else None


def parse_shop_product(shop: OverseasShop, product: dict) -> tuple | None:
    """One catalogue row from a Shopify product, or None when it is not one bottle of wine."""
    title = re.sub(r"\s+", " ", str(product.get("title") or "")).strip()
    ptype = str(product.get("product_type") or "")
    if not title or NOT_WINE_RE.search(f"{ptype} {title}") or NOT_750_RE.search(title):
        return None
    price = _variant_price(product)
    if not price:
        return None
    handle = product.get("handle") or ""
    return (
        shop.code,
        str(product.get("id")),
        title,
        (product.get("vendor") or "").strip() or None,
        _year(title),
        round(price, 2),
        f"{shop.base_url}/products/{handle}" if handle else shop.base_url,
    )


def overseas_shops_sync_due(conn: Any) -> bool:
    row = conn.execute("SELECT MAX(synced_at) FROM overseas_shop_catalog").fetchone()
    if not row or not row[0]:
        return True
    try:
        last = datetime.fromisoformat(row[0])
    except ValueError:
        return True
    return datetime.now(timezone.utc) - last > timedelta(hours=SYNC_HOURS)


async def fetch_shop_catalog(shop: OverseasShop, client: httpx.AsyncClient) -> list[tuple] | None:
    """Every wine row of one shop; None when the shop could not be read (keep the old rows)."""
    rows: list[tuple] = []
    for page in range(1, shop.max_pages + 1):
        try:
            r = await client.get(f"{shop.base_url}/products.json", params={"limit": PAGE_SIZE, "page": page})
        except httpx.HTTPError as exc:
            logger.warning("[%s] page %s failed: %s", shop.code, page, exc)
            return rows or None
        if r.status_code == 429:
            await asyncio.sleep(20)
            continue
        if r.status_code != 200:
            logger.warning("[%s] page %s HTTP %s", shop.code, page, r.status_code)
            return rows or None
        products = (r.json() or {}).get("products") or []
        if not products:
            break
        for p in products:
            row = parse_shop_product(shop, p)
            if row:
                rows.append(row)
        await asyncio.sleep(PAGE_DELAY)
    return rows


async def sync_overseas_shop_catalog(conn_factory: Callable, shops: tuple[OverseasShop, ...] = OVERSEAS_SHOPS) -> int:
    """Download every shop's list and replace its rows. Returns the number of rows stored."""
    total = 0
    now = datetime.now(timezone.utc).isoformat()
    async with httpx.AsyncClient(
        timeout=40.0, follow_redirects=True, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    ) as client:
        for shop in shops:
            rows = await fetch_shop_catalog(shop, client)
            if rows is None:
                continue
            with conn_factory() as conn:
                conn.execute("DELETE FROM overseas_shop_catalog WHERE shop = ?", (shop.code,))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO overseas_shop_catalog
                        (shop, item_id, title, vendor, vintage, price_usd, url, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [(*row, now) for row in rows],
                )
            logger.info("[%s] %s wines", shop.code, len(rows))
            total += len(rows)
    return total


def match_overseas_shops(
    conn: Any,
    *,
    english_name: str | None,
    producer: str | None,
    vintage: int | None,
    wine_type: str | None = None,
) -> list[MarketPrice]:
    """Listings of this wine across the synced shops (best vintage match per shop)."""
    own_colour = {"red": "red", "white": "white"}.get((wine_type or "").lower())
    name_colour = _stated_colour(english_name or "")
    probe = _norm_tokens(english_name or "") - {"nv"}
    if not probe:
        return []
    key = max(probe, key=len)
    rows = conn.execute(
        "SELECT * FROM overseas_shop_catalog WHERE lower(title) LIKE ? LIMIT 500",
        (f"%{key}%",),
    ).fetchall()
    by_shop: dict[str, list[tuple[float, MarketPrice]]] = {}
    for r in rows:
        # Shopify "vendor" is often the shop or its distributor (Sotheby's Wine, Empire Merchants),
        # not the producer, so only the listing title is compared
        cand = r["title"]
        cand_colour = _stated_colour(r["title"])
        if own_colour and cand_colour and cand_colour != own_colour:
            continue  # e.g. our red Smith Haut Lafitte vs the shop's "Blanc"
        if name_colour == "white" and cand_colour is None and not WHITE_GRAPE_RE.search(r["title"]):
            continue  # our "Cos d'Estournel Blanc" vs a listing of the (red) château wine
        score = name_match_score(english_name, None, cand, "", producer)
        if score < MATCH_THRESHOLD or _names_other_wine(english_name or "", cand, producer):
            continue
        by_shop.setdefault(r["shop"], []).append(
            (
                score,
                MarketPrice(
                    source=r["shop"],
                    item_id=str(r["item_id"]),
                    title=r["title"],
                    price_krw=0,
                    url=r["url"] or "",
                    vintage=r["vintage"],
                    store=f"{float(r['price_usd']):.2f}",  # USD carried in `store` for this source
                ),
            )
        )
    picked: list[MarketPrice] = []
    for cands in by_shop.values():
        picked.extend(p for p in _pick_by_vintage(cands, vintage) if _vintage_close_enough(p.vintage, vintage))
    return picked


EXACT_ONLY_BEFORE = 2005  # old vintages differ too much in price (Lafite 1982 vs 1984)
NEAR_YEARS = 2


def _vintage_close_enough(listing: int | None, target: int | None) -> bool:
    if not target or not listing:
        return True  # undated handling is done by _pick_by_vintage
    if target < EXACT_ONLY_BEFORE:
        return listing == target
    return abs(listing - target) <= NEAR_YEARS


def summarise_shop_prices(
    picks: list[MarketPrice], vintage: int | None
) -> tuple[float | None, str | None, str | None]:
    """(USD, confidence, note) from the matched listings: one price per shop, then the median."""
    if not picks:
        return None, None, None
    per_shop: dict[str, list[float]] = {}
    for p in picks:
        per_shop.setdefault(p.source, []).append(float(p.store or 0))
    shop_prices = [statistics.median(v) for v in per_shop.values() if v]
    if not shop_prices:
        return None, None, None
    usd = round(statistics.median(shop_prices), 2)
    exact = bool(vintage) and any(p.vintage == vintage for p in picks)
    names = ", ".join(SHOP_NAMES.get(s, s) for s in per_shop)
    if not vintage:
        conf = "medium"
        note = f"미국 와인샵 {len(per_shop)}곳 ({names})"
    elif exact:
        conf = "medium"
        note = f"미국 와인샵 {len(per_shop)}곳 · {vintage}년 ({names})"
    else:
        years = sorted({p.vintage for p in picks if p.vintage})
        conf = "low"
        note = f"미국 와인샵 {len(per_shop)}곳 · " + (
            f"가까운 {', '.join(map(str, years))}년" if years else "빈티지 미표기"
        ) + f" ({names})"
    return usd, conf, note


def refresh_overseas_shop_match(conn: Any, wine_id: int) -> float | None:
    """Re-match one wine and store its overseas shop price; returns the USD price or None."""
    w = conn.execute(
        "SELECT english_name, producer, vintage, volume_ml, wine_type FROM wines WHERE id = ?", (wine_id,)
    ).fetchone()
    if not w:
        return None
    picks = []
    if int(w["volume_ml"] or 750) == 750:
        picks = match_overseas_shops(
            conn,
            english_name=w["english_name"],
            producer=w["producer"],
            vintage=w["vintage"],
            wine_type=w["wine_type"],
        )
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM overseas_shop_prices WHERE wine_id = ?", (wine_id,))
    conn.executemany(
        """
        INSERT OR REPLACE INTO overseas_shop_prices (wine_id, shop, item_id, title, vintage, price_usd, url, matched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [(wine_id, p.source, p.item_id, p.title, p.vintage, float(p.store or 0), p.url, now) for p in picks],
    )
    usd, conf, note = summarise_shop_prices(picks, w["vintage"])
    conn.execute(
        "UPDATE wines SET shop_price_usd = ?, shop_price_confidence = ?, shop_price_note = ? WHERE id = ?",
        (usd, conf, note, wine_id),
    )
    return usd


def combine_overseas_usd(
    vivino_usd: float | None,
    vivino_conf: str | None,
    shop_usd: float | None,
    shop_conf: str | None,
) -> tuple[float | None, str | None, str]:
    """One overseas price from Vivino and the US shops.

    Both present and within 1.75× of each other → their mean, confidence one step up.
    Far apart → Vivino (a market median) wins and the shop price is ignored.
    Only one → that one.
    """
    if vivino_usd and shop_usd and shop_conf == "low":
        # The shops only have another vintage: Vivino's own vintage price is better
        return float(vivino_usd), vivino_conf, "vivino"
    if vivino_usd and shop_usd:
        lo, hi = sorted((float(vivino_usd), float(shop_usd)))
        if hi / max(lo, 0.01) <= 1.75:
            step = {"low": "medium", "medium": "high", "single": "high", "high": "high"}
            return round((lo + hi) / 2, 2), step.get(vivino_conf or "medium", "high"), "vivino+shops"
        return float(vivino_usd), vivino_conf, "vivino"
    if vivino_usd:
        return float(vivino_usd), vivino_conf, "vivino"
    if shop_usd:
        return float(shop_usd), shop_conf, "shops"
    return None, None, ""
