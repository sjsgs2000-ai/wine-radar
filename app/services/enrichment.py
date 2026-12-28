"""100% Free Wine Enrichment Engine:
1. Vivino All-Vintage Median Overseas Price & Rating (zero tax/margin distortion,
   strict cuvée/tier/color matching, fixes bottle_quantity bug, avoids thin single-vintage outliers!)
2. Dotori Wine (도토리와인) real Korean consumer purchase market prices (min/avg/max + mart/shop sightings)
3. Store-page critic ratings (DirectWine RP/JS/WS/WE, WCellar Vivino)
4. Optional Wine21 non-price tasting notes & 5-step style bars (NEVER uses Wine21 prices!)
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
from dataclasses import dataclass, field, asdict
import html as html_lib
import json
import logging
import random
import re
import statistics
import time
import unicodedata
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.config import (
    ENRICH_SKIP_DOMESTIC,
    USER_AGENT,
    VIVINO_MIN_INTERVAL,
    VIVINO_PAUSE_MINUTES,
    VIVINO_REFUSAL_COOLDOWN_SECONDS,
    VIVINO_REFUSAL_LIMIT,
)
from app.services.geography import GeoMatch, canonicalize_external, merge_geo
from app.services.domestic_market import fetch_dailyshot_prices
from app.services.domestic_prices import (
    DotoriPurchaseSighting,
    fetch_dotori_domestic_price,
    fetch_wine21_tasting_only,
    is_cuvee_compatible,
)

logger = logging.getLogger(__name__)

# Vivino CloudFront WAF blocks bursts with 403/429: enforce single-threaded pacing and pause on refusal.
VIVINO_STATS: collections.Counter[str] = collections.Counter()
_vivino_locks: dict[int, asyncio.Lock] = {}
_vivino_last = 0.0
_vivino_paused_until = 0.0
# Consecutive 403/429 refusals since the last successful (200) response, and the end of a
# short backoff before retrying after the first refusal.
_vivino_refusal_streak = 0
_vivino_cooldown_until = 0.0


def vivino_paused() -> bool:
    return time.monotonic() < _vivino_paused_until


def _pause_vivino() -> None:
    global _vivino_paused_until
    _vivino_paused_until = time.monotonic() + VIVINO_PAUSE_MINUTES * 60
    logger.warning("Vivino refused a lookup; pausing Vivino lookups for %d minutes", VIVINO_PAUSE_MINUTES)


def _note_vivino_refusal(status_code: int) -> None:
    """Count a 403/429; back off briefly on one refusal and pause only after the limit."""
    global _vivino_refusal_streak, _vivino_cooldown_until
    VIVINO_STATS[f"http_{status_code}"] += 1
    _vivino_refusal_streak += 1
    if _vivino_refusal_streak >= max(1, VIVINO_REFUSAL_LIMIT):
        _pause_vivino()
        return
    backoff = VIVINO_REFUSAL_COOLDOWN_SECONDS * (2 ** (_vivino_refusal_streak - 1))
    _vivino_cooldown_until = time.monotonic() + backoff
    logger.warning(
        "Vivino returned %s; backing off %.0fs before retrying (%d/%d consecutive refusals)",
        status_code,
        backoff,
        _vivino_refusal_streak,
        VIVINO_REFUSAL_LIMIT,
    )


def reset_vivino_state() -> None:
    """Reset Vivino rate-limit state and stats (used in tests and batch CLI entrypoints)."""
    global _vivino_last, _vivino_paused_until, _vivino_refusal_streak, _vivino_cooldown_until
    _vivino_last = 0.0
    _vivino_paused_until = 0.0
    _vivino_refusal_streak = 0
    _vivino_cooldown_until = 0.0
    VIVINO_STATS.clear()


@contextlib.asynccontextmanager
async def _vivino_slot():
    """Serialize Vivino requests inside a polite interval and check pause state inside the lock."""
    global _vivino_last
    lock = _vivino_locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())
    async with lock:
        if vivino_paused():
            VIVINO_STATS["skipped_paused"] += 1
            yield False
            return
        cooldown = _vivino_cooldown_until - time.monotonic()
        if cooldown > 0:
            await asyncio.sleep(cooldown)
        min_gap = VIVINO_MIN_INTERVAL + random.uniform(0.0, 0.7 if VIVINO_MIN_INTERVAL > 0 else 0.0)
        wait = _vivino_last + min_gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            yield True
        finally:
            _vivino_last = time.monotonic()


async def _vivino_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 16.0,
) -> httpx.Response | None:
    """GET a Vivino URL with polite pacing and bounded backoff on 403/429.

    Vivino's WAF answers a single request with 403/429 now and then without the whole IP
    being blocked. The old code paused all Vivino lookups for 60 minutes on the first
    refusal, which in a one-shot sync job simply threw away the rest of the run. Now we
    retry after a short backoff, and pause the source only after VIVINO_REFUSAL_LIMIT
    consecutive refusals.
    """
    global _vivino_refusal_streak
    attempts = max(1, VIVINO_REFUSAL_LIMIT)
    for _ in range(attempts):
        if vivino_paused():
            VIVINO_STATS["skipped_paused"] += 1
            return None
        async with _vivino_slot() as allowed:
            if not allowed:
                return None
            resp = await client.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code in (403, 429):
            _note_vivino_refusal(resp.status_code)
            if vivino_paused():
                return None
            continue
        if resp.status_code == 200:
            _vivino_refusal_streak = 0
        return resp
    return None


MULTI_BOTTLE_CASE_RE = re.compile(
    r"\b(?:case\s+of|pack\s+of|set\s+of|coffret|assortment|vertical|\d+\s*[x×]\s*(?:75|750|375|1500)|(?:3|6|12)\s*bottles?)\b",
    re.I,
)
MAGNUM_RE = re.compile(r"\b(?:magnum|1\.5\s*l|1500\s*ml|150\s*cl)\b", re.I)
DOUBLE_MAG_RE = re.compile(r"\b(?:double\s*magnum|jeroboam|3\s*l|3000\s*ml|6\s*l|imperial|methuselah)\b", re.I)
HALF_RE = re.compile(r"\b(?:half\s*bottle|demi|375\s*ml|37\.5\s*cl|0\.375\s*l)\b", re.I)
VINTAGE_RE = re.compile(r"\b(19[0-9]\d|20[0-2]\d)\b")
VIVINO_WINE_ID_RE = re.compile(r"/w/(\d+)")


def extract_vivino_wine_id(url: str | None) -> int | None:
    if not url:
        return None
    m = VIVINO_WINE_ID_RE.search(url)
    return int(m.group(1)) if m else None


@dataclass
class ReferenceQuote:
    source_code: str
    label: str
    market_country: str
    currency: str
    raw_price_fx: float
    ex_tax_krw: int
    adjustment_note: str
    matched_title: str
    url: str | None = None
    is_eu_primary: bool = False
    confidence: str | None = None  # high | medium | low (how well the quotes agree)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class EnrichmentData:
    producer: str | None = None  # Vivino winery name
    vivino_rating: float | None = None
    vivino_ratings_count: int | None = None
    vivino_url: str | None = None
    vivino_wine_id: int | None = None
    vivino_vintage_id: int | None = None
    vivino_vintages: dict[int, int] = field(default_factory=dict)  # year (0 for NV) -> vintage_id
    vivino_price_usd: float | None = None
    vivino_market_country: str | None = None
    vivino_price_basis: str | None = None
    fair_price_krw: int | None = None
    fair_price_source: str | None = None
    fair_price_confidence: str | None = None
    quotes: list[ReferenceQuote] = field(default_factory=list)
    rp_score: int | None = None
    js_score: int | None = None
    ws_critic_score: int | None = None
    we_score: int | None = None
    region: str | None = None
    sub_region: str | None = None
    country: str | None = None
    grapes: str | None = None
    tasting_notes: str | None = None
    aroma_tags: list[str] = field(default_factory=list)
    food_pairing: str | None = None
    style_sweetness: int | None = None
    style_acidity: int | None = None
    style_body: int | None = None
    style_tannin: int | None = None
    image_url: str | None = None
    # Real Korean market prices from Dotori Wine
    domestic_price_min_krw: int | None = None
    domestic_price_avg_krw: int | None = None
    domestic_price_max_krw: int | None = None
    domestic_price_count: int = 0
    domestic_price_source: str | None = None
    domestic_price_url: str | None = None
    dotori_wine_id: int | None = None
    dotori_sightings: list[DotoriPurchaseSighting] = field(default_factory=list)
    # Canonical geography resolved from Vivino / Dotori / Wine21 place strings
    geo: GeoMatch | None = None
    # 데일리샷 domestic listings (None = not searched this time, [] = searched, nothing matched)
    dailyshot_prices: list[Any] | None = None


# Overseas Vivino market prices are used directly (x1.0) without tax/margin distortion;
# only Korean-market prices (tax-included local retail) are excluded as overseas benchmarks.
EU_UK_MARKETS = {
    "FR", "DE", "IT", "ES", "PT", "NL", "BE", "AT", "IE", "DK", "SE", "FI", "GB", "UK", "CH", "LU",
}


def adjust_vivino_price_usd(
    price_usd: float | None, market_country: str | None, wine_country: str | None
) -> float | None:
    if not price_usd or price_usd <= 0:
        return None
    mc = (market_country or "US").upper()
    if mc == "KR":
        return None
    return round(float(price_usd), 2)


def describe_vivino_adjustment(market_country: str | None, wine_country: str | None) -> str:
    mc = (market_country or "US").upper()
    if mc == "KR":
        return "한국 마켓 가격(국내 세금 포함)이라 해외가로 사용하지 않음"
    return f"{mc} 마켓 · 비비노 해외 중앙값 그대로"


def _norm_tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_s = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    ascii_s = re.sub(r"[^a-z0-9]+", " ", ascii_s)
    stop = {
        "the", "de", "du", "des", "la", "le", "les", "et", "and", "of", "wine",
        "red", "white", "chateau", "domaine", "maison", "cru",
        "docg", "doc", "igt", "aoc", "aop", "750ml", "75cl", "bottle", "vintage",
        "classe", "5eme", "2eme", "3eme", "4eme", "vineyards", "winery",
    }
    return {t for t in ascii_s.split() if len(t) >= 2 and t not in stop and not t.isdigit()}


# Tokens shared by thousands of wines: a match on these alone says nothing about the wine
# ("Kusuda Pinot Noir" must not match "Pacific Pinot Pinot Noir").
GENERIC_WINE_TOKENS = {
    "pinot", "noir", "gris", "grigio", "blanc", "chardonnay", "cabernet", "sauvignon", "franc",
    "merlot", "syrah", "shiraz", "grenache", "garnacha", "tempranillo", "riesling", "gamay",
    "nebbiolo", "sangiovese", "malbec", "zinfandel", "chenin", "viognier", "mourvedre",
    "monastrell", "carmenere", "pinotage", "verdejo", "albarino", "gewurztraminer", "gruner",
    "veltliner", "moscato", "muscat", "semillon", "petit", "verdot", "rouge", "rose", "rosado",
    "blanco", "tinto", "rosso", "bianco", "brut", "extra", "nature", "reserve", "reserva",
    "riserva", "grand", "grande", "gran", "premier", "1er", "cuvee", "vieilles", "vignes", "old",
    "vines", "estate", "selection", "classic", "classique", "village", "villages", "vin",
    "vino", "sec", "demi", "millesime", "sparkling", "champagne", "bourgogne", "bordeaux",
    "napa", "valley", "sonoma", "coast", "county", "superiore", "classico", "single", "vineyard",
    "organic", "bio", "blend", "family", "wines", "cellars", "nv", "mv",
}


def with_producer(name: str, producer: str | None) -> str:
    """Prefix a (Latin) producer when the listing title leaves it out ("Meursault Perrières")."""
    if not producer or re.search(r"[가-힣]", producer):
        return name or ""
    p_tokens = _distinct(_norm_tokens(producer))
    if not p_tokens:
        return name or ""
    if not name or re.search(r"[가-힣]", name):
        # Producer + a Korean cuvée name would match the house's best-known wine instead;
        # Korean titles get their English name from Dotori (see enrich_wine_record).
        return name or ""
    if p_tokens <= _norm_tokens(name):
        return name
    return f"{producer} {name}"


def _distinct(tokens: set[str]) -> set[str]:
    return {t for t in tokens if t not in GENERIC_WINE_TOKENS}


def _clean_vivino_query_no_vintage(english_name: str) -> str:
    """Build a wine-level query WITHOUT vintage year so Vivino returns multiple vintages for stable median pricing."""
    q = re.sub(r"[가-힣]+", " ", english_name or "").strip()
    q = VINTAGE_RE.sub(" ", q)
    q = re.sub(r"['\"()\[\],·]+", " ", q)
    q = re.sub(r"\b(750ml|1500ml|375ml|5eme|2eme|3eme|4eme|classe|docg|doc|aoc|aop)\b", " ", q, flags=re.I)
    tokens: list[str] = []
    seen_lower: set[str] = set()
    for tok in q.split():
        low = tok.lower()
        if tokens and low == tokens[-1].lower():
            continue
        if len(tokens) >= 2 and low in seen_lower and low not in ("de", "la", "le"):
            continue
        seen_lower.add(low)
        tokens.append(tok)
        if len(tokens) >= 7:
            break
    cleaned = " ".join(tokens).strip()
    return cleaned if len(cleaned) >= 4 else ""


def _scale_to_750ml(title: str, raw_price: float) -> tuple[float | None, str]:
    if MULTI_BOTTLE_CASE_RE.search(title) or DOUBLE_MAG_RE.search(title):
        return None, ""
    if MAGNUM_RE.search(title):
        return raw_price * 0.5, "매그넘→750ml 환산"
    if HALF_RE.search(title):
        return raw_price * 2.0, "하프→750ml 환산"
    return raw_price, ""


def compute_fair_ex_tax_krw(
    quotes: list[ReferenceQuote],
) -> tuple[int | None, str | None, str | None]:
    valid = [q for q in quotes if q.ex_tax_krw and q.ex_tax_krw >= 8000]
    if not valid:
        return None, None, None
    if len(valid) == 1:
        q = valid[0]
        return q.ex_tax_krw, q.source_code, q.confidence or "single"
    if len(valid) == 2:
        q1, q2 = sorted(valid, key=lambda x: x.ex_tax_krw)
        spread = q2.ex_tax_krw / max(1, q1.ex_tax_krw)
        if spread <= 1.75:
            return int(round((q1.ex_tax_krw + q2.ex_tax_krw) / 2.0)), "free_consensus_2", "medium"
        eu_pref = [q for q in valid if q.is_eu_primary]
        if eu_pref:
            return eu_pref[0].ex_tax_krw, eu_pref[0].source_code, "medium"
        return q1.ex_tax_krw, q1.source_code, "single"
    prices = sorted(q.ex_tax_krw for q in valid)
    med = statistics.median(prices)
    inliers = [p for p in prices if 0.55 * med <= p <= 1.65 * med]
    return int(round(statistics.median(inliers or prices))), f"free_consensus_{len(inliers or prices)}", "high"


async def extract_store_page_metadata(
    client: httpx.AsyncClient, store_code: str, url: str
) -> EnrichmentData:
    """Extract Vivino & critic scores already published on directwine.shop or wcellar.kr product pages."""
    data = EnrichmentData()
    if store_code not in ("directwine", "wcellar"):
        return data
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return data
        body = resp.text
    except Exception:
        return data

    if store_code == "directwine":
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", body, flags=re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)

        m_viv = re.search(r"비비노\s*평점\s*:?\s*([1-5]\.\d)", text)
        if m_viv:
            data.vivino_rating = float(m_viv.group(1))
        m_vurl = re.search(r"(https?://(?:www\.)?vivino\.com/[^\s\"'<>]+/w/\d+[^\s\"'<>]*)", body)
        if m_vurl:
            data.vivino_url = m_vurl.group(1)
            data.vivino_wine_id = extract_vivino_wine_id(data.vivino_url)
        for pat, attr in (
            (r"(?:로버트\s*파커[^0-9]{0,25}|RP\s*):?\s*(\d{2,3})\b", "rp_score"),
            (r"(?:제임스\s*서클링[^0-9]{0,25}|JS\s*):?\s*(\d{2,3})\b", "js_score"),
            (r"(?:와인\s*스펙테이터[^0-9]{0,25}|WS\s*):?\s*(\d{2,3})\b", "ws_critic_score"),
            (r"(?:와인\s*엔수지애스트[^0-9]{0,25}|WE\s*):?\s*(\d{2,3})\b", "we_score"),
        ):
            m = re.search(pat, text)
            if m and 80 <= int(m.group(1)) <= 100:
                setattr(data, attr, int(m.group(1)))
    elif store_code == "wcellar":
        m_viv = re.search(r"vivino-rating[^>]*>\s*Vivino\s*[★*]\s*([1-5]\.\d)", body, re.I)
        if m_viv:
            data.vivino_rating = float(m_viv.group(1))

    return data


def _extract_vivino_matches(html_body: str) -> tuple[list[dict], str]:
    for m in re.finditer(r'data-[a-z0-9-]+="(\{&quot;[^"]+)"', html_body):
        raw = m.group(1)
        if "initialExploreResults" not in raw:
            continue
        try:
            obj = json.loads(html_lib.unescape(raw))
            res = obj.get("initialExploreResults") or {}
            market = res.get("market") or {}
            cc = str(market.get("country") or obj.get("countryCode") or "us").upper()
            matches = res.get("matches") or []
            if isinstance(matches, list):
                return matches, cc
        except Exception:
            continue
    return [], "US"


def _extract_single_match_usd_price(match_item: dict, fx_rates: dict[str, float]) -> float | None:
    """Extract TRUE 1-bottle 750ml USD price from a Vivino match.

    CRITICAL FIX: Vivino's `price.amount` is ALREADY the per-bottle price even when
    `bottle_quantity` is 6 or 12 (which indicates merchant inventory/minimum order qty).
    Only `unit_amount > 0` overrides `amount`; we NEVER divide `amount` by `bottle_quantity`.
    """
    prices = match_item.get("prices") or []
    if not prices and match_item.get("price"):
        prices = [match_item["price"]]

    usd_rate = float(fx_rates.get("USD", 1380.0))
    candidates_750: list[float] = []
    candidates_scaled: list[float] = []

    for p in prices:
        if not isinstance(p, dict):
            continue
        # Prefer unit_amount if explicitly populated (>0), else amount (which is already per-bottle)
        unit_amt = float(p.get("unit_amount") or 0)
        raw_amt = float(p.get("amount") or 0)
        per_bottle_amt = unit_amt if unit_amt > 0 else raw_amt
        if per_bottle_amt <= 0:
            continue

        cur = str((p.get("currency") or {}).get("code") or "USD").upper()
        cur_rate = float(fx_rates.get(cur, usd_rate))
        usd_val = (per_bottle_amt * cur_rate) / usd_rate if usd_rate > 0 else per_bottle_amt

        vol = int((p.get("bottle_type") or {}).get("volume_ml") or 750)
        if 700 <= vol <= 800:
            candidates_750.append(usd_val)
        elif vol == 1500:
            candidates_scaled.append(usd_val * 0.5)
        elif vol == 375:
            candidates_scaled.append(usd_val * 2.0)

    if candidates_750:
        return statistics.median(candidates_750)
    if candidates_scaled:
        return statistics.median(candidates_scaled)
    return None


# A seller that lists one flat price for many vintages (often a placeholder or an
# old-stock price) is not a market signal: an identical amount on this many vintages
# is counted as a single listing and dropped when other quotes exist.
FLAT_PRICE_MIN_VINTAGES = 3
FLAT_OUTLIER_BAND = (0.6, 1.6)
# Exact-vintage quote is trusted when it sits within this band of the neighbour consensus.
EXACT_AGREEMENT_BAND = (0.6, 1.7)


def _weighted_median(pairs: list[tuple[float, float]]) -> float:
    """Median of (value, weight) pairs."""
    pairs = sorted(pairs)
    total = sum(w for _, w in pairs)
    acc = 0.0
    for value, weight in pairs:
        acc += weight
        if acc >= total / 2:
            return value
    return pairs[-1][0]


def _compute_robust_entries_usd(
    entries: list[tuple[int | None, float]],
    target_vintage: int | None,
    *,
    prefix: str = "비비노",
) -> tuple[float | None, str, str | None]:
    """Compute a robust vintage-aware USD price from deduplicated (year, usd) pairs."""
    if not entries:
        return None, "", None

    # 2. flat-price listings
    by_amount: dict[float, int] = {}
    for _, p in entries:
        by_amount[round(p, 2)] = by_amount.get(round(p, 2), 0) + 1
    flat = {a for a, n in by_amount.items() if n >= FLAT_PRICE_MIN_VINTAGES}
    flat_dropped = 0
    if flat:
        kept = [e for e in entries if round(e[1], 2) not in flat]
        if len(kept) >= 2:
            # Only an outlier flat price is dropped: a common shelf price ($169.99 on three
            # vintages) is real market data; $1,225 on four vintages of a $500 wine is not.
            ref = statistics.median(p for _, p in kept)
            lo, hi = FLAT_OUTLIER_BAND
            bad = {a for a in flat if not (lo * ref <= a <= hi * ref)}
            if bad:
                before = len(entries)
                entries = [e for e in entries if round(e[1], 2) not in bad]
                flat_dropped = before - len(entries)

    # 3. era cohort
    if target_vintage is None or target_vintage >= 2016:
        cohort = [e for e in entries if e[0] is None or e[0] >= 2015]
    else:
        cohort = [e for e in entries if e[0] is not None and abs(e[0] - target_vintage) <= 8]
    pool = cohort or entries

    def distance(yr: int | None) -> float:
        if target_vintage is None or yr is None:
            return 0.0 if (target_vintage is None and yr is None) else 3.0
        return float(abs(yr - target_vintage))

    def neighbour_consensus(items: list[tuple[int | None, float]]) -> float | None:
        if not items:
            return None
        wmed = _weighted_median([(p, 1.0 / (1.0 + distance(y) / 3.0)) for y, p in items])
        inliers = [(y, p) for y, p in items if 0.5 * wmed <= p <= 2.0 * wmed]
        return _weighted_median([(p, 1.0 / (1.0 + distance(y) / 3.0)) for y, p in inliers or items])

    note = f" · 일괄가 {flat_dropped}개 제외" if flat_dropped else ""
    exact = next((p for y, p in pool if y == target_vintage), None) if target_vintage else None
    if exact is None and target_vintage is None:
        exact = next((p for y, p in pool if y is None), None)
    neighbours = [(y, p) for y, p in pool if not (y == target_vintage or (target_vintage is None and y is None))]
    nb = neighbour_consensus(neighbours)
    label_year = f"{target_vintage} 빈티지" if target_vintage else "NV"

    if exact is not None:
        if nb is None:
            return round(exact, 2), f"{prefix} {label_year} 시세 (비교 빈티지 없음){note}", "low"
        lo, hi = EXACT_AGREEMENT_BAND
        if lo * nb <= exact <= hi * nb:
            conf = "high" if len(neighbours) >= 2 else "medium"
            return round(exact, 2), f"{prefix} {label_year} 시세 (주변 {len(neighbours)}개 빈티지와 일치){note}", conf
        blended = _weighted_median([(exact, 1.0)] + [(p, 1.0 / (1.0 + distance(y) / 3.0)) for y, p in neighbours])
        return round(blended, 2), f"{prefix} 빈티지 가중 중앙값 ({label_year} 시세가 주변과 차이 큼){note}", "low"

    if nb is None:
        return None, "", None
    n = len(neighbours)
    spread = max(p for _, p in neighbours) / max(1e-6, min(p for _, p in neighbours))
    if n >= 3 and spread <= 2.5:
        conf = "medium"
    elif n >= 2:
        conf = "low" if spread > 2.5 else "medium"
    else:
        conf = "low"
    nearest = min(neighbours, key=lambda e: distance(e[0]))[0]
    near_txt = f", 가장 가까운 {nearest}년" if nearest else ""
    return round(nb, 2), f"{prefix} 빈티지 가중 중앙값 ({n}개 빈티지{near_txt}){note}", conf


def _compute_robust_all_vintage_usd(
    same_wine_items: list[dict],
    target_vintage: int | None,
    fx_rates: dict[str, float],
) -> tuple[float | None, str, str | None]:
    """Vintage-aware overseas price from the per-vintage Vivino quotes of ONE wine."""
    per_year: dict[int | None, list[float]] = {}
    for it in same_wine_items:
        p_usd = _extract_single_match_usd_price(it, fx_rates)
        if not p_usd or p_usd < 5.0:
            continue
        yr_raw = (it.get("vintage") or {}).get("year")
        yr = int(yr_raw) if yr_raw and str(yr_raw).isdigit() else None
        per_year.setdefault(yr, []).append(p_usd)
    if not per_year:
        return None, "", None
    entries = [(yr, statistics.median(v)) for yr, v in per_year.items()]
    return _compute_robust_entries_usd(entries, target_vintage, prefix="비비노")


def parse_vivino_wine_page(html_body: str, wine_id: int) -> dict[str, Any] | None:
    """Extract wine_id -> vintage_ids mapping & metadata from window.__PRELOADED_STATE__.winePageInformation."""
    marker = "window.__PRELOADED_STATE__.winePageInformation"
    idx = (html_body or "").find(marker)
    if idx < 0:
        return None
    eq = html_body.find("=", idx + len(marker))
    if eq < 0:
        return None
    brace = html_body.find("{", eq)
    if brace < 0:
        return None
    try:
        info, _ = json.JSONDecoder().raw_decode(html_body, brace)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None

    v_obj = info.get("vintage") or {}
    wine_obj = info.get("wine") or v_obj.get("wine") or {}
    wid = int(wine_obj.get("id") or wine_id)

    vintages: dict[int, int] = {}
    raw_list = (
        wine_obj.get("vintages")
        or info.get("vintages")
        or (v_obj.get("wine") or {}).get("vintages")
        or []
    )
    for item in [*raw_list, v_obj]:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        yr_raw = item.get("year")
        yr = int(yr_raw) if yr_raw and str(yr_raw).isdigit() else 0
        vintages.setdefault(yr, int(item["id"]))

    stats = wine_obj.get("statistics") or v_obj.get("statistics") or {}
    rating = stats.get("wine_ratings_average") or stats.get("ratings_average")
    count = stats.get("wine_ratings_count") or stats.get("ratings_count")

    seo_name = wine_obj.get("seo_name") or v_obj.get("seo_name")
    vivino_url = f"https://www.vivino.com/{seo_name}/w/{wid}" if seo_name else f"https://www.vivino.com/w/{wid}"

    winery_obj = wine_obj.get("winery") or {}
    region_obj = wine_obj.get("region") or {}
    country_obj = region_obj.get("country") or {}
    raw_grapes = (wine_obj.get("style") or {}).get("grapes") or []
    grapes = ", ".join(
        str(g.get("name")).strip() for g in raw_grapes if isinstance(g, dict) and g.get("name")
    )[:120] or None
    img_loc = str((v_obj.get("image") or {}).get("location") or "").strip()

    return {
        "vivino_wine_id": wid,
        "vintages": vintages,
        "vivino_url": vivino_url,
        "vivino_rating": round(float(rating), 2) if rating and float(rating) > 0 else None,
        "vivino_ratings_count": int(count) if count is not None else None,
        "producer": str(winery_obj.get("name")).strip() if winery_obj.get("name") else None,
        "region": str(region_obj.get("name")) if region_obj.get("name") else None,
        "country": str(country_obj.get("name")) if country_obj.get("name") else None,
        "grapes": grapes,
        "image_url": (f"https:{img_loc}" if img_loc.startswith("//") else img_loc) or None,
    }


async def fetch_vivino_wine_vintages(client: httpx.AsyncClient, wine_id: int) -> dict[str, Any] | None:
    """Stage 1b: Fetch a Vivino /w/{wine_id} page once to map every vintage year to its vintage_id."""
    if vivino_paused():
        VIVINO_STATS["skipped_paused"] += 1
        return None
    url = f"https://www.vivino.com/w/{int(wine_id)}"
    try:
        resp = await _vivino_get(
            client,
            url,
            timeout=16.0,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        )
        if resp is None:
            return None
        if resp.status_code in (403, 429):
            return None
        if resp.status_code != 200:
            VIVINO_STATS[f"http_{resp.status_code}"] += 1
            return None
        VIVINO_STATS["wine_page_ok"] += 1
        return parse_vivino_wine_page(resp.text, int(wine_id))
    except Exception as exc:
        logger.debug("Vivino wine page failed (%s): %s", wine_id, exc)
        return None


def parse_vivino_prices_response(
    payload: dict[str, Any], fx_rates: dict[str, float]
) -> tuple[dict[int, dict[str, Any]], str | None]:
    """Parse batched GET /api/prices response -> ({vintage_id: {year, median_usd, price_usd}}, market_country)."""
    prices_root = (payload or {}).get("prices") or {}
    if not isinstance(prices_root, dict):
        return {}, None
    market = prices_root.get("market") or {}
    mc = str(market.get("country") or "").upper() or None
    if mc == "KR":
        return {}, "KR"

    usd_rate = float(fx_rates.get("USD", 1380.0))
    market_cur = str((market.get("currency") or {}).get("code") or "USD").upper()

    def _to_usd(amount: Any, cur_code: str | None) -> float | None:
        try:
            amt = float(amount or 0)
        except (TypeError, ValueError):
            return None
        if amt <= 0:
            return None
        cur = str(cur_code or market_cur).upper()
        if cur == "USD":
            return amt
        cur_rate = float(fx_rates.get(cur, usd_rate))
        return (amt * cur_rate) / usd_rate if usd_rate > 0 else amt

    out: dict[int, dict[str, Any]] = {}
    vmap = prices_root.get("vintages") or {}
    if not isinstance(vmap, dict):
        return {}, mc

    for vid_key, entry in vmap.items():
        if not isinstance(entry, dict):
            continue
        if not str(vid_key).isdigit():
            continue
        # The response map is keyed by the vintage_id we requested. Vivino may put the
        # object of a DIFFERENT available vintage under that key when the requested
        # vintage has no market price (e.g. requesting 14180542 (2015) returned vintage
        # {id: 6041010, year: 2014}). Keep the requested vintage_id as the key and carry
        # the year Vivino actually reported, so a substituted vintage is never mistaken
        # for the requested one.
        vid = int(vid_key)
        v_obj = entry.get("vintage") or {}
        reported_raw = v_obj.get("id")
        reported_id = int(reported_raw) if reported_raw and str(reported_raw).isdigit() else None
        yr_raw = v_obj.get("year")
        yr = int(yr_raw) if yr_raw and str(yr_raw).isdigit() else None

        med_obj = entry.get("median") or {}
        median_usd = _to_usd(med_obj.get("amount"), market_cur) if isinstance(med_obj, dict) else None

        price_obj = entry.get("price") or {}
        price_usd: float | None = None
        if isinstance(price_obj, dict) and price_obj:
            p_cur = str((price_obj.get("currency") or {}).get("code") or market_cur).upper()
            amt_usd = float(price_obj.get("amount_in_usd") or 0)
            if amt_usd > 0 and not float(price_obj.get("unit_amount") or 0):
                raw_usd: float | None = amt_usd
            else:
                unit_amt = float(price_obj.get("unit_amount") or 0)
                raw_amt = float(price_obj.get("amount") or 0)
                raw_usd = _to_usd(unit_amt if unit_amt > 0 else raw_amt, p_cur)
            if raw_usd and raw_usd > 0:
                vol = int((price_obj.get("bottle_type") or {}).get("volume_ml") or 750)
                if vol == 1500:
                    raw_usd *= 0.5
                elif vol == 375:
                    raw_usd *= 2.0
                price_usd = raw_usd

        out[vid] = {
            "vintage_id": vid,
            "year": yr,
            "median_usd": round(median_usd, 2) if median_usd else None,
            "price_usd": round(price_usd, 2) if price_usd else None,
        }
        if reported_id is not None and reported_id != vid:
            out[vid]["reported_vintage_id"] = reported_id
    return out, mc


async def fetch_vivino_batch_prices(
    client: httpx.AsyncClient,
    vintage_ids: list[int],
    fx_rates: dict[str, float],
) -> tuple[dict[int, dict[str, Any]], str | None]:
    """Stage 2: Fetch official Vivino market medians for up to ~35-50 vintage_ids in ONE JSON request."""
    vids = [int(v) for v in dict.fromkeys(vintage_ids) if v]
    if not vids:
        return {}, None
    if vivino_paused():
        VIVINO_STATS["skipped_paused"] += 1
        return {}, None

    params = [("vintage_ids[]", str(v)) for v in vids]
    try:
        resp = await _vivino_get(
            client,
            "https://www.vivino.com/api/prices",
            params=params,
            timeout=16.0,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        if resp is None:
            return {}, None
        if resp.status_code in (403, 429):
            return {}, None
        if resp.status_code != 200:
            VIVINO_STATS[f"http_{resp.status_code}"] += 1
            return {}, None
        VIVINO_STATS["prices_api_ok"] += 1
        return parse_vivino_prices_response(resp.json(), fx_rates)
    except Exception as exc:
        logger.debug("Vivino batch prices failed: %s", exc)
        return {}, None


def select_api_median_price(
    priced_entries: list[tuple[int | None, float | None, float | None]],
    target_vintage: int | None,
) -> tuple[float | None, str, str | None, str | None]:
    """Pick pure overseas USD price from Stage 2 /api/prices rows (year, median_usd, price_usd).

    Returns (usd, basis, confidence, source_code). Prefers Vivino's official market median.

    Vintage guard: only a row whose year equals the requested vintage is stored as that
    vintage's price (``vivino_api_median`` / ``vivino_api_price``). Vivino's /api/prices can
    answer a missing vintage with a neighbouring vintage's price; such rows are returned only
    as an explicit low-confidence estimate labelled ``vivino_api_neighbor_estimate`` so they
    are never mistaken for the exact bottle's market price.
    """
    valid_meds: list[tuple[int | None, float]] = []
    valid_prices: list[tuple[int | None, float]] = []
    for yr, med, pr in priced_entries:
        if med and med >= 5.0:
            valid_meds.append((yr, float(med)))
        if pr and pr >= 5.0:
            valid_prices.append((yr, float(pr)))

    label_year = f"{target_vintage} 빈티지" if target_vintage else "NV"

    def _is_exact(year: int | None) -> bool:
        if target_vintage is None:
            return year is None or year == 0
        return year == target_vintage

    exact_med = next((m for y, m in valid_meds if _is_exact(y)), None)
    if exact_med:
        return round(exact_med, 2), f"비비노 {label_year} 공식 해외 중앙값", "high", "vivino_api_median"

    if valid_meds:
        usd, basis, _conf = _compute_robust_entries_usd(
            valid_meds, target_vintage, prefix="비비노 공식 해외 중앙값"
        )
        if usd:
            return (
                usd,
                f"비비노 주변 빈티지 추정 ({label_year} 시세 없음) · {basis}",
                "low",
                "vivino_api_neighbor_estimate",
            )

    if valid_prices:
        if any(_is_exact(y) for y, _ in valid_prices):
            usd, basis, conf = _compute_robust_entries_usd(
                valid_prices, target_vintage, prefix="비비노"
            )
            if usd:
                return usd, basis, conf, "vivino_api_price"
        else:
            usd, basis, _conf = _compute_robust_entries_usd(
                valid_prices, target_vintage, prefix="비비노"
            )
            if usd:
                return (
                    usd,
                    f"비비노 주변 빈티지 추정 ({label_year} 시세 없음) · {basis}",
                    "low",
                    "vivino_api_neighbor_estimate",
                )

    return None, "", None, None


async def fetch_vivino_enrichment(
    client: httpx.AsyncClient,
    english_name: str,
    vintage: int | None,
    country_hint: str | None,
    fx_rates: dict[str, float],
    producer: str | None = None,
) -> tuple[EnrichmentData, ReferenceQuote | None]:
    """Query Vivino WITHOUT vintage to collect wine_id/vintages & compute stable overseas median price."""
    data = EnrichmentData()
    search_q = _clean_vivino_query_no_vintage(english_name)
    if not search_q:
        return data, None

    if vivino_paused():
        VIVINO_STATS["skipped_paused"] += 1
        return data, None

    url = f"https://www.vivino.com/search/wines?q={quote_plus(search_q)}"
    try:
        resp = await _vivino_get(
            client,
            url,
            timeout=14.0,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        )
        if resp is None:
            return data, None
        if resp.status_code in (403, 429):
            return data, None
        if resp.status_code != 200:
            VIVINO_STATS[f"http_{resp.status_code}"] += 1
            return data, None
        VIVINO_STATS["search_ok"] += 1
        body = resp.text
    except Exception as exc:
        logger.debug("Vivino lookup failed (%s): %s", search_q, exc)
        return data, None

    matches, market_country = _extract_vivino_matches(body)
    data.vivino_market_country = market_country
    if not matches:
        return data, None

    q_tokens = _norm_tokens(english_name)
    if len(q_tokens) < 2:
        return data, None
    q_distinct = _distinct(q_tokens)
    if not q_distinct:
        return data, None
    # Producer tokens that must all appear in the candidate (avoids "Berthaut-Gerbet" ->
    # "Vincent et Denis Berthaut"). Only Latin producer names are usable here.
    prod_tokens = _distinct(_norm_tokens(producer or "")) if producer and not re.search(r"[가-힣]", producer) else set()

    # Group matches by wine.id after STRICT cuvée/tier/color & token compatibility check
    grouped_by_wine_id: dict[int, list[dict]] = {}
    score_by_wine_id: dict[int, float] = {}

    for item in matches[:25]:
        v = item.get("vintage") or {}
        w = v.get("wine") or {}
        wid = w.get("id")
        if not wid:
            continue

        v_name = str(v.get("name") or "")
        w_name = str(w.get("name") or "")
        winery = str((w.get("winery") or {}).get("name") or "")
        cand_full = f"{winery} {w_name} {v_name}"

        if not is_cuvee_compatible(english_name, cand_full):
            continue

        cand_tokens = _norm_tokens(f"{winery} {w_name}")
        if not cand_tokens:
            continue

        overlap = len(q_tokens & cand_tokens)
        prec = overlap / len(cand_tokens)
        rec = overlap / len(q_tokens)
        f1 = (2 * prec * rec) / max(0.01, prec + rec)

        # Strict threshold: avoid wrong producer or wrong climat (e.g. A.F. Gros vs Anne Gros)
        if overlap < min(2, len(q_tokens)) or rec < 0.50 or f1 < 0.52:
            continue
        # Distinctive words (producer / cuvée names, not grapes or styles) must match too.
        cand_distinct = _distinct(cand_tokens)
        d_overlap = len(q_distinct & cand_distinct)
        if d_overlap == 0 or d_overlap / len(q_distinct) < 0.5:
            continue
        winery_tokens = _norm_tokens(winery)
        if prod_tokens and not prod_tokens <= (winery_tokens | cand_tokens):
            continue

        wid_int = int(wid)
        grouped_by_wine_id.setdefault(wid_int, []).append(item)
        if f1 > score_by_wine_id.get(wid_int, 0.0):
            score_by_wine_id[wid_int] = f1

    if not grouped_by_wine_id:
        return data, None

    best_wid = max(score_by_wine_id, key=lambda k: score_by_wine_id[k])
    same_wine_items = grouped_by_wine_id[best_wid]
    data.vivino_wine_id = best_wid

    for it in same_wine_items:
        vi = it.get("vintage") or {}
        if vi.get("id"):
            yr_raw = vi.get("year")
            yr_key = int(yr_raw) if yr_raw and str(yr_raw).isdigit() else 0
            data.vivino_vintages.setdefault(yr_key, int(vi["id"]))

    # Pick representative match (prefer exact vintage for link/image if present, else highest review count)
    rep = same_wine_items[0]
    if vintage:
        for it in same_wine_items:
            if str((it.get("vintage") or {}).get("year")) == str(vintage):
                rep = it
                break
    target_key = int(vintage) if vintage else 0
    if target_key in data.vivino_vintages:
        data.vivino_vintage_id = data.vivino_vintages[target_key]

    v = rep.get("vintage") or {}
    stats = v.get("statistics") or {}
    wine_obj = v.get("wine") or {}

    # Use WINE-LEVEL all-vintages average rating & count (much more reliable than sparse single vintage!)
    rating = stats.get("wine_ratings_average") or stats.get("ratings_average")
    count = stats.get("wine_ratings_count") or stats.get("ratings_count")
    if rating and float(rating) > 0:
        data.vivino_rating = round(float(rating), 2)
    if count is not None:
        data.vivino_ratings_count = int(count)

    seo_name = v.get("seo_name")
    if seo_name:
        data.vivino_url = f"https://www.vivino.com/{seo_name}/w/{best_wid}"
    else:
        data.vivino_url = f"https://www.vivino.com/w/{best_wid}"

    winery_obj = wine_obj.get("winery") or {}
    if winery_obj.get("name"):
        data.producer = str(winery_obj["name"]).strip()

    region_obj = wine_obj.get("region") or {}
    if region_obj.get("name"):
        data.region = str(region_obj["name"])
    country_obj = region_obj.get("country") or {}
    if country_obj.get("name"):
        data.country = str(country_obj["name"])

    style_obj = wine_obj.get("style") or {}
    raw_grapes = style_obj.get("grapes") or []
    if isinstance(raw_grapes, list) and raw_grapes:
        grape_names = [str(g.get("name")).strip() for g in raw_grapes if isinstance(g, dict) and g.get("name")]
        if grape_names:
            data.grapes = ", ".join(grape_names[:3])

    img_obj = v.get("image") or {}
    img_loc = str(img_obj.get("location") or "").strip()
    if img_loc:
        data.image_url = f"https:{img_loc}" if img_loc.startswith("//") else img_loc

    # Compute robust all-vintage median overseas price across all matched vintages of this exact wine_id
    usd_price, price_basis, price_conf = _compute_robust_all_vintage_usd(same_wine_items, vintage, fx_rates)
    quote_obj: ReferenceQuote | None = None
    if usd_price:
        data.vivino_price_usd = usd_price
        data.vivino_price_basis = price_basis
        usd_rate = float(fx_rates.get("USD", 1380.0))
        mc = (market_country or "US").upper()
        wine_country = data.country or country_hint
        adj_usd = adjust_vivino_price_usd(usd_price, mc, wine_country)
        if adj_usd:
            quote_obj = ReferenceQuote(
                source_code="vivino_overseas_median",
                label=f"{price_basis} ({mc})",
                market_country=mc,
                currency="USD",
                raw_price_fx=usd_price,
                ex_tax_krw=int(round(adj_usd * usd_rate)),
                adjustment_note=f"{price_basis} · {describe_vivino_adjustment(mc, wine_country)}",
                matched_title=str(wine_obj.get("name") or v.get("name") or english_name),
                url=data.vivino_url,
                is_eu_primary=mc in EU_UK_MARKETS,
                confidence=price_conf,
            )

    return data, quote_obj


async def enrich_wine_record(
    client: httpx.AsyncClient,
    *,
    store_code: str,
    offer_url: str,
    english_name: str,
    vintage: int | None,
    fx_rates: dict[str, float],
    country_hint: str | None = None,
    korean_name: str | None = None,
    producer: str | None = None,
) -> EnrichmentData:
    """Run 100% free enrichment:
    - Store-page critic scores
    - Vivino all-vintage median overseas price + rating
    - Dotori Wine real Korean consumer purchase market price (min/avg/max + sightings)
    - Optional Wine21 tasting notes / 5-step style bars ONLY (zero Wine21 prices!)
    """
    combined = await extract_store_page_metadata(client, store_code, offer_url)
    english_name = with_producer(english_name, producer)

    await asyncio.sleep(0.18)
    viv_task = fetch_vivino_enrichment(client, english_name, vintage, country_hint, fx_rates, producer=producer)
    dotori_task = fetch_dotori_domestic_price(
        client, english_name=english_name, korean_name=korean_name, producer=producer
    )
    w21_tasting_task = fetch_wine21_tasting_only(
        client, english_name=english_name, korean_name=korean_name
    )
    dailyshot_task = fetch_dailyshot_prices(
        client, english_name=english_name, korean_name=korean_name, producer=producer, vintage=vintage
    )

    if ENRICH_SKIP_DOMESTIC:
        # Overseas server: Korean sites are slow or blocked from abroad and not needed there
        for t in (dotori_task, w21_tasting_task, dailyshot_task):
            t.close()
        viv_data, viv_quote = await viv_task
        dotori_info, w21_meta, dailyshot = None, None, None
    else:
        (viv_data, viv_quote), dotori_info, w21_meta, dailyshot = await asyncio.gather(
            viv_task, dotori_task, w21_tasting_task, dailyshot_task
        )
        combined.dailyshot_prices = dailyshot

    if not viv_data.vivino_price_usd and dotori_info and dotori_info.english_name:
        viv_data2, viv_quote2 = await fetch_vivino_enrichment(
            client, dotori_info.english_name, vintage, country_hint, fx_rates, producer=producer
        )
        if viv_data2.vivino_price_usd or viv_data2.vivino_rating:
            viv_data, viv_quote = viv_data2, viv_quote2

    quotes: list[ReferenceQuote] = []
    if viv_data.vivino_rating and not combined.vivino_rating:
        combined.vivino_rating = viv_data.vivino_rating
    if viv_data.vivino_ratings_count:
        combined.vivino_ratings_count = viv_data.vivino_ratings_count
    if viv_data.vivino_url and not combined.vivino_url:
        combined.vivino_url = viv_data.vivino_url
    if viv_data.vivino_wine_id:
        combined.vivino_wine_id = viv_data.vivino_wine_id
    if viv_data.vivino_vintage_id:
        combined.vivino_vintage_id = viv_data.vivino_vintage_id
    if viv_data.vivino_vintages:
        combined.vivino_vintages = dict(viv_data.vivino_vintages)
    if viv_data.vivino_price_usd:
        combined.vivino_price_usd = viv_data.vivino_price_usd
        combined.vivino_price_basis = viv_data.vivino_price_basis
    if viv_data.vivino_market_country:
        combined.vivino_market_country = viv_data.vivino_market_country
    if viv_data.producer:
        combined.producer = viv_data.producer
    if viv_data.region:
        combined.region = viv_data.region
    if viv_data.country:
        combined.country = viv_data.country
    if viv_data.grapes:
        combined.grapes = viv_data.grapes
    if viv_data.image_url:
        combined.image_url = viv_data.image_url
    if viv_quote:
        quotes.append(viv_quote)

    # Real Korean market prices from Dotori Wine (NEVER Wine21!)
    if dotori_info and (dotori_info.domestic_price_avg_krw or dotori_info.domestic_price_min_krw):
        combined.domestic_price_min_krw = dotori_info.domestic_price_min_krw
        combined.domestic_price_avg_krw = dotori_info.domestic_price_avg_krw
        combined.domestic_price_max_krw = dotori_info.domestic_price_max_krw
        combined.domestic_price_count = dotori_info.domestic_price_count
        combined.domestic_price_source = dotori_info.domestic_source
        combined.domestic_price_url = dotori_info.domestic_url
        combined.dotori_wine_id = dotori_info.dotori_wine_id
        combined.dotori_sightings = dotori_info.recent_sightings
        if dotori_info.grapes:
            combined.grapes = dotori_info.grapes

    # Non-price Korean tasting profile (aromas, food pairing, 5-step style bars) from Wine21
    if w21_meta:
        if w21_meta.grapes and not combined.grapes:
            combined.grapes = w21_meta.grapes
        if w21_meta.tasting_notes:
            combined.tasting_notes = w21_meta.tasting_notes
        if w21_meta.aroma_tags:
            combined.aroma_tags = w21_meta.aroma_tags
        if w21_meta.food_pairing:
            combined.food_pairing = w21_meta.food_pairing
        if w21_meta.style_sweetness:
            combined.style_sweetness = w21_meta.style_sweetness
        if w21_meta.style_acidity:
            combined.style_acidity = w21_meta.style_acidity
        if w21_meta.style_body:
            combined.style_body = w21_meta.style_body
        if w21_meta.style_tannin:
            combined.style_tannin = w21_meta.style_tannin

    # Map every source's place string onto the canonical taxonomy (deepest consistent wins).
    geo = canonicalize_external(viv_data.country, viv_data.region)
    if dotori_info and dotori_info.sub_region:
        geo = merge_geo(geo, canonicalize_external(dotori_info.sub_region)) if geo.depth else canonicalize_external(dotori_info.sub_region)
    if w21_meta and w21_meta.sub_region:
        geo = merge_geo(geo, canonicalize_external(w21_meta.sub_region)) if geo.depth else canonicalize_external(w21_meta.sub_region)
    combined.geo = geo
    combined.country = geo.country
    combined.region = geo.region
    combined.sub_region = geo.sub_region

    combined.quotes = quotes
    fair_krw, fair_src, fair_conf = compute_fair_ex_tax_krw(quotes)
    combined.fair_price_krw = fair_krw
    combined.fair_price_source = fair_src
    combined.fair_price_confidence = fair_conf
    return combined
