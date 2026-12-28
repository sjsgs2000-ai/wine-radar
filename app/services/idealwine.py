"""iDealwine EU auction price-estimate fallback (75cl) — collector / high-value wines ONLY.

Why this is deliberately NOT a general overseas price source
------------------------------------------------------------
* The iDealwine "Cote" is an **auction** estimate: hammer price + buyer's premium + VAT
  from French auction results (the page says "The iDealwine Price Estimate is based on
  auction results, using the hammer price of lots including the buyer's premium for the
  sale and any applicable taxes", under "(75cl format)"). It is neither a retail shelf
  price nor an ex-tax price.
* The app's main target is 10–20만원 (roughly €50–€130) everyday direct-import wine.
  Auction estimates for those bottles are sparse, reflect collector premiums, and using
  them as the primary benchmark would distort Buy Score. So this collector only looks at
  wines whose in-stock landed price is at least ``IDEALWINE_MIN_LANDED_KRW`` (default
  500,000 KRW) — collector / old-vintage bottles.
* It only fills wines that have **no overseas price at all** (Vivino absent / Vivino 403
  pause), never overwriting a Vivino retail price. Every quote is stored with
  ``fair_price_source="idealwine_eu"``, ``fair_price_confidence="low"`` and a basis string
  that says it is an auction estimate, so the recommender pulls the price score toward
  neutral instead of treating it like a retail benchmark.
* The real fix for the 10–20만원 target is recovering Vivino ``vivino_api_median`` coverage
  (the 403 backoff in ``enrichment.py``) — see the PR description.

How it reads iDealwine (verified live, Dec 2026)
------------------------------------------------
1. Search: iDealwine's own site search is a Typesense collection ``prod_ratings`` queried
   with the public search-only key embedded in the site's JS bundle (no Cloudflare on
   ``typesense.idealwine.com``). Documents are wine-level: ``id`` (product id),
   ``name.en_US``, ``estateName``, ``productAppellation``, ``regionName``, ``color``.
2. Price page: ``https://www.idealwine.com/en/wine-prices/{product_id}-{vintage}``
   redirects to the canonical slug and embeds the rating in
   ``<script id="__NEXT_DATA__">`` → ``props.pageProps.results``:
   ``currentYearRating`` (integer cents EUR, e.g. 169020 → €1,690.00 for Petrus 1986),
   ``productVintage.year`` / ``productVintage.code`` ("541-1986"),
   ``productVintage.product.{name,appellation,estate.name,color}``. The page HTML also
   contains "(75cl format)" next to the estimate.
   The HTML/JSON endpoints sit behind Cloudflare: a 403/429 immediately pauses this
   collector for the rest of the run (polite stop, no retries).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import random
import re
import time
from typing import Any

import httpx

from app.config import (
    IDEALWINE_MIN_INTERVAL,
    IDEALWINE_MIN_LANDED_KRW,
    IDEALWINE_PAUSE_MINUTES,
    USER_AGENT,
)
from app.database import get_conn
from app.services.domestic_prices import is_cuvee_compatible
from app.services.enrichment import _distinct, _norm_tokens, with_producer

logger = logging.getLogger(__name__)

IDEALWINE_SEARCH_URL = "https://typesense.idealwine.com/multi_search"
# Public search-only Typesense key embedded in idealwine.com's front-end JS bundle.
IDEALWINE_SEARCH_KEY = "JEKH1u2t3ZFcnSA5fH7ZTMZbrLU4VzHC"
IDEALWINE_PAGE_BASE = "https://www.idealwine.com/en/wine-prices"
IDEALWINE_SEARCH_COLLECTION = "prod_ratings"

IDEALWINE_PRICE_SOURCE = "idealwine_eu"
IDEALWINE_PRICE_CONFIDENCE = "low"  # auction estimate, never treated as retail medium/high
IDEALWINE_PRICE_BASIS_TAG = "idealwine_auction_eur"
IDEALWINE_MARKET = "EU"

IDEALWINE_STATS: collections.Counter[str] = collections.Counter()
_idealwine_locks: dict[int, asyncio.Lock] = {}
_idealwine_last = 0.0
_idealwine_paused_until = 0.0


class IdealwinePaused(RuntimeError):
    """Raised internally when iDealwine refused a request (403/429); polite stop."""


def idealwine_paused() -> bool:
    return time.monotonic() < _idealwine_paused_until


def _pause_idealwine() -> None:
    global _idealwine_paused_until
    _idealwine_paused_until = time.monotonic() + IDEALWINE_PAUSE_MINUTES * 60
    logger.warning("iDealwine refused a request; pausing iDealwine for %d minutes", IDEALWINE_PAUSE_MINUTES)


def reset_idealwine_state() -> None:
    """Reset iDealwine pause state and stats (tests / new CLI invocation)."""
    global _idealwine_last, _idealwine_paused_until
    _idealwine_last = 0.0
    _idealwine_paused_until = 0.0
    IDEALWINE_STATS.clear()


@contextlib.asynccontextmanager
async def _idealwine_slot():
    """Serialize iDealwine/Typesense requests with a polite gap and check pause state."""
    global _idealwine_last
    lock = _idealwine_locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())
    async with lock:
        if idealwine_paused():
            IDEALWINE_STATS["skipped_paused"] += 1
            yield False
            return
        min_gap = IDEALWINE_MIN_INTERVAL + random.uniform(0.0, 0.5 if IDEALWINE_MIN_INTERVAL > 0 else 0.0)
        wait = _idealwine_last + min_gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            yield True
        finally:
            _idealwine_last = time.monotonic()


@dataclass
class IdealwineQuote:
    product_id: int
    vintage: int
    price_eur: float
    price_usd: float
    price_krw: int
    url: str
    product_name: str
    estate_name: str | None
    appellation: str | None
    basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "vintage": self.vintage,
            "price_eur": self.price_eur,
            "price_usd": self.price_usd,
            "price_krw": self.price_krw,
            "url": self.url,
            "product_name": self.product_name,
            "estate_name": self.estate_name,
            "appellation": self.appellation,
            "basis": self.basis,
        }


# ---------------------------------------------------------------------------
# Search (Typesense) + product/cuvée matching
# ---------------------------------------------------------------------------

def clean_idealwine_query(english_name: str | None, producer: str | None = None) -> str:
    """Wine-level query (no vintage year) for iDealwine's producer/cuvée search."""
    full = with_producer(english_name or "", producer)
    q = re.sub(r"[가-힣]+", " ", full).strip()
    q = re.sub(r"\b(?:19|20)\d{2}\b", " ", q)
    q = re.sub(r"['\"()\[\],·]+", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    return q[:120]


def _doc_name_en(doc: dict[str, Any]) -> str:
    names = doc.get("name")
    if isinstance(names, dict):
        return str(names.get("en_US") or names.get("fr_FR") or next(iter(names.values()), "") or "")
    return str(names or "")


def idealwine_candidate_matches(
    *,
    wine_name: str | None,
    producer: str | None,
    candidate_name: str | None,
    estate_name: str | None,
    appellation: str | None,
) -> bool:
    """Producer/cuvée/appellation match between a local wine and an iDealwine product.

    Precision over recall: the auction estimate is only a fallback, so a wrong match is
    worse than no match. Requires:
      - cuvée-compatibility (no Riserva/Rosé/Grand Cru tier flip),
      - the producer/estate tokens to appear in the local wine name,
      - every iDealwine appellation token (the cuvée/climat, e.g. "Echezeaux",
        "Romanée-Saint-Vivant") to appear in the local wine name — so "Echezeaux" can
        never take "Grands-Echezeaux", and
      - no extra distinctive words in the iDealwine name beyond the local name/appellation
        (rejects assortments, second wines, unrealistic bundles).
    """
    local_full = with_producer(wine_name or "", producer)
    if not local_full or not candidate_name:
        return False
    cand_full = " ".join(x for x in (candidate_name, estate_name, appellation) if x)
    if not is_cuvee_compatible(local_full, cand_full):
        return False

    q_all = _norm_tokens(local_full + " " + (producer or ""))
    q_dist = _distinct(q_all)
    c_dist = _distinct(_norm_tokens(cand_full))
    if not q_dist or not c_dist:
        return False

    est_tokens = _distinct(_norm_tokens(estate_name or ""))
    if est_tokens:
        if len(est_tokens & q_all) / len(est_tokens) < 0.8:
            return False

    app_tokens = _distinct(_norm_tokens(appellation or ""))
    if app_tokens and not (app_tokens <= q_all):
        return False

    extra = c_dist - q_dist
    if extra and not (extra <= app_tokens):
        return False

    overlap = len(q_dist & c_dist) / max(1, len(q_dist))
    return overlap >= 0.75


async def search_idealwine_products(
    client: httpx.AsyncClient, query: str, *, per_page: int = 8
) -> list[dict[str, Any]] | None:
    """Search iDealwine's Typesense index (prod_ratings). Returns documents or None."""
    if not query:
        return []
    if idealwine_paused():
        IDEALWINE_STATS["skipped_paused"] += 1
        return None
    body = {
        "searches": [
            {
                "collection": IDEALWINE_SEARCH_COLLECTION,
                "q": query,
                "query_by": "name",
                "per_page": int(per_page),
            }
        ]
    }
    try:
        async with _idealwine_slot() as allowed:
            if not allowed:
                return None
            resp = await client.post(
                IDEALWINE_SEARCH_URL,
                params={"x-typesense-api-key": IDEALWINE_SEARCH_KEY},
                json=body,
                timeout=15.0,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
    except Exception as exc:
        logger.debug("iDealwine search failed (%s): %s", query, exc)
        IDEALWINE_STATS["search_error"] += 1
        return None

    if resp.status_code in (403, 429):
        IDEALWINE_STATS[f"http_{resp.status_code}"] += 1
        _pause_idealwine()
        return None
    if resp.status_code != 200:
        IDEALWINE_STATS[f"http_{resp.status_code}"] += 1
        return None
    try:
        payload = resp.json()
    except Exception:
        IDEALWINE_STATS["search_bad_json"] += 1
        return None
    IDEALWINE_STATS["search_ok"] += 1
    results = payload.get("results") or []
    if not results or not isinstance(results[0], dict):
        return []
    hits = results[0].get("hits") or []
    return [h.get("document") or {} for h in hits if isinstance(h, dict)]


def find_idealwine_product(
    docs: list[dict[str, Any]] | None,
    *,
    wine_name: str | None,
    producer: str | None,
) -> dict[str, Any] | None:
    """Pick the first Typesense document that matches the local wine's producer/cuvée."""
    for doc in docs or []:
        if not isinstance(doc, dict) or not doc.get("id"):
            continue
        if idealwine_candidate_matches(
            wine_name=wine_name,
            producer=producer,
            candidate_name=_doc_name_en(doc),
            estate_name=doc.get("estateName"),
            appellation=doc.get("productAppellation"),
        ):
            return doc
    return None


# ---------------------------------------------------------------------------
# Price-estimate page fetch + parse
# ---------------------------------------------------------------------------

async def fetch_idealwine_page(
    client: httpx.AsyncClient, product_id: int, vintage: int
) -> str | None:
    """GET the iDealwine price-estimate page for (product_id, vintage).

    The short URL ``/{product_id}-{vintage}`` redirects to the canonical slug (verified:
    ``/en/wine-prices/870-2021`` → ``/en/wine-prices/870-2021-Bottle-Burgundy-Echezeaux-...``).
    Cloudflare 403/429 → immediate polite pause.
    """
    if idealwine_paused():
        IDEALWINE_STATS["skipped_paused"] += 1
        return None
    url = f"{IDEALWINE_PAGE_BASE}/{int(product_id)}-{int(vintage)}"
    try:
        async with _idealwine_slot() as allowed:
            if not allowed:
                return None
            resp = await client.get(
                url,
                timeout=20.0,
                follow_redirects=True,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
    except Exception as exc:
        logger.debug("iDealwine page failed (%s %s): %s", product_id, vintage, exc)
        IDEALWINE_STATS["page_error"] += 1
        return None

    if resp.status_code in (403, 429):
        IDEALWINE_STATS[f"http_{resp.status_code}"] += 1
        _pause_idealwine()
        return None
    if resp.status_code != 200:
        IDEALWINE_STATS[f"http_{resp.status_code}"] += 1
        return None
    IDEALWINE_STATS["page_ok"] += 1
    return resp.text


_NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.S | re.I
)
_CANONICAL_RE = re.compile(
    r'<link[^>]*\brel=["\']canonical["\'][^>]*\bhref=["\']([^"\']+)["\']', re.I
)
_75CL_RE = re.compile(r"\((?:75\s?cl)\s+format\)|\(format\s+75\s?cl\)|\(format\s+75cl\)", re.I)


def extract_idealwine_next_data(html_body: str) -> dict[str, Any] | None:
    m = _NEXT_DATA_RE.search(html_body or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_idealwine_price_page(
    html_body: str, *, product_id: int | None = None, vintage: int | None = None
) -> dict[str, Any] | None:
    """Parse iDealwine's "__NEXT_DATA__" rating block for a 75cl, exact-vintage estimate.

    Returns None unless: exact vintage year matches, product id matches, the page says
    the price is for a 75cl (standard) bottle, and the current-year estimate is positive.
    """
    nd = extract_idealwine_next_data(html_body)
    if not nd:
        return None
    try:
        results = nd["props"]["pageProps"]["results"]
    except (KeyError, TypeError):
        return None
    if not isinstance(results, dict):
        return None

    pv = results.get("productVintage") or {}
    if not isinstance(pv, dict):
        return None
    try:
        page_year = int(pv.get("year"))
    except (TypeError, ValueError):
        return None
    if vintage is not None and page_year != int(vintage):
        return None

    code = str(pv.get("code") or results.get("productVintageCode") or "")
    prod = pv.get("product") or {}
    if not isinstance(prod, dict):
        prod = {}
    page_pid: int | None = None
    if prod.get("id") is not None:
        try:
            page_pid = int(prod["id"])
        except (TypeError, ValueError):
            page_pid = None
    elif code and code.split("-")[0].isdigit():
        page_pid = int(code.split("-")[0])
    if product_id is not None and page_pid is not None and page_pid != int(product_id):
        return None
    if code and product_id is not None and not code.startswith(f"{int(product_id)}-{page_year}"):
        return None

    cents = results.get("currentYearRating")
    try:
        cents_f = float(cents)
    except (TypeError, ValueError):
        return None
    if cents_f <= 0:
        return None

    # 75cl (standard bottle) only — reject magnums / half bottles / other formats.
    if not _75CL_RE.search(html_body or ""):
        return None

    estate = prod.get("estate") or {}
    region = prod.get("region") or {}
    m_can = _CANONICAL_RE.search(html_body or "")
    url = m_can.group(1) if m_can else (
        f"{IDEALWINE_PAGE_BASE}/{page_pid}-{page_year}" if page_pid else IDEALWINE_PAGE_BASE
    )
    return {
        "product_id": page_pid if page_pid is not None else (int(product_id) if product_id else None),
        "vintage": page_year,
        "code": code or f"{page_pid}-{page_year}",
        # iDealwine shows the estimate rounded to whole euros (currentYearRating 169020
        # → "€1,690"); store that displayed headline value.
        "price_eur": float(round(cents_f / 100.0)),
        "url": url,
        "product_name": str(prod.get("name") or results.get("productName") or "").strip(),
        "estate_name": str(estate.get("name")).strip() if isinstance(estate, dict) and estate.get("name") else None,
        "appellation": str(prod.get("appellation")).strip() if prod.get("appellation") else None,
        "classification": prod.get("classification"),
        "color": prod.get("color"),
        "region": region.get("name") if isinstance(region, dict) else None,
    }


# ---------------------------------------------------------------------------
# Quote fetch + conversion/storage
# ---------------------------------------------------------------------------

def eur_to_usd_krw(price_eur: float, fx_rates: dict[str, float]) -> tuple[float, int]:
    """Convert an EUR price to USD using the app's KRW cross rates.

    USD = EUR * (KRW per EUR) / (KRW per USD); KRW = USD * (KRW per USD) so the KRW value
    matches the USD benchmark the recommender converts back with the same rate.
    """
    usd_rate = float(fx_rates.get("USD", 1380.0))
    eur_rate = float(fx_rates.get("EUR", 1480.0))
    if usd_rate <= 0:
        usd_rate = 1380.0
    usd = round(float(price_eur) * eur_rate / usd_rate, 2)
    krw = int(round(usd * usd_rate))
    return usd, krw


def build_idealwine_basis(price_eur: float, vintage: int) -> str:
    return (
        f"{IDEALWINE_PRICE_BASIS_TAG} · iDealwine 경매 시세 {vintage} "
        f"€{price_eur:,.0f} (75cl · 낙찰가+구매수수료·VAT 포함 · 소매가 아님)"
    )


async def fetch_idealwine_quote(
    client: httpx.AsyncClient,
    *,
    wine_name: str | None,
    producer: str | None,
    vintage: int | None,
    fx_rates: dict[str, float],
) -> IdealwineQuote | None:
    """Search → match → fetch price page → verify exact vintage/75cl/producer → convert."""
    if vintage is None or int(vintage) < 1900:
        return None
    if not (wine_name or "").strip():
        return None
    query = clean_idealwine_query(wine_name, producer)
    if not query:
        return None
    docs = await search_idealwine_products(client, query)
    if not docs:
        return None
    doc = find_idealwine_product(docs, wine_name=wine_name, producer=producer)
    if not doc:
        IDEALWINE_STATS["no_match"] += 1
        return None
    try:
        product_id = int(doc["id"])
    except (KeyError, TypeError, ValueError):
        return None
    html_body = await fetch_idealwine_page(client, product_id, int(vintage))
    if not html_body:
        return None
    info = parse_idealwine_price_page(html_body, product_id=product_id, vintage=int(vintage))
    if not info:
        IDEALWINE_STATS["page_parse_rejected"] += 1
        return None
    # Re-verify against the actual page product (not just the search hit).
    if not idealwine_candidate_matches(
        wine_name=wine_name,
        producer=producer,
        candidate_name=info.get("product_name"),
        estate_name=info.get("estate_name"),
        appellation=info.get("appellation"),
    ):
        IDEALWINE_STATS["page_mismatch"] += 1
        return None
    usd, krw = eur_to_usd_krw(float(info["price_eur"]), fx_rates)
    return IdealwineQuote(
        product_id=int(info.get("product_id") or product_id),
        vintage=int(info["vintage"]),
        price_eur=float(info["price_eur"]),
        price_usd=usd,
        price_krw=krw,
        url=str(info.get("url") or f"{IDEALWINE_PAGE_BASE}/{product_id}-{vintage}"),
        product_name=str(info.get("product_name") or ""),
        estate_name=info.get("estate_name"),
        appellation=info.get("appellation"),
        basis=build_idealwine_basis(float(info["price_eur"]), int(info["vintage"])),
    )


def idealwine_targets(limit: int, *, min_landed_krw: int | None = None) -> list[Any]:
    """High-value collector/old-vintage wines with NO overseas price at all.

    Only wines whose in-stock landed price is >= IDEALWINE_MIN_LANDED_KRW (default
    500,000 KRW) are eligible — the 10–20만원 main target is never touched. Wines that
    already have any non-Korean overseas price (Vivino api median, merchant price,
    neighbour estimate, or an earlier iDealwine quote) are excluded so nothing is
    overwritten.
    """
    threshold = int(min_landed_krw if min_landed_krw is not None else IDEALWINE_MIN_LANDED_KRW)
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT w.id, w.wine_key, w.english_name, w.canonical_name, w.korean_name,
                   w.producer, w.vintage, w.is_nv, w.country,
                   MAX(CASE WHEN o.in_stock = 1 THEN o.landed_krw END) AS max_landed
            FROM wines w
            JOIN offers o ON o.wine_id = w.id
            WHERE w.vintage IS NOT NULL
              AND w.is_nv = 0
              AND w.vintage >= 1900
              AND (w.vivino_price_usd IS NULL OR UPPER(COALESCE(w.vivino_market_country, '')) IN ('', 'KR'))
              AND COALESCE(w.fair_price_source, '') != 'idealwine_eu'
            GROUP BY w.id
            HAVING max_landed IS NOT NULL AND max_landed >= ?
            ORDER BY max_landed DESC, w.id
            LIMIT ?
            """,
            (threshold, max(0, int(limit))),
        ).fetchall()
    return list(rows)


async def run_idealwine_sync(
    *,
    limit: int = 40,
    fx_rates: dict[str, float] | None = None,
    min_landed_krw: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fill iDealwine auction estimates for up to ``limit`` high-value unpriced wines."""
    from app.services.fx import get_cached_fx_rates
    from app.services.pipeline import rescore_all_offers

    rates = fx_rates or get_cached_fx_rates()
    targets = idealwine_targets(limit, min_landed_krw=min_landed_krw)
    now_iso = datetime.now(timezone.utc).isoformat()

    priced = 0
    considered = 0
    if targets and not idealwine_paused():
        own_client = client is None
        if own_client:
            client = httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT})
        try:
            for row in targets:
                if idealwine_paused():
                    break
                considered += 1
                wine_name = row["english_name"] or row["canonical_name"]
                quote = await fetch_idealwine_quote(
                    client,
                    wine_name=wine_name,
                    producer=row["producer"],
                    vintage=row["vintage"],
                    fx_rates=rates,
                )
                if not quote:
                    continue
                with get_conn() as conn:
                    cur = conn.execute(
                        """
                        UPDATE wines SET
                            vivino_price_usd = ?,
                            vivino_price_krw = ?,
                            vivino_market_country = ?,
                            vivino_price_basis = ?,
                            fair_price_krw = ?,
                            fair_price_source = ?,
                            fair_price_confidence = ?,
                            enriched_at = ?,
                            enrich_attempts = 0,
                            enrich_next_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                          AND (vivino_price_usd IS NULL
                               OR UPPER(COALESCE(vivino_market_country, '')) IN ('', 'KR'))
                        """,
                        (
                            quote.price_usd,
                            quote.price_krw,
                            IDEALWINE_MARKET,
                            quote.basis,
                            quote.price_krw,
                            IDEALWINE_PRICE_SOURCE,
                            IDEALWINE_PRICE_CONFIDENCE,
                            now_iso,
                            now_iso,
                            row["id"],
                        ),
                    )
                    if cur.rowcount:
                        priced += 1
        finally:
            if own_client:
                await client.aclose()

    if priced:
        rescore_all_offers(fx_rates=rates, record_snapshot=False)

    return {
        "status": "paused" if idealwine_paused() else "ok",
        "candidates": len(targets),
        "considered": considered,
        "priced": priced,
        "idealwine_stats": dict(IDEALWINE_STATS),
        "paused": idealwine_paused(),
    }
