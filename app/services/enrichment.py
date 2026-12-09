"""100% Free Wine Enrichment Engine:
1. Vivino All-Vintage Median Overseas Price & Rating (zero tax/margin distortion,
   strict cuvée/tier/color matching, fixes bottle_quantity bug, avoids thin single-vintage outliers!)
2. Dotori Wine (도토리와인) real Korean consumer purchase market prices (min/avg/max + mart/shop sightings)
3. Store-page critic ratings (DirectWine RP/JS/WS/WE, WCellar Vivino)
4. Optional Wine21 non-price tasting notes & 5-step style bars (NEVER uses Wine21 prices!)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, asdict
import html as html_lib
import json
import logging
import re
import statistics
import unicodedata
from urllib.parse import quote_plus

import httpx

from app.config import USER_AGENT
from app.services.geography import GeoMatch, canonicalize_external, merge_geo
from app.services.domestic_prices import (
    DotoriPurchaseSighting,
    fetch_dotori_domestic_price,
    fetch_wine21_tasting_only,
    is_cuvee_compatible,
)

logger = logging.getLogger(__name__)

MULTI_BOTTLE_CASE_RE = re.compile(
    r"\b(?:case\s+of|pack\s+of|set\s+of|coffret|assortment|vertical|\d+\s*[x×]\s*(?:75|750|375|1500)|(?:3|6|12)\s*bottles?)\b",
    re.I,
)
MAGNUM_RE = re.compile(r"\b(?:magnum|1\.5\s*l|1500\s*ml|150\s*cl)\b", re.I)
DOUBLE_MAG_RE = re.compile(r"\b(?:double\s*magnum|jeroboam|3\s*l|3000\s*ml|6\s*l|imperial|methuselah)\b", re.I)
HALF_RE = re.compile(r"\b(?:half\s*bottle|demi|375\s*ml|37\.5\s*cl|0\.375\s*l)\b", re.I)
VINTAGE_RE = re.compile(r"\b(19[5-9]\d|20[0-2]\d)\b")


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

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class EnrichmentData:
    producer: str | None = None  # Vivino winery name
    vivino_rating: float | None = None
    vivino_ratings_count: int | None = None
    vivino_url: str | None = None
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


# Vivino shows retail prices of the visitor's market. Convert them to a comparable
# overseas ex-tax price (the README's documented rules):
#  - US market, non-US wine: 3-tier import margin → x0.82
#  - EU / UK markets: remove 20% VAT → ÷1.20
#  - KR market: Korean retail already includes Korean liquor taxes → not an overseas price
EU_UK_MARKETS = {
    "FR", "DE", "IT", "ES", "PT", "NL", "BE", "AT", "IE", "DK", "SE", "FI", "GB", "UK", "CH", "LU",
}
US_IMPORT_MARGIN_FACTOR = 0.82
EU_VAT_DIVISOR = 1.20


def adjust_vivino_price_usd(
    price_usd: float | None, market_country: str | None, wine_country: str | None
) -> float | None:
    if not price_usd or price_usd <= 0:
        return None
    mc = (market_country or "US").upper()
    if mc == "KR":
        return None
    if mc == "US":
        is_us_wine = (wine_country or "").strip().lower() in ("usa", "united states", "미국")
        return round(price_usd * (1.0 if is_us_wine else US_IMPORT_MARGIN_FACTOR), 2)
    if mc in EU_UK_MARKETS:
        return round(price_usd / EU_VAT_DIVISOR, 2)
    return round(price_usd, 2)


def describe_vivino_adjustment(market_country: str | None, wine_country: str | None) -> str:
    mc = (market_country or "US").upper()
    if mc == "KR":
        return "한국 마켓 가격(국내 세금 포함)이라 해외가로 사용하지 않음"
    if mc == "US":
        if (wine_country or "").strip().lower() in ("usa", "united states", "미국"):
            return "미국 마켓 · 미국 와인 → 보정 없음"
        return "미국 마켓 · 수입 유통마진 보정 ×0.82"
    if mc in EU_UK_MARKETS:
        return f"{mc} 마켓 · 부가세 20% 제외 ÷1.20"
    return f"{mc} 마켓 · 보정 없음"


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
    q = re.sub(r"\s+", " ", q).strip()
    if len(q) < 4:
        return ""
    return " ".join(q.split()[:7])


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
        return q.ex_tax_krw, q.source_code, "single"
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


def _compute_robust_all_vintage_usd(
    same_wine_items: list[dict],
    target_vintage: int | None,
    fx_rates: dict[str, float],
) -> tuple[float | None, str]:
    """Aggregate prices across multiple vintages of the SAME wine_id to eliminate thin-vintage spikes.

    - If target_vintage is recent (>= 2016) or None: prefer recent vintages (>= 2015) so rare
      collector old-vintage quotes ($392 for 2008 Caymus) don't distort current market price ($80)!
    - If target_vintage is older (< 2016): prefer vintages within ±5 years, else all vintages.
    - Apply outlier trimming when 3+ vintage quotes exist.
    """
    priced_entries: list[tuple[int | None, float, str]] = []
    for it in same_wine_items:
        p_usd = _extract_single_match_usd_price(it, fx_rates)
        if not p_usd or p_usd < 5.0:
            continue
        yr_raw = (it.get("vintage") or {}).get("year")
        try:
            yr = int(yr_raw) if yr_raw and str(yr_raw).isdigit() else None
        except ValueError:
            yr = None
        p_obj = it.get("price") or ((it.get("prices") or [{}])[0])
        p_type = str(p_obj.get("type") or "") if isinstance(p_obj, dict) else ""
        priced_entries.append((yr, p_usd, p_type))

    if not priced_entries:
        return None, ""

    # Select cohort matching the target wine's era so collector old-vintages don't pollute recent releases
    cohort: list[tuple[int | None, float, str]] = []
    if target_vintage is None or target_vintage >= 2016:
        cohort = [e for e in priced_entries if e[0] is None or e[0] >= 2015]
    else:
        cohort = [e for e in priced_entries if e[0] is not None and abs(e[0] - target_vintage) <= 5]

    pool = cohort if cohort else priced_entries
    prices = sorted(e[1] for e in pool)

    # If multiple prices exist, trim extreme top spikes (> 2.2x of lower half median)
    if len(prices) >= 3:
        low_med = statistics.median(prices[: max(2, (len(prices) + 1) // 2)])
        trimmed = [p for p in prices if p <= low_med * 2.2]
        final_usd = statistics.median(trimmed or prices)
        basis = f"비비노 전빈티지 중앙값 ({len(trimmed or prices)}개 빈티지)"
    elif len(prices) == 2:
        # If 2 quotes diverge wildly (>2x, e.g. one rare old vintage), take the lower mainstream price
        if prices[1] / prices[0] > 2.0:
            final_usd = prices[0]
            basis = "비비노 현행 시세 (이상치 제외)"
        else:
            final_usd = statistics.median(prices)
            basis = "비비노 전빈티지 중앙값 (2개 빈티지)"
    else:
        final_usd = prices[0]
        yr_tag = f"{pool[0][0]} 빈티지" if pool[0][0] else "단일 시세"
        basis = f"비비노 단일 시세 참고 ({yr_tag})"

    return round(final_usd, 2), basis


async def fetch_vivino_enrichment(
    client: httpx.AsyncClient,
    english_name: str,
    vintage: int | None,
    country_hint: str | None,
    fx_rates: dict[str, float],
    producer: str | None = None,
) -> tuple[EnrichmentData, ReferenceQuote | None]:
    """Query Vivino WITHOUT vintage to collect all vintages of the exact same wine & compute stable median price."""
    data = EnrichmentData()
    search_q = _clean_vivino_query_no_vintage(english_name)
    if not search_q:
        return data, None

    url = f"https://www.vivino.com/search/wines?q={quote_plus(search_q)}"
    try:
        resp = await client.get(
            url,
            timeout=14.0,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        )
        if resp.status_code != 200:
            return data, None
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

    # Pick representative match (prefer exact vintage for link/image if present, else highest review count)
    rep = same_wine_items[0]
    if vintage:
        for it in same_wine_items:
            if str((it.get("vintage") or {}).get("year")) == str(vintage):
                rep = it
                break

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
    usd_price, price_basis = _compute_robust_all_vintage_usd(same_wine_items, vintage, fx_rates)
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
                source_code="vivino_all_vintage_median",
                label=f"{price_basis} ({mc})",
                market_country=mc,
                currency="USD",
                raw_price_fx=usd_price,
                ex_tax_krw=int(round(adj_usd * usd_rate)),
                adjustment_note=f"{price_basis} · {describe_vivino_adjustment(mc, wine_country)}",
                matched_title=str(wine_obj.get("name") or v.get("name") or english_name),
                url=data.vivino_url,
                is_eu_primary=mc in EU_UK_MARKETS,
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

    (viv_data, viv_quote), dotori_info, w21_meta = await asyncio.gather(
        viv_task, dotori_task, w21_tasting_task
    )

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
