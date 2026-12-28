"""EU retail shelf-price collector (Millesima FR / Tannico IT) for ordinary 75cl bottles.

Why this exists
---------------
The app's main target is everyday direct-import wine: **<= 1,000,000 KRW landed,
especially the 10–20만원 band**. Vivino's official market median (``vivino_api_median``)
is the primary overseas benchmark, but Vivino's WAF keeps refusing requests (403), and
iDealwine (``idealwine.py``) is an *auction* estimate restricted to collector wines
(>= 500,000 KRW). This module adds two ordinary **retail shelf-price** shops that carry
standard French / Italian retail wine and answer 200 OK without a bot challenge:

* **Millesima** (``www.millesima.com``, France, EUR, "Incl. VAT") — French retail.
* **Tannico** (``www.tannico.com`` → ``www.tannico.it``, Italy, EUR, VAT included).
  Tannico is a Shopify storefront that localises by IP: from a US server
  ``www.tannico.com/search?q=...`` answers in **USD** (``Shopify.country = "US"``).
  Passing ``country=IT`` redirects to the Italian EUR storefront (``www.tannico.it``,
  ``Shopify.currency.active = "EUR"``), which is what this collector requests. A response
  that is not in EUR is rejected, never stored as USD.

How the pages are read (verified live, 28 Dec 2026)
---------------------------------------------------
* Millesima search: ``GET https://www.millesima.com/search?searchTerm=<wine without vintage>``
  (the old ``/search?q=`` URL only 302-redirects to the homepage — no results). Product
  cards are ``data-rbf="listing-product-card"`` blocks with
  ``listing-product-card-name-link`` (title incl. vintage), ``...-producer-link``,
  ``...-price`` (the *shown* price can be a case price!) and ``...-format`` ``<option>``
  labels such as ``1 Bottle (75cL) - €76.00`` / ``a box of 6 Bottles (75cl) - €444.00``.
  The single 75cl bottle option is selected from the option list, never the shown price.
* Tannico search: ``GET https://www.tannico.com/search?q=<wine without vintage>&country=IT``
  → 301 to ``www.tannico.it/search``. Cards are ``<product-card>`` blocks with
  ``a.product-card__link`` (title ``"<wine> <vintage> - <producer>"``),
  ``span.card-brand`` (producer), ``span[data-product-price]`` (``"74,24 €"``) and
  ``span.pc-specs`` (vintage or ``NV`` / ABV / ``"0,75 L"``).

Guards (precision over recall — a wrong price is worse than no price)
---------------------------------------------------------------------
* **Exact vintage**: the card's vintage must equal the local wine's vintage; NV cards,
  other vintages and substituted vintages are rejected. NV local rows are not candidates.
* **Single 75cl (750ml) bottle only**: cases / boxes / coffrets / magnums / half bottles
  are rejected (Millesima: chosen from the format options; Tannico: ``pc-specs`` volume
  must be 0,75 L and the title must not name a magnum / half / case).
* **Name + producer match**: cuvée compatibility (``is_cuvee_compatible``, rejects second
  wines / rosé / Grand Cru tier flips), the local producer's words must appear in the
  candidate, and the candidate may only add appellation/estate words — any other extra
  cuvée word rejects the card.
* **Overseas-price protection**: only wines with **no non-Korean overseas price yet** are
  targets. An existing ``US/vivino_api_median`` (or any other overseas price) is never
  overwritten, both in the target query and in the UPDATE ``WHERE`` clause.

VAT / currency
--------------
EU shelf prices include VAT (Millesima "Incl. VAT": French 20%; Tannico Italy: 22%).
The stored benchmark is the ex-VAT EUR price converted to USD with the app's KRW cross
rates (``idealwine.eur_to_usd_krw``), matching the README rule "EU·영국 마켓 ÷1.20
(부가세 제거)". Every basis string shows the shop, the VAT-included EUR price, the
ex-VAT EUR and the USD benchmark.

Storage
-------
``vivino_price_usd`` = ex-VAT USD, ``vivino_market_country = "EU"``,
``vivino_price_basis`` = ``eu_retail_eur · ...``, ``fair_price_source`` =
``millesima_eu`` / ``tannico_eu`` / ``eu_retail_consensus`` (clearly distinct from the
auction ``idealwine_eu`` which is forced to low confidence), ``fair_price_confidence`` =
``medium`` (single shop) / ``high`` (two shops agree within 1.6x), and
``benchmark_sources_json`` = the individual shop quotes.

Politeness: one serialized request slot with ``EU_RETAIL_MIN_INTERVAL`` seconds between
requests; any 403/429 (or a bot-challenge page) immediately pauses that shop for
``EU_RETAIL_PAUSE_MINUTES`` — no retries, same as the iDealwine collector.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import html as html_lib
import json
import logging
import random
import re
import time
from typing import Any

import httpx

from app.config import (
    EU_RETAIL_MAX_LANDED_KRW,
    EU_RETAIL_MIN_INTERVAL,
    EU_RETAIL_PAUSE_MINUTES,
    USER_AGENT,
)
from app.database import get_conn, init_db
from app.services.domestic_prices import GENERIC_NAME_TOKENS, is_cuvee_compatible
from app.services.enrichment import _distinct, _norm_tokens, with_producer
from app.services.idealwine import eur_to_usd_krw

logger = logging.getLogger(__name__)

MILLESIMA_SEARCH_URL = "https://www.millesima.com/search"
TANNICO_SEARCH_URL = "https://www.tannico.com/search"
TANNICO_COUNTRY_PARAM = "IT"

SHOP_LABELS = {"millesima": "Millesima(프랑스)", "tannico": "Tannico(이탈리아)"}
# VAT included in the shelf price: France 20%, Italy 22%.
SHOP_VAT_RATES = {"millesima": 0.20, "tannico": 0.22}
SHOP_PRICE_SOURCES = {"millesima": "millesima_eu", "tannico": "tannico_eu"}
CONSENSUS_PRICE_SOURCE = "eu_retail_consensus"

EU_RETAIL_MARKET = "EU"
EU_RETAIL_PRICE_BASIS_TAG = "eu_retail_eur"
# Two shops agree when their USD benchmarks are within this ratio; otherwise the cheaper
# (lower, conservative) quote is stored at medium confidence.
CONSENSUS_MAX_SPREAD = 1.6

EU_RETAIL_STATS: collections.Counter[str] = collections.Counter()
_retail_locks: dict[int, asyncio.Lock] = {}
_retail_last = 0.0
_retail_paused_until: dict[str, float] = {}


class EuRetailPaused(RuntimeError):
    """Raised internally when a shop refused a request (403/429); polite stop."""


def shop_paused(shop: str) -> bool:
    return time.monotonic() < _retail_paused_until.get(shop, 0.0)


def paused_shops() -> list[str]:
    return [s for s, until in _retail_paused_until.items() if time.monotonic() < until]


def any_shop_paused() -> bool:
    return bool(paused_shops())


def _pause_shop(shop: str) -> None:
    _retail_paused_until[shop] = time.monotonic() + EU_RETAIL_PAUSE_MINUTES * 60
    logger.warning(
        "%s refused a request; pausing %s for %d minutes", shop, shop, EU_RETAIL_PAUSE_MINUTES
    )


def reset_eu_retail_state() -> None:
    """Reset pause state and stats (tests / new CLI invocation)."""
    global _retail_last
    _retail_last = 0.0
    _retail_paused_until.clear()
    EU_RETAIL_STATS.clear()


@contextlib.asynccontextmanager
async def _retail_slot():
    """Serialize EU retail requests with a polite gap across both shops."""
    global _retail_last
    lock = _retail_locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())
    async with lock:
        min_gap = EU_RETAIL_MIN_INTERVAL + random.uniform(
            0.0, 0.5 if EU_RETAIL_MIN_INTERVAL > 0 else 0.0
        )
        wait = _retail_last + min_gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            yield True
        finally:
            _retail_last = time.monotonic()


@dataclass
class EuRetailQuote:
    shop: str
    title: str
    producer: str | None
    vintage: int
    price_eur: float  # VAT-included shelf price for ONE 75cl bottle
    vat_rate: float
    price_eur_ex_vat: float
    price_usd: float
    price_krw: int
    url: str
    match_score: float
    basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "shop": self.shop,
            "title": self.title,
            "producer": self.producer,
            "vintage": self.vintage,
            "price_eur": self.price_eur,
            "vat_rate": self.vat_rate,
            "price_eur_ex_vat": self.price_eur_ex_vat,
            "price_usd": self.price_usd,
            "price_krw": self.price_krw,
            "url": self.url,
            "match_score": self.match_score,
            "basis": self.basis,
        }


# ---------------------------------------------------------------------------
# Small text helpers (pure functions — unit tested with captured HTML)
# ---------------------------------------------------------------------------

def _clean_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(value or "")).strip()


def parse_eur_amount(text: str | None) -> float | None:
    """Parse ``€1,690.00`` or ``1.690,00 €`` / ``74,24 €`` / ``$34.00`` -> float (EUR only)."""
    t = text or ""
    m = re.search(r"€\s*(\d[\d.,]*)", t) or re.search(r"(\d[\d.,]*)\s*€", t)
    if not m:
        return None
    raw = m.group(1).replace(" ", "")
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        if re.search(r",\d{1,2}$", raw):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    else:
        raw = raw.replace(",", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def normalize_volume_cl(text: str | None) -> float | None:
    """Return volume in centilitres (``75cl`` / ``750ml`` / ``0,75 L`` -> 75.0)."""
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(cl|ml|l)\b", text or "", re.I)
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    unit = m.group(2).lower()
    if unit == "l":
        return round(num * 100.0, 2)
    if unit == "ml":
        return round(num / 10.0, 2)
    return round(num, 2)


def clean_retail_query(english_name: str | None, producer: str | None = None) -> str:
    """Wine-level query (no vintage year) for Millesima ``searchTerm`` / Tannico ``q``."""
    full = with_producer(english_name or "", producer)
    q = re.sub(r"[가-힣]+", " ", full or "").strip()
    q = re.sub(r"\b(?:19|20)\d{2}\b", " ", q)
    q = re.sub(r"['\"()\[\],·&]", " ", q)
    q = re.sub(r"[^A-Za-z0-9\u00C0-\u024F\- ]+", " ", q)
    words = q.split()
    if len(words) > 8:
        words = words[:8]
    q = " ".join(words).strip()
    return q[:120] if len(q) >= 3 else ""


# ---------------------------------------------------------------------------
# Millesima
# ---------------------------------------------------------------------------

_WRAPPER_RE = re.compile(r'<div[^>]*class="[^"]*product-card-wrapper[^"]*"[^>]*>')
_CARD_ANCHOR_RE = re.compile(r'<div[^>]*data-rbf="listing-product-card"\s*>')
_PRESENTATION_CASE_RE = re.compile(r"presentation\s+case", re.I)
_MILLESIMA_MULTI_RE = re.compile(
    r"\b(?:box|case|coffret|coffrets|caisse|carton|assortment|trio|set|pack|packet|"
    r"magnum|jeroboam|mathusalem|salmanazar|balthazar|nabuchodonosor|imperial|double|half|demi)\b",
    re.I,
)


def parse_millesima_cards(body: str) -> list[dict[str, Any]]:
    """Parse Millesima search-result product cards (``data-rbf="listing-product-card"``)."""
    cards: list[dict[str, Any]] = []
    body = body or ""
    boundaries = [m.start() for m in _WRAPPER_RE.finditer(body)]
    if boundaries:
        segments = [
            body[b : (boundaries[i + 1] if i + 1 < len(boundaries) else len(body))]
            for i, b in enumerate(boundaries)
        ]
    else:
        starts = [m.start() for m in _CARD_ANCHOR_RE.finditer(body)]
        segments = [
            body[s : (starts[i + 1] if i + 1 < len(starts) else len(body))]
            for i, s in enumerate(starts)
        ]
    for card in segments:
        if "listing-product-card-name-link" not in card:
            continue
        if len(card) > 60000:
            card = card[:60000]
        nm = re.search(
            r'<a[^>]*href="([^"]+)"[^>]*data-rbf="listing-product-card-name-link"[^>]*>(.*?)</a>',
            card,
            re.S,
        ) or re.search(
            r'<a[^>]*data-rbf="listing-product-card-name-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            card,
            re.S,
        )
        if not nm:
            continue
        href, title = nm.group(1), _clean_text(nm.group(2))
        prod = re.search(r'data-rbf="listing-product-card-producer-link"[^>]*>(.*?)</a>', card, re.S)
        producer = _clean_text(prod.group(1)) if prod else None

        shown_price: float | None = None
        amt = re.search(r'price_module_amount[^>]*>([^<]+)</p>', card)
        if amt:
            shown_price = parse_eur_amount(_clean_text(amt.group(1)))
        vat_included = bool(re.search(r"Incl\.\s*VAT|VAT\s+included", card, re.I))

        options: list[dict[str, Any]] = []
        fmt = re.search(r'data-rbf="listing-product-card-format"[^>]*>(.*?)</select>', card, re.S)
        if fmt:
            for om in re.finditer(r"<option[^>]*>(.*?)</option>", fmt.group(1), re.S):
                label = _clean_text(re.sub(r"<!--.*?-->", "", om.group(1), flags=re.S))
                pm = re.search(r"^(.*?)\s*[-–]\s*(€\s*[\d.,]+|\d[\d.,]*\s*€)\s*$", label)
                options.append(
                    {
                        "label": (pm.group(1).strip() if pm else label),
                        "price_eur": parse_eur_amount(pm.group(2)) if pm else None,
                        "raw": label,
                    }
                )
        avail = re.search(
            r'listing-product-card-availability.*?paragraphMedium[^>]*>([^<]+)<', card, re.S
        )
        cards.append(
            {
                "title": title,
                "href": href,
                "producer": producer,
                "shown_price_eur": shown_price,
                "vat_included": vat_included,
                "options": options,
                "availability": _clean_text(avail.group(1)) if avail else None,
            }
        )
    return cards


def millesima_single_bottle_price(card: dict[str, Any]) -> tuple[float | None, str]:
    """Pick the **single 75cl bottle** price from the card's format options.

    Never returns the shown default price directly: Millesima's default option is often a
    case of 6 (``a box of 6 Bottles (75cl) - €444.00``) while ``1 Bottle (75cL) - €76.00``
    sits further down the option list. Cases / boxes / magnums / other volumes are skipped.
    """
    best: tuple[int, float, str] | None = None
    for opt in card.get("options") or []:
        label = str(opt.get("label") or "")
        price = opt.get("price_eur")
        if not price or price <= 0:
            continue
        low = label.lower()
        vol = normalize_volume_cl(low)
        if vol is None or abs(vol - 75.0) > 0.01:
            continue
        stripped = _PRESENTATION_CASE_RE.sub(" ", low)
        if not re.search(r"\b(?:bottle|bouteille)\b", stripped):
            continue
        if _MILLESIMA_MULTI_RE.search(stripped):
            continue
        if re.search(r"\b[2-9]\d*\s*(?:bottles?|bouteilles?)\b", stripped):
            continue
        # Prefer the plain bottle over "bottle in presentation case" (gift packaging).
        rank = 1 if re.search(r"presentation|gift|cadeau", low) else 0
        if best is None or rank < best[0]:
            best = (rank, float(price), label)
    if not best:
        return None, ""
    return best[1], best[2]


# ---------------------------------------------------------------------------
# Tannico
# ---------------------------------------------------------------------------

_TANNICO_BAD_FORMAT_RE = re.compile(
    r"\b(?:magnum|jeroboam|mathusalem|salmanazar|balthazar|nabuchodonosor|imperial|"
    r"mezza\s+bottiglia|half)\b"
    r"|\b(?:0[.,]375|0[.,]5|1[.,]5|3|4[.,]5|6|9|12|15|18)\s*(?:l|lt)\b"
    r"|\b(?:cassa|cassetta|confezione|lotto|set|trio)\b"
    r"|\b[2-9]\d*\s*(?:bottiglie|bottles?)\b",
    re.I,
)


def parse_tannico_cards(body: str) -> list[dict[str, Any]]:
    """Parse Tannico (Shopify) search-result ``<product-card>`` blocks."""
    cards: list[dict[str, Any]] = []
    for cm in re.finditer(r"<product-card\b.*?</product-card>", body or "", re.S):
        c = cm.group(0)
        tm = re.search(
            r'<a[^>]*href="([^"]+)"[^>]*class="product-card__link"[^>]*>(.*?)</a>', c, re.S
        ) or re.search(
            r'<a[^>]*class="product-card__link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', c, re.S
        )
        if not tm:
            continue
        href, title = tm.group(1), _clean_text(tm.group(2))
        bm = re.search(r'class="[^"]*card-brand[^"]*">([^<]*)<', c)
        producer = _clean_text(bm.group(1)) if bm else None
        pm = re.search(r"<span[^>]*data-product-price[^>]*>([^<]*)</span>", c)
        price_text = _clean_text(pm.group(1)) if pm else ""
        price_eur = parse_eur_amount(price_text) if "€" in price_text else None

        sp = re.search(r'<span class="pc-specs[^"]*">((?:<span[^>]*>[^<]*</span>)+)', c, re.S)
        specs = [_clean_text(x) for x in re.findall(r"<span[^>]*>([^<]*)</span>", sp.group(1))] if sp else []
        year: int | None = None
        volume_cl: float | None = None
        for s in specs:
            if re.fullmatch(r"(?:19|20)\d{2}", s):
                year = int(s)
            elif re.fullmatch(r"NV", s, re.I):
                year = 0
            else:
                v = normalize_volume_cl(s)
                if v is not None:
                    volume_cl = v
        if volume_cl is None:
            for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(?:l|lt|ml|cl)\b", title, re.I):
                v = normalize_volume_cl(m.group(0))
                if v:
                    volume_cl = v
                    break
        cards.append(
            {
                "title": title,
                "href": href,
                "producer": producer,
                "price_eur": price_eur,
                "price_text": price_text,
                "year": year,
                "volume_cl": volume_cl,
                "specs": specs,
            }
        )
    return cards


def tannico_single_bottle_ok(card: dict[str, Any]) -> bool:
    """True only for a single 750ml bottle (Tannico ``pc-specs`` volume = 0,75 L)."""
    vol = card.get("volume_cl")
    if vol is None or abs(float(vol) - 75.0) > 0.01:
        return False
    return not bool(_TANNICO_BAD_FORMAT_RE.search(card.get("title") or ""))


def _tannico_currency(body: str) -> str | None:
    m = re.search(r'Shopify\.currency\s*=\s*\{\s*"active"\s*:\s*"([A-Z]{3})', body or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Candidate matching (name + producer + exact vintage)
# ---------------------------------------------------------------------------

_ESTATE_WORDS = {
    "tenuta", "tenute", "podere", "fattoria", "cantina", "cantine", "azienda", "agricola",
    "maison", "villa", "casa", "bodega", "bodegas", "weingut", "quinta", "estate", "cellar",
    "cellars", "domaines", "chateaux", "domaine", "chateau",
}
_ALLOWED_EXTRA = set(GENERIC_NAME_TOKENS) | _ESTATE_WORDS


def vintage_in_title(title: str | None) -> int | None:
    """Last 4-digit vintage year in a retail card title (Millesima appends it)."""
    years = [int(y) for y in re.findall(r"\b((?:19|20)\d{2})\b", title or "")]
    return years[-1] if years else None


def retail_candidate_matches(
    *,
    wine_name: str | None,
    producer: str | None,
    vintage: int,
    candidate_title: str | None,
    candidate_producer: str | None,
    candidate_year: int | None = None,
) -> tuple[bool, str, float]:
    """Strict name + producer + exact-vintage check for a retail card.

    Returns ``(ok, reason, overlap)``. Precision over recall: a different vintage,
    different producer, second wine / rosé / tier flip (``is_cuvee_compatible``), or a
    candidate cuvée word that is not in the local name (beyond appellation/estate words)
    all reject the card.
    """
    if not wine_name or not candidate_title:
        return False, "empty", 0.0
    year = candidate_year if candidate_year is not None else vintage_in_title(candidate_title)
    if year is None or year == 0:
        return False, "no_vintage", 0.0
    if int(year) != int(vintage):
        return False, "vintage_mismatch", 0.0

    local_full = with_producer(wine_name, producer)
    cand_title_clean = re.sub(r"\([^)]*\)", " ", candidate_title or "")
    cand_title_clean = re.sub(r"\b(?:19|20)\d{2}\b", " ", cand_title_clean)
    cand_full = f"{cand_title_clean} {candidate_producer or ''}"
    if not is_cuvee_compatible(local_full, cand_full):
        return False, "cuvee_incompatible", 0.0

    q_all = _norm_tokens(local_full + " " + (producer or ""))
    q_dist = _distinct(q_all)
    c_all = _norm_tokens(cand_full)
    c_dist = _distinct(c_all)
    if not q_dist or not c_dist:
        return False, "empty_tokens", 0.0

    p_dist = _distinct(_norm_tokens(producer or ""))
    if p_dist and len(p_dist & c_all) / len(p_dist) < 0.8:
        return False, "producer_mismatch", 0.0

    cp_dist = _distinct(_norm_tokens(candidate_producer or ""))
    extra = c_dist - q_dist - cp_dist - _ALLOWED_EXTRA
    if extra:
        return False, "extra_tokens:" + ",".join(sorted(extra)), 0.0
    overlap = len(q_dist & c_dist) / max(1, len(q_dist))
    if overlap < 0.75:
        return False, "low_overlap", 0.0
    return True, "ok", round(overlap, 3)


def find_shop_match(
    body: str,
    shop: str,
    *,
    wine_name: str | None,
    producer: str | None,
    vintage: int,
) -> dict[str, Any] | None:
    """Return the cheapest single-75cl exact-vintage match on a shop search page, or None."""
    cards = parse_millesima_cards(body) if shop == "millesima" else parse_tannico_cards(body)
    EU_RETAIL_STATS[f"{shop}_cards"] += len(cards)
    matches: list[dict[str, Any]] = []
    for card in cards:
        if shop == "millesima":
            price_eur, label = millesima_single_bottle_price(card)
            cand_year = None
            url_path = card.get("href") or ""
            base = "https://www.millesima.com"
        else:
            price_eur = card.get("price_eur")
            label = (card.get("specs") or [""])[-1] if card.get("specs") else ""
            cand_year = card.get("year")
            url_path = card.get("href") or ""
            base = "https://www.tannico.it"
            if not tannico_single_bottle_ok(card):
                price_eur = None
        ok, reason, overlap = retail_candidate_matches(
            wine_name=wine_name,
            producer=producer,
            vintage=vintage,
            candidate_title=card.get("title"),
            candidate_producer=card.get("producer"),
            candidate_year=cand_year,
        )
        if not ok:
            continue
        if not price_eur:
            EU_RETAIL_STATS[f"{shop}_format_rejected"] += 1
            continue
        url = url_path if url_path.startswith("http") else base + url_path
        if "?" in url:  # Tannico card links carry search tracking params (_pos, _sid)
            url = url.split("?", 1)[0]
        matches.append(
            {
                "shop": shop,
                "title": card.get("title"),
                "producer": card.get("producer"),
                "price_eur": float(price_eur),
                "format": label,
                "url": url,
                "match_score": overlap,
            }
        )
    if not matches:
        EU_RETAIL_STATS[f"{shop}_no_match"] += 1
        return None
    # Same wine can appear twice (gift-box / plain packaging variants): take the cheapest
    # single-75cl bottle and keep the lowest-price card.
    best = min(matches, key=lambda m: (m["price_eur"], -m["match_score"]))
    EU_RETAIL_STATS[f"{shop}_matched"] += 1
    return best


# ---------------------------------------------------------------------------
# HTTP fetch with immediate polite pause on 403/429 / challenge pages
# ---------------------------------------------------------------------------

_CHALLENGE_RE = re.compile(
    r"Verifying your connection|Just a moment\.\.\.|Attention Required!\s*\|\s*Cloudflare|cf-chl|__cf_chl",
    re.I,
)


async def fetch_shop_search(client: httpx.AsyncClient, shop: str, query: str) -> str | None:
    """GET a shop's search page. 403/429 or a challenge page pauses that shop at once."""
    if not query:
        return None
    if shop_paused(shop):
        EU_RETAIL_STATS[f"{shop}_skipped_paused"] += 1
        return None
    if shop == "millesima":
        url = MILLESIMA_SEARCH_URL
        params: dict[str, Any] = {"searchTerm": query}
    elif shop == "tannico":
        url = TANNICO_SEARCH_URL
        params = {"q": query, "country": TANNICO_COUNTRY_PARAM}
    else:
        return None
    try:
        async with _retail_slot():
            if shop_paused(shop):
                EU_RETAIL_STATS[f"{shop}_skipped_paused"] += 1
                return None
            resp = await client.get(
                url,
                params=params,
                timeout=25.0,
                follow_redirects=True,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
    except Exception as exc:
        logger.debug("%s search failed (%s): %s", shop, query, exc)
        EU_RETAIL_STATS[f"{shop}_search_error"] += 1
        return None

    if resp.status_code in (403, 429):
        EU_RETAIL_STATS[f"{shop}_http_{resp.status_code}"] += 1
        _pause_shop(shop)
        return None
    if resp.status_code != 200:
        EU_RETAIL_STATS[f"{shop}_http_{resp.status_code}"] += 1
        return None
    body = resp.text or ""
    if _CHALLENGE_RE.search(body[:20000]):
        EU_RETAIL_STATS[f"{shop}_challenge"] += 1
        _pause_shop(shop)
        return None
    if shop == "tannico":
        cur = _tannico_currency(body)
        if cur != "EUR":
            EU_RETAIL_STATS[f"{shop}_currency_{cur or 'unknown'}"] += 1
            logger.debug("Tannico answered in %s, not EUR; skipping", cur)
            return None
    EU_RETAIL_STATS[f"{shop}_search_ok"] += 1
    return body


def build_eu_retail_basis(
    shop: str, title: str, price_eur: float, vat_rate: float, price_eur_ex_vat: float,
    price_usd: float, vintage: int,
) -> str:
    label = SHOP_LABELS.get(shop, shop)
    short = (title or "").strip()[:70]
    return (
        f"{EU_RETAIL_PRICE_BASIS_TAG} · {label} 정가 소매 {short} {vintage} "
        f"€{price_eur:,.2f} VAT {int(round(vat_rate * 100))}% 포함 → 세전 "
        f"€{price_eur_ex_vat:,.2f} → ${price_usd:,.2f} (75cl 1병 · 빈티지 일치)"
    )


def build_consensus_basis(quotes: list[EuRetailQuote], price_usd: float, vintage: int) -> str:
    parts = ", ".join(f"{SHOP_LABELS.get(q.shop, q.shop)} €{q.price_eur:,.2f}" for q in quotes)
    return (
        f"{EU_RETAIL_PRICE_BASIS_TAG} · 유럽 소매 {len(quotes)}곳 일치 ({parts} · VAT 제외) "
        f"→ ${price_usd:,.2f} (75cl 1병 · 빈티지 일치 {vintage})"
    )


def quote_from_match(
    shop: str, match: dict[str, Any], vintage: int, fx_rates: dict[str, float]
) -> EuRetailQuote:
    vat = SHOP_VAT_RATES[shop]
    price_eur = float(match["price_eur"])
    ex_vat = round(price_eur / (1.0 + vat), 2)
    usd, krw = eur_to_usd_krw(ex_vat, fx_rates)
    basis = build_eu_retail_basis(
        shop, str(match.get("title") or ""), price_eur, vat, ex_vat, usd, int(vintage)
    )
    return EuRetailQuote(
        shop=shop,
        title=str(match.get("title") or ""),
        producer=match.get("producer"),
        vintage=int(vintage),
        price_eur=price_eur,
        vat_rate=vat,
        price_eur_ex_vat=ex_vat,
        price_usd=usd,
        price_krw=krw,
        url=str(match.get("url") or ""),
        match_score=float(match.get("match_score") or 0.0),
        basis=basis,
    )


async def fetch_eu_retail_quote(
    client: httpx.AsyncClient,
    shop: str,
    *,
    wine_name: str | None,
    producer: str | None,
    vintage: int | None,
    fx_rates: dict[str, float],
) -> EuRetailQuote | None:
    """Search one shop → parse → exact-vintage/75cl/name match → EUR(ex-VAT)→USD quote."""
    if vintage is None or int(vintage) < 1900:
        return None
    query = clean_retail_query(wine_name, producer)
    if not query:
        return None
    body = await fetch_shop_search(client, shop, query)
    if not body:
        return None
    match = find_shop_match(body, shop, wine_name=wine_name, producer=producer, vintage=int(vintage))
    if not match:
        return None
    return quote_from_match(shop, match, int(vintage), fx_rates)


# ---------------------------------------------------------------------------
# Targets + sync
# ---------------------------------------------------------------------------

def eu_retail_targets(limit: int, *, max_landed_krw: int | None = None) -> list[Any]:
    """Vintage wines <= ``EU_RETAIL_MAX_LANDED_KRW`` (default 1,000,000) with NO overseas price.

    The main target is the 10–20만원 band, so in-stock wines landed at 100,000–300,000 KRW
    are considered first, then the rest of the <= 100만원 range. Wines that already have any
    non-Korean overseas price (``US/vivino_api_median``, neighbour estimate, iDealwine
    auction, or an earlier retail quote) are excluded — nothing existing is overwritten.
    """
    cap = int(max_landed_krw if max_landed_krw is not None else EU_RETAIL_MAX_LANDED_KRW)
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
              AND w.english_name IS NOT NULL
              AND w.english_name GLOB '*[A-Za-z]*'
              AND (w.vivino_price_usd IS NULL OR UPPER(COALESCE(w.vivino_market_country, '')) IN ('', 'KR'))
              AND COALESCE(w.fair_price_source, '') NOT IN ('millesima_eu', 'tannico_eu', 'eu_retail_consensus')
            GROUP BY w.id
            HAVING max_landed IS NOT NULL AND max_landed <= ?
            ORDER BY
              CASE WHEN max_landed BETWEEN 100000 AND 300000 THEN 0 ELSE 1 END,
              ABS(max_landed - 180000),
              w.id
            LIMIT ?
            """,
            (cap, max(0, int(limit))),
        ).fetchall()
    return list(rows)


def combine_quotes(quotes: list[EuRetailQuote], vintage: int) -> dict[str, Any]:
    """Pick the stored benchmark from one or two shop quotes.

    * 1 shop → that shop's source, confidence ``medium``.
    * 2 shops within ``CONSENSUS_MAX_SPREAD`` → median USD, source ``eu_retail_consensus``,
      confidence ``high``.
    * 2 shops far apart → the cheaper (lower, conservative) quote at ``medium``.
    """
    if len(quotes) == 1:
        q = quotes[0]
        return {
            "source": SHOP_PRICE_SOURCES.get(q.shop, f"{q.shop}_eu"),
            "confidence": "medium",
            "price_usd": q.price_usd,
            "price_krw": q.price_krw,
            "basis": q.basis,
            "quotes": quotes,
        }
    ordered = sorted(quotes, key=lambda q: q.price_usd)
    lo, hi = ordered[0], ordered[-1]
    if hi.price_usd <= lo.price_usd * CONSENSUS_MAX_SPREAD:
        usd = round((lo.price_usd + hi.price_usd) / 2.0, 2)
        krw = int(round((lo.price_krw + hi.price_krw) / 2.0))
        return {
            "source": CONSENSUS_PRICE_SOURCE,
            "confidence": "high",
            "price_usd": usd,
            "price_krw": krw,
            "basis": build_consensus_basis(ordered, usd, vintage),
            "quotes": ordered,
        }
    return {
        "source": SHOP_PRICE_SOURCES.get(lo.shop, f"{lo.shop}_eu"),
        "confidence": "medium",
        "price_usd": lo.price_usd,
        "price_krw": lo.price_krw,
        "basis": lo.basis,
        "quotes": ordered,
    }


async def run_eu_retail_sync(
    *,
    limit: int = 30,
    fx_rates: dict[str, float] | None = None,
    max_landed_krw: int | None = None,
    shops: list[str] | tuple[str, ...] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fill EU retail shelf prices for up to ``limit`` <= 100만원 wines without an overseas price."""
    from app.services.fx import get_cached_fx_rates
    from app.services.pipeline import rescore_all_offers

    rates = fx_rates or get_cached_fx_rates()
    shop_list = [s for s in (shops or ["millesima", "tannico"]) if s in SHOP_PRICE_SOURCES]
    targets = eu_retail_targets(limit, max_landed_krw=max_landed_krw)
    now_iso = datetime.now(timezone.utc).isoformat()

    priced = 0
    considered = 0
    matched_by_shop: dict[str, int] = collections.Counter()
    if targets:
        own_client = client is None
        if own_client:
            client = httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT})
        try:
            for row in targets:
                active_shops = [s for s in shop_list if not shop_paused(s)]
                if not active_shops:
                    break
                considered += 1
                wine_name = row["english_name"] or row["canonical_name"]
                quotes: list[EuRetailQuote] = []
                for shop in active_shops:
                    q = await fetch_eu_retail_quote(
                        client,
                        shop,
                        wine_name=wine_name,
                        producer=row["producer"],
                        vintage=row["vintage"],
                        fx_rates=rates,
                    )
                    if q:
                        quotes.append(q)
                        matched_by_shop[shop] += 1
                if not quotes:
                    continue
                chosen = combine_quotes(quotes, int(row["vintage"]))
                sources_json = json.dumps(
                    [q.to_dict() for q in chosen["quotes"]], ensure_ascii=False
                )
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
                            benchmark_sources_json = ?,
                            enriched_at = ?,
                            enrich_attempts = 0,
                            enrich_next_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                          AND (vivino_price_usd IS NULL
                               OR UPPER(COALESCE(vivino_market_country, '')) IN ('', 'KR'))
                        """,
                        (
                            chosen["price_usd"],
                            chosen["price_krw"],
                            EU_RETAIL_MARKET,
                            chosen["basis"],
                            chosen["price_krw"],
                            chosen["source"],
                            chosen["confidence"],
                            sources_json,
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
        "status": "paused" if any_shop_paused() else "ok",
        "candidates": len(targets),
        "considered": considered,
        "priced": priced,
        "matched_by_shop": dict(matched_by_shop),
        "shops": shop_list,
        "paused_shops": paused_shops(),
        "eu_retail_stats": dict(EU_RETAIL_STATS),
    }


def _main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="EU retail shelf-price sync (Millesima / Tannico) for <= 100만원 wines"
    )
    parser.add_argument("--limit", type=int, default=30, help="Max candidate wines to look up")
    parser.add_argument(
        "--shops", nargs="*", default=None, choices=["millesima", "tannico"],
        help="Shops to query (default: both)",
    )
    parser.add_argument(
        "--max-landed-krw", type=int, default=None,
        help="Max in-stock landed price (default: EU_RETAIL_MAX_LANDED_KRW)",
    )
    args = parser.parse_args(argv)
    init_db()
    res = asyncio.run(
        run_eu_retail_sync(limit=args.limit, shops=args.shops, max_landed_krw=args.max_landed_krw)
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
