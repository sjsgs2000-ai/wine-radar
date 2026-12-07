"""External wine enrichment: store-page ratings, Vivino live search, and Wine-Searcher API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html as html_lib
import json
import logging
import re
import unicodedata
from urllib.parse import quote_plus

import httpx

from app.config import USER_AGENT, WINESEARCHER_API_KEY

logger = logging.getLogger(__name__)


@dataclass
class EnrichmentData:
    vivino_rating: float | None = None
    vivino_ratings_count: int | None = None
    vivino_url: str | None = None
    vivino_price_usd: float | None = None
    ws_price_usd: float | None = None
    ws_score: int | None = None
    ws_source: str | None = None
    rp_score: int | None = None
    js_score: int | None = None
    ws_critic_score: int | None = None
    we_score: int | None = None
    region: str | None = None
    country: str | None = None


def _norm_tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_s = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    ascii_s = re.sub(r"[^a-z0-9]+", " ", ascii_s)
    stop = {"the", "de", "du", "des", "la", "le", "les", "et", "and", "of", "wine", "red", "white", "blanc", "rouge", "chateau", "domaine", "cru", "grand", "premier", "1er"}
    return {t for t in ascii_s.split() if len(t) >= 3 and t not in stop and not t.isdigit()}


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
        # Match main product Vivino rating (first occurrence inside product summary)
        m_viv = re.search(r"vivino-rating[^>]*>\s*Vivino\s*[★*]\s*([1-5]\.\d)", body, re.I)
        if m_viv:
            data.vivino_rating = float(m_viv.group(1))

    return data


async def fetch_vivino_enrichment(
    client: httpx.AsyncClient,
    english_name: str,
    vintage: int | None,
    fx_rates: dict[str, float],
) -> EnrichmentData:
    """Query Vivino public search page and parse embedded initialExploreResults JSON."""
    data = EnrichmentData()
    query_name = re.sub(r"[가-힣]+", " ", english_name or "").strip()
    query_name = re.sub(r"\s+", " ", query_name)
    if len(query_name) < 5:
        return data

    # Build concise query without noisy punctuation
    search_q = re.sub(r"['\"()\[\],]+", " ", query_name)
    if vintage and str(vintage) not in search_q:
        search_q = f"{search_q} {vintage}"
    search_q = " ".join(search_q.split()[:9])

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
            return data
        body = resp.text
    except Exception as exc:
        logger.debug("Vivino lookup failed (%s): %s", search_q, exc)
        return data

    matches = _extract_vivino_matches(body)
    if not matches:
        return data

    q_tokens = _norm_tokens(query_name)
    if not q_tokens:
        return data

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
        jaccard = overlap / max(1, len(q_tokens))
        # Bonus if vintage matches exactly
        v_year = v.get("year")
        year_bonus = 0.2 if (vintage and str(v_year) == str(vintage)) else 0.0
        score = jaccard + year_bonus
        if overlap >= min(2, len(q_tokens)) and jaccard >= 0.42 and score > best_score:
            best_score = score
            best_match = item

    if not best_match:
        return data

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

    # Extract 750ml-normalized USD market price
    usd_price = _extract_normalized_usd_price(best_match, fx_rates)
    if usd_price:
        data.vivino_price_usd = round(usd_price, 2)

    return data


def _extract_vivino_matches(html_body: str) -> list[dict]:
    for m in re.finditer(r'data-[a-z0-9-]+="(\{&quot;[^"]+)"', html_body):
        raw = m.group(1)
        if "initialExploreResults" not in raw:
            continue
        try:
            obj = json.loads(html_lib.unescape(raw))
            res = obj.get("initialExploreResults") or {}
            matches = res.get("matches") or []
            if isinstance(matches, list):
                return matches
        except Exception:
            continue
    return []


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
        usd_val = (float(amount) * cur_rate) / usd_rate if usd_rate > 0 else float(amount)
        vol = int((p.get("bottle_type") or {}).get("volume_ml") or 750)
        if 700 <= vol <= 800:
            candidates_750.append(usd_val)
        elif vol > 0:
            candidates_scaled.append(usd_val * (750.0 / vol))

    if candidates_750:
        candidates_750.sort()
        return candidates_750[len(candidates_750) // 2]
    if candidates_scaled:
        candidates_scaled.sort()
        return candidates_scaled[len(candidates_scaled) // 2]
    return None


async def fetch_winesearcher_api(
    client: httpx.AsyncClient, english_name: str, vintage: int | None
) -> EnrichmentData:
    """Official Wine-Searcher API adapter (active only when WINESEARCHER_API_KEY is configured)."""
    data = EnrichmentData()
    if not WINESEARCHER_API_KEY or not english_name:
        return data

    params = {
        "api_key": WINESEARCHER_API_KEY,
        "winename": english_name,
        "currencycode": "USD",
        "Xformat": "J",
    }
    if vintage:
        params["vintage"] = str(vintage)

    try:
        resp = await client.get("https://api.wine-searcher.com/x", params=params, timeout=12.0)
        if resp.status_code != 200:
            return data
        payload = resp.json()
        ws = payload.get("wine-searcher") or payload
        avg_price = ws.get("price-average")
        if avg_price and float(avg_price) > 0:
            data.ws_price_usd = round(float(avg_price), 2)
            data.ws_source = "winesearcher_api"
        ws_score = ws.get("ws-score")
        if ws_score and str(ws_score).isdigit():
            data.ws_score = int(ws_score)
    except Exception as exc:
        logger.debug("Wine-Searcher API failed (%s): %s", english_name, exc)

    return data


async def enrich_wine_record(
    client: httpx.AsyncClient,
    *,
    store_code: str,
    offer_url: str,
    english_name: str,
    vintage: int | None,
    fx_rates: dict[str, float],
) -> EnrichmentData:
    """Run layered enrichment: store page -> Vivino search -> optional Wine-Searcher API."""
    combined = await extract_store_page_metadata(client, store_code, offer_url)

    # Query Vivino for rating count and international price benchmark
    await asyncio.sleep(0.35)
    viv = await fetch_vivino_enrichment(client, english_name, vintage, fx_rates)
    if viv.vivino_rating and not combined.vivino_rating:
        combined.vivino_rating = viv.vivino_rating
    if viv.vivino_ratings_count:
        combined.vivino_ratings_count = viv.vivino_ratings_count
    if viv.vivino_url and not combined.vivino_url:
        combined.vivino_url = viv.vivino_url
    if viv.vivino_price_usd:
        combined.vivino_price_usd = viv.vivino_price_usd
    if viv.region:
        combined.region = viv.region
    if viv.country:
        combined.country = viv.country

    if WINESEARCHER_API_KEY:
        ws = await fetch_winesearcher_api(client, english_name, vintage)
        if ws.ws_price_usd:
            combined.ws_price_usd = ws.ws_price_usd
            combined.ws_source = ws.ws_source
        if ws.ws_score:
            combined.ws_score = ws.ws_score

    return combined
