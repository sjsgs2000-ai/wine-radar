"""100% Free Multi-Region Wine Enrichment & Fair Ex-Tax Market Price Engine.

Zero paid APIs required. Estimates a rational international ex-tax fair market price
by cross-referencing multiple free public sources across Europe, UK, and US:
1. France retail (Millésimes, EUR / 1.20 VAT -> pure EU ex-tax)
2. UK fine wine retail (Hedonism Wines London, GBP / 1.20 VAT -> pure UK ex-tax)
3. US fine wine retail (Crush Wine NY, Parcelle NY -> origin-calibrated to strip US 3-tier markup)
4. Vivino public search (rating, review count, detected market country + region-calibrated price)
5. Direct store-page ratings (DirectWine.shop RP/JS/WS/WE + Vivino, WCellar Vivino)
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

logger = logging.getLogger(__name__)

EUROPEAN_COUNTRIES = {
    "france", "italy", "germany", "spain", "austria", "portugal", "switzerland",
    "hungary", "greece", "slovenia",
}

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
    market_country: str  # FR | GB | US | EU | GLOBAL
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
    vivino_rating: float | None = None
    vivino_ratings_count: int | None = None
    vivino_url: str | None = None
    vivino_price_usd: float | None = None
    vivino_market_country: str | None = None
    fair_price_krw: int | None = None
    fair_price_source: str | None = None
    fair_price_confidence: str | None = None  # high | medium | single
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
    domestic_price_krw: int | None = None
    domestic_street_krw: int | None = None
    domestic_price_source: str | None = None
    domestic_price_url: str | None = None


@dataclass(frozen=True)
class FreeRefShop:
    code: str
    label: str
    base_url: str
    market_country: str
    currency: str
    vat_divisor: float  # e.g. 1.20 for FR/UK retail TTC -> ex-VAT
    is_eu_primary: bool


FREE_REF_SHOPS: tuple[FreeRefShop, ...] = (
    FreeRefShop(
        code="millesimes_fr",
        label="프랑스 Millésimes",
        base_url="https://www.millesimes.com",
        market_country="FR",
        currency="EUR",
        vat_divisor=1.20,
        is_eu_primary=True,
    ),
    FreeRefShop(
        code="hedonism_uk",
        label="영국 Hedonism",
        base_url="https://hedonism.co.uk",
        market_country="GB",
        currency="GBP",
        vat_divisor=1.20,
        is_eu_primary=True,
    ),
    FreeRefShop(
        code="crushwine_us",
        label="미국 Crush Wine NY",
        base_url="https://www.crushwineco.com",
        market_country="US",
        currency="USD",
        vat_divisor=1.0,
        is_eu_primary=False,
    ),
    FreeRefShop(
        code="parcelle_us",
        label="미국 Parcelle NY",
        base_url="https://parcellewine.com",
        market_country="US",
        currency="USD",
        vat_divisor=1.0,
        is_eu_primary=False,
    ),
)


def _norm_tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_s = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    ascii_s = re.sub(r"[^a-z0-9]+", " ", ascii_s)
    stop = {
        "the", "de", "du", "des", "la", "le", "les", "et", "and", "of", "wine",
        "red", "white", "blanc", "rouge", "chateau", "domaine", "maison", "cru",
        "grand", "premier", "1er", "docg", "doc", "igt", "aoc", "aop", "750ml",
        "75cl", "bottle", "vintage", "classe", "5eme", "2eme", "3eme", "4eme",
    }
    return {t for t in ascii_s.split() if len(t) >= 3 and t not in stop and not t.isdigit()}


def _clean_search_query(english_name: str, vintage: int | None) -> str:
    q = re.sub(r"[가-힣]+", " ", english_name or "").strip()
    q = re.sub(r"['\"()\[\],]+", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    if len(q) < 5:
        return ""
    if vintage and str(vintage) not in q:
        q = f"{q} {vintage}"
    return " ".join(q.split()[:8])


def _is_european_wine(country: str | None, english_name: str) -> bool:
    if country and country.strip().lower() in EUROPEAN_COUNTRIES:
        return True
    low = (english_name or "").lower()
    eu_hints = (
        "chateau", "château", "domaine", "burgundy", "bourgogne", "bordeaux",
        "champagne", "meursault", "puligny", "chassagne", "montrachet", "gevrey",
        "vosne", "chambolle", "pommard", "volnay", "chablis", "pauillac", "pomerol",
        "margaux", "barolo", "barbaresco", "brunello", "toscana", "chianti",
        "rioja", "ribera", "mosel", "pfalz", "jura", "rhone", "hermitage", "rotie",
    )
    return any(h in low for h in eu_hints)


def _scale_to_750ml(title: str, raw_price: float) -> tuple[float | None, str]:
    """Reject multi-bottle cases/large formats; normalize Magnum/Half to 750ml."""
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
    """Compute a robust trimmed consensus ex-tax KRW price across free sources."""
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
            avg = int(round((q1.ex_tax_krw + q2.ex_tax_krw) / 2.0))
            return avg, "free_consensus_2", "medium"
        # Wide spread: prioritize EU/UK direct ex-tax merchant over US retail
        eu_pref = [q for q in valid if q.is_eu_primary]
        if eu_pref:
            return eu_pref[0].ex_tax_krw, eu_pref[0].source_code, "medium"
        return q1.ex_tax_krw, q1.source_code, "single"

    # 3+ sources: robust median (with mild outlier trimming when spread is wide)
    prices = sorted(q.ex_tax_krw for q in valid)
    med = statistics.median(prices)
    inliers = [p for p in prices if 0.55 * med <= p <= 1.65 * med]
    final_val = int(round(statistics.median(inliers or prices)))
    return final_val, f"free_consensus_{len(inliers or prices)}", "high"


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
    except Exception as exc:
        logger.debug("Store page fetch failed (%s): %s", url, exc)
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

        m_rp = re.search(r"(?:로버트\s*파커[^0-9]{0,25}|RP\s*):?\s*(\d{2,3})\b", text)
        if m_rp and 80 <= int(m_rp.group(1)) <= 100:
            data.rp_score = int(m_rp.group(1))

        m_js = re.search(r"(?:제임스\s*서클링[^0-9]{0,25}|JS\s*):?\s*(\d{2,3})\b", text)
        if m_js and 80 <= int(m_js.group(1)) <= 100:
            data.js_score = int(m_js.group(1))

        m_ws = re.search(r"(?:와인\s*스펙테이터[^0-9]{0,25}|WS\s*):?\s*(\d{2,3})\b", text)
        if m_ws and 80 <= int(m_ws.group(1)) <= 100:
            data.ws_critic_score = int(m_ws.group(1))

        m_we = re.search(r"(?:와인\s*엔수지애스트[^0-9]{0,25}|WE\s*):?\s*(\d{2,3})\b", text)
        if m_we and 80 <= int(m_we.group(1)) <= 100:
            data.we_score = int(m_we.group(1))

    elif store_code == "wcellar":
        m_viv = re.search(r"vivino-rating[^>]*>\s*Vivino\s*[★*]\s*([1-5]\.\d)", body, re.I)
        if m_viv:
            data.vivino_rating = float(m_viv.group(1))

    return data


async def fetch_shopify_ref_quote(
    client: httpx.AsyncClient,
    shop: FreeRefShop,
    english_name: str,
    vintage: int | None,
    country_hint: str | None,
    fx_rates: dict[str, float],
) -> ReferenceQuote | None:
    """Query a free public European/UK/US fine wine Shopify suggest.json endpoint."""
    query = _clean_search_query(english_name, vintage)
    if not query:
        return None

    q_tokens = _norm_tokens(english_name)
    if len(q_tokens) < 2:
        return None

    url = f"{shop.base_url}/search/suggest.json?q={quote_plus(query)}&resources[type]=product&resources[limit]=6"
    try:
        resp = await client.get(
            url,
            timeout=8.0,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        if resp.status_code != 200 or "json" not in resp.headers.get("content-type", ""):
            return None
        products = (
            resp.json().get("resources", {}).get("results", {}).get("products") or []
        )
    except Exception:
        return None

    best_prod = None
    best_score = 0.0
    for p in products:
        title = str(p.get("title") or "").strip()
        if not title:
            continue
        p_tokens = _norm_tokens(title)
        if not p_tokens:
            continue
        overlap = len(q_tokens & p_tokens)
        coverage = overlap / max(1, len(q_tokens))
        if overlap < min(2, len(q_tokens)) or coverage < 0.50:
            continue

        # Vintage strictness: if we know the vintage, require exact match (or within 1yr only if high coverage)
        p_vintages = [int(y) for y in VINTAGE_RE.findall(title)]
        if vintage:
            if p_vintages and vintage not in p_vintages:
                continue
            v_bonus = 0.25 if vintage in p_vintages else 0.0
        else:
            v_bonus = 0.0

        # Check valid price and format
        try:
            raw_price = float(str(p.get("price") or 0).replace(",", ""))
        except ValueError:
            continue
        if raw_price <= 0:
            continue
        scaled, _ = _scale_to_750ml(title, raw_price)
        if not scaled:
            continue

        score = coverage + v_bonus
        if score > best_score:
            best_score = score
            best_prod = (p, title, raw_price, scaled)

    if not best_prod:
        return None

    p, title, raw_price, scaled_price = best_prod
    _, vol_note = _scale_to_750ml(title, raw_price)
    fx = float(fx_rates.get(shop.currency, 1380.0))

    # Calibrate to estimated ex-tax international benchmark
    is_eu_wine = _is_european_wine(country_hint, english_name)
    notes: list[str] = []
    if vol_note:
        notes.append(vol_note)

    if shop.vat_divisor > 1.0:
        ex_tax_fx = scaled_price / shop.vat_divisor
        notes.append(f"{shop.market_country} VAT 20% 제외(세전)")
    elif shop.market_country == "US":
        factor = 0.85 if is_eu_wine else 0.95
        ex_tax_fx = scaled_price * factor
        notes.append("미국 3단계 유통마진 -15% 보정" if is_eu_wine else "미국 소매가 -5% 보정")
    else:
        ex_tax_fx = scaled_price

    ex_tax_krw = int(round(ex_tax_fx * fx))
    rel_url = p.get("url") or ""
    full_url = f"{shop.base_url}{rel_url}" if rel_url.startswith("/") else rel_url

    return ReferenceQuote(
        source_code=shop.code,
        label=shop.label,
        market_country=shop.market_country,
        currency=shop.currency,
        raw_price_fx=round(raw_price, 2),
        ex_tax_krw=ex_tax_krw,
        adjustment_note=" · ".join(notes) if notes else "현지 세전 기준",
        matched_title=title,
        url=full_url or None,
        is_eu_primary=shop.is_eu_primary,
    )


async def fetch_vivino_enrichment(
    client: httpx.AsyncClient,
    english_name: str,
    vintage: int | None,
    country_hint: str | None,
    fx_rates: dict[str, float],
) -> tuple[EnrichmentData, ReferenceQuote | None]:
    """Query Vivino public search page, detect market country, and calibrate price."""
    data = EnrichmentData()
    search_q = _clean_search_query(english_name, vintage)
    if not search_q:
        return data, None

    url = f"https://www.vivino.com/search/wines?q={quote_plus(search_q)}"
    try:
        resp = await client.get(
            url,
            timeout=14.0,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
            },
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
    if not q_tokens:
        return data, None

    best_match = None
    best_score = 0.0
    for item in matches[:10]:
        v = item.get("vintage") or {}
        v_name = str(v.get("name") or "")
        w_name = str((v.get("wine") or {}).get("name") or "")
        winery = str(((v.get("wine") or {}).get("winery") or {}).get("name") or "")
        cand_tokens = _norm_tokens(f"{v_name} {w_name} {winery}")
        if not cand_tokens:
            continue
        overlap = len(q_tokens & cand_tokens)
        coverage = overlap / max(1, len(q_tokens))
        v_year = v.get("year")
        year_bonus = 0.25 if (vintage and str(v_year) == str(vintage)) else 0.0
        score = coverage + year_bonus
        if overlap >= min(2, len(q_tokens)) and coverage >= 0.45 and score > best_score:
            best_score = score
            best_match = item

    if not best_match:
        return data, None

    v = best_match.get("vintage") or {}
    stats = v.get("statistics") or {}
    wine_obj = v.get("wine") or {}

    rating = stats.get("ratings_average") or stats.get("wine_ratings_average")
    count = stats.get("ratings_count") or stats.get("wine_ratings_count")
    if rating and float(rating) > 0:
        data.vivino_rating = round(float(rating), 2)
    if count is not None:
        data.vivino_ratings_count = int(count)

    seo_name = v.get("seo_name")
    wine_id = wine_obj.get("id")
    if seo_name and wine_id:
        data.vivino_url = f"https://www.vivino.com/{seo_name}/w/{wine_id}"
    elif wine_id:
        data.vivino_url = f"https://www.vivino.com/w/{wine_id}"

    region_obj = wine_obj.get("region") or {}
    if region_obj.get("name"):
        data.region = str(region_obj["name"])
    country_obj = region_obj.get("country") or {}
    if country_obj.get("name"):
        data.country = str(country_obj["name"])

    # Extract Vivino grapes, bottle thumbnail, and style notes
    style_obj = wine_obj.get("style") or {}
    raw_grapes = style_obj.get("grapes") or []
    if isinstance(raw_grapes, list) and raw_grapes:
        grape_names = [str(g.get("name")).strip() for g in raw_grapes if isinstance(g, dict) and g.get("name")]
        if grape_names:
            data.grapes = ", ".join(grape_names[:3])
    style_desc = str(style_obj.get("description") or "").strip()
    if style_desc and len(style_desc) >= 20:
        data.tasting_notes = style_desc[:360]

    img_obj = v.get("image") or {}
    img_loc = str(img_obj.get("location") or "").strip()
    if img_loc:
        data.image_url = f"https:{img_loc}" if img_loc.startswith("//") else img_loc

    # Extract pure 750ml-normalized Vivino overseas price as-is (no tax/margin distortion)
    usd_price = _extract_normalized_usd_price(best_match, fx_rates)
    quote_obj: ReferenceQuote | None = None
    if usd_price:
        data.vivino_price_usd = round(usd_price, 2)
        usd_rate = float(fx_rates.get("USD", 1380.0))
        mc = (market_country or "US").upper()
        pure_krw = int(round(usd_price * usd_rate))
        quote_obj = ReferenceQuote(
            source_code="vivino_global",
            label=f"비비노 해외평균가 ({mc})",
            market_country=mc,
            currency="USD",
            raw_price_fx=round(usd_price, 2),
            ex_tax_krw=pure_krw,
            adjustment_note="비비노 순수 해외 평균가 (750ml 기준, 별도 세금·보정 미적용)",
            matched_title=str(v.get("name") or english_name),
            url=data.vivino_url,
            is_eu_primary=False,
        )

    return data, quote_obj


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


def _extract_normalized_usd_price(match_item: dict, fx_rates: dict[str, float]) -> float | None:
    prices = match_item.get("prices") or []
    if not prices and match_item.get("price"):
        prices = [match_item["price"]]

    usd_rate = float(fx_rates.get("USD", 1380.0))
    candidates_750: list[float] = []
    candidates_scaled: list[float] = []

    for p in prices:
        if not isinstance(p, dict):
            continue
        amount = p.get("amount")
        if not amount or float(amount) <= 0:
            continue
        cur = str((p.get("currency") or {}).get("code") or "USD").upper()
        cur_rate = float(fx_rates.get(cur, usd_rate))
        qty = max(1, int(p.get("bottle_quantity") or 1))
        usd_val = ((float(amount) / qty) * cur_rate) / usd_rate if usd_rate > 0 else (float(amount) / qty)
        vol = int((p.get("bottle_type") or {}).get("volume_ml") or 750)
        if 700 <= vol <= 800:
            candidates_750.append(usd_val)
        elif vol == 1500:
            candidates_scaled.append(usd_val * 0.5)
        elif vol == 375:
            candidates_scaled.append(usd_val * 2.0)

    if candidates_750:
        candidates_750.sort()
        return candidates_750[len(candidates_750) // 2]
    if candidates_scaled:
        candidates_scaled.sort()
        return candidates_scaled[len(candidates_scaled) // 2]
    return None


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
) -> EnrichmentData:
    """Run 100% free enrichment: store-page ratings + pure Vivino overseas price + Korean domestic price & tasting profile (Wine21)."""
    from app.services.domestic_prices import fetch_wine21_domestic_info

    combined = await extract_store_page_metadata(client, store_code, offer_url)

    await asyncio.sleep(0.20)
    viv_task = fetch_vivino_enrichment(
        client, english_name, vintage, country_hint, fx_rates
    )
    w21_task = fetch_wine21_domestic_info(
        client, english_name=english_name, korean_name=korean_name
    )
    (viv_data, viv_quote), w21_info = await asyncio.gather(
        viv_task, w21_task, return_exceptions=False
    )

    quotes: list[ReferenceQuote] = []
    if viv_data.vivino_rating and not combined.vivino_rating:
        combined.vivino_rating = viv_data.vivino_rating
    if viv_data.vivino_ratings_count:
        combined.vivino_ratings_count = viv_data.vivino_ratings_count
    if viv_data.vivino_url and not combined.vivino_url:
        combined.vivino_url = viv_data.vivino_url
    if viv_data.vivino_price_usd:
        combined.vivino_price_usd = viv_data.vivino_price_usd
    if viv_data.vivino_market_country:
        combined.vivino_market_country = viv_data.vivino_market_country
    if viv_data.region:
        combined.region = viv_data.region
    if viv_data.country:
        combined.country = viv_data.country
    if viv_data.grapes:
        combined.grapes = viv_data.grapes
    if viv_data.tasting_notes:
        combined.tasting_notes = viv_data.tasting_notes
    if viv_data.image_url:
        combined.image_url = viv_data.image_url
    if viv_quote:
        quotes.append(viv_quote)

    # Overlay Korean domestic price & Korean tasting metadata from Wine21 (preferred for Korean UX)
    if w21_info:
        if w21_info.domestic_price_krw:
            combined.domestic_price_krw = w21_info.domestic_price_krw
            combined.domestic_street_krw = w21_info.domestic_street_krw
            combined.domestic_price_source = w21_info.domestic_source
            combined.domestic_price_url = w21_info.domestic_url
        if w21_info.sub_region:
            combined.sub_region = w21_info.sub_region
        if w21_info.grapes:
            combined.grapes = w21_info.grapes
        if w21_info.tasting_notes:
            combined.tasting_notes = w21_info.tasting_notes
        if w21_info.aroma_tags:
            combined.aroma_tags = w21_info.aroma_tags
        if w21_info.food_pairing:
            combined.food_pairing = w21_info.food_pairing
        if w21_info.style_sweetness:
            combined.style_sweetness = w21_info.style_sweetness
        if w21_info.style_acidity:
            combined.style_acidity = w21_info.style_acidity
        if w21_info.style_body:
            combined.style_body = w21_info.style_body
        if w21_info.style_tannin:
            combined.style_tannin = w21_info.style_tannin
        if w21_info.image_url and not combined.image_url:
            combined.image_url = w21_info.image_url

    combined.quotes = quotes
    fair_krw, fair_src, fair_conf = compute_fair_ex_tax_krw(quotes)
    combined.fair_price_krw = fair_krw
    combined.fair_price_source = fair_src
    combined.fair_price_confidence = fair_conf

    return combined
