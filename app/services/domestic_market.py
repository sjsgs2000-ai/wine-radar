"""More Korean domestic price sources, beside Dotori Wine: 비노봇 and 데일리샷.

Both are used for COMPARISON ONLY, like Dotori: a domestic price never hides a wine.

- 비노봇 (vino-bot.com) publishes about 13,000 Korean shelf prices through its public
  WordPress JSON API (``/wp-json/wp/v2/wine``). Its search only covers Korean titles, so the
  whole price list is synced to a local table (weekly, politely paced) and matched here by
  the English name as well as the Korean one.
- 데일리샷 (dailyshot.co) is a liquor smart-order app whose server-rendered search page lists
  domestic shop prices. One search per wine is made during enrichment. Its overseas direct
  purchase listings (service_type 5, priced in USD) are skipped: they are not domestic prices.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import USER_AGENT
from app.services.domestic_prices import _build_search_queries, _norm_tokens, name_match_score

logger = logging.getLogger(__name__)

VINOBOT_API = "https://vino-bot.com/wp-json/wp/v2/wine"
VINOBOT_FIELDS = "id,title,wine_eng_name,wine_producer,awine_price,awine_price_updatedat,link"
VINOBOT_PAGE_SIZE = 100
VINOBOT_PAGE_DELAY = 0.6  # seconds between pages (≈2 minutes for the whole list)
VINOBOT_SYNC_DAYS = 7

DAILYSHOT_SEARCH = "https://dailyshot.co/m/search/result"
DAILYSHOT_OVERSEAS_SERVICE_TYPE = 5

MATCH_THRESHOLD = 0.62
NEAR_VINTAGE_YEARS = 3
UNDATED_MAX_AGE = 8  # years: an undated (current-release) price stands in for vintages this recent
YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
# Listings that are not one 750ml bottle of one wine
NOT_SINGLE_BOTTLE_RE = re.compile(
    r"(세트|set\b|\d+\s*병|\d+\s*bottles?|매그넘|magnum|1\.5\s*l|1500\s*ml|375\s*ml|하프|half|"
    r"\b\d+\s*cl\b|&|\+|기프트|gift|패키지|package|잔\b)",
    re.I,
)


@dataclass
class MarketPrice:
    source: str  # vinobot | dailyshot
    item_id: str
    title: str
    price_krw: int
    url: str
    vintage: int | None = None
    store: str | None = None


TRAILING_YY_RE = re.compile(r"(?<![\d.])(\d{2})\s*$")


def _year(text: str, two_digit_suffix: bool = False) -> int | None:
    """Vintage year in a title; 비노봇 also writes it as two digits at the end ("페트뤼스 13")."""
    m = YEAR_RE.search(text or "")
    if m:
        return int(m.group(1))
    if two_digit_suffix:
        m = TRAILING_YY_RE.search(text or "")
        if m:
            yy = int(m.group(1))
            return 1900 + yy if yy > 40 else 2000 + yy
    return None


def _pick_by_vintage(cands: list[tuple[float, MarketPrice]], vintage: int | None) -> list[MarketPrice]:
    """Keep the best-matching listings, preferring the same vintage, then NV/undated ones."""
    if not cands:
        return []
    best = max(s for s, _ in cands)
    close = [m for s, m in cands if s >= best - 0.08]
    if vintage:
        same = [m for m in close if m.vintage == vintage]
        if same:
            return same
        undated = [m for m in close if m.vintage is None]
        # An undated listing is the current release: fine for recent vintages, not old ones
        if undated and vintage >= datetime.now().year - UNDATED_MAX_AGE:
            return undated
        # A nearby vintage is a fair stand-in; one 20 years away is not
        near = [m for m in close if m.vintage and abs(m.vintage - vintage) <= NEAR_VINTAGE_YEARS]
        return sorted(near, key=lambda m: abs(m.vintage - vintage))[:2]
    undated = [m for m in close if m.vintage is None]
    return undated or close  # vintage unknown: every vintage, summarised by the median


# ---------------------------------------------------------------- 비노봇 catalogue

def vinobot_sync_due(conn: Any) -> bool:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'vinobot_synced_at'").fetchone()
    if not row:
        return True
    try:
        last = datetime.fromisoformat(row["value"])
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - last).days >= VINOBOT_SYNC_DAYS


async def sync_vinobot_catalog(conn_factory: Any, client: httpx.AsyncClient | None = None) -> int:
    """Download 비노봇's whole price list into ``vinobot_catalog``. Returns rows stored."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=30.0, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    rows: list[tuple] = []
    try:
        page, pages = 1, 1
        while page <= pages:
            try:
                resp = await client.get(
                    VINOBOT_API, params={"per_page": VINOBOT_PAGE_SIZE, "page": page, "_fields": VINOBOT_FIELDS}
                )
            except Exception as exc:
                logger.warning("[vinobot] page %d error: %s", page, exc)
                break
            if resp.status_code != 200:
                logger.warning("[vinobot] page %d HTTP %s", page, resp.status_code)
                break
            pages = int(resp.headers.get("x-wp-totalpages") or pages)
            for it in resp.json():
                row = _vinobot_row(it)
                if row:
                    rows.append(row)
            page += 1
            await asyncio.sleep(VINOBOT_PAGE_DELAY)
    finally:
        if own:
            await client.aclose()
    if not rows:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    with conn_factory() as conn:
        conn.executemany(
            """
            INSERT INTO vinobot_catalog (id, title, eng_name, producer, price_krw, price_updated, url, synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET title = excluded.title, eng_name = excluded.eng_name,
                producer = excluded.producer, price_krw = excluded.price_krw,
                price_updated = excluded.price_updated, url = excluded.url, synced_at = excluded.synced_at
            """,
            [r + (now,) for r in rows],
        )
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES ('vinobot_synced_at', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (now,),
        )
    logger.info("[vinobot] synced %d prices", len(rows))
    return len(rows)


def _first(v: Any) -> str:
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip()


def _vinobot_row(it: dict) -> tuple | None:
    try:
        price = int(float(_first(it.get("awine_price")) or 0))
    except ValueError:
        return None
    title = re.sub(r"<[^>]+>", "", str((it.get("title") or {}).get("rendered") or "")).strip()
    if price < 3000 or not title:
        return None
    return (
        int(it["id"]),
        title,
        _first(it.get("wine_eng_name")) or None,
        _first(it.get("wine_producer")) or None,
        price,
        _first(it.get("awine_price_updatedat")) or None,
        str(it.get("link") or ""),
    )


def match_vinobot(
    conn: Any,
    *,
    english_name: str | None,
    korean_name: str | None,
    producer: str | None,
    vintage: int | None,
) -> list[MarketPrice]:
    """Find this wine in the synced 비노봇 list (English and Korean names)."""
    probe = (_norm_tokens(english_name or "") | _norm_tokens(korean_name or "")) - {"nv"}
    if not probe:
        return []
    # Cheap pre-filter in SQL: any listing sharing the longest distinctive word
    key = max(probe, key=len)
    like = f"%{key}%"
    rows = conn.execute(
        "SELECT * FROM vinobot_catalog WHERE lower(eng_name) LIKE ? OR title LIKE ? LIMIT 400",
        (like, like),
    ).fetchall()
    cands: list[tuple[float, MarketPrice]] = []
    for r in rows:
        title = r["title"] or ""
        eng = f"{r['producer'] or ''} {r['eng_name'] or ''}".strip()
        if NOT_SINGLE_BOTTLE_RE.search(f"{title} {eng}"):
            continue
        clean_title = re.sub(r"^\(V\)\s*", "", title)
        score = name_match_score(english_name, korean_name, eng, clean_title, producer)
        if score >= MATCH_THRESHOLD:
            cands.append((score, MarketPrice(
                source="vinobot",
                item_id=str(r["id"]),
                title=clean_title,
                price_krw=int(r["price_krw"]),
                url=r["url"],
                vintage=_year(clean_title, two_digit_suffix=True) or _year(r["eng_name"] or ""),
                store=None,
            )))
    return _pick_by_vintage(cands, vintage)


# ---------------------------------------------------------------- 데일리샷 search

async def fetch_dailyshot_prices(
    client: httpx.AsyncClient,
    *,
    english_name: str | None,
    korean_name: str | None,
    producer: str | None,
    vintage: int | None,
) -> list[MarketPrice]:
    """Search 데일리샷 (at most two queries) and return matching domestic listings."""
    queries: list[str] = []
    for q in _build_search_queries(english_name, None)[:1]:
        queries.append(q)
    # Second try without the producer: "Tenuta San Guido Sassicaia" -> "Sassicaia"
    if english_name and producer and not re.search(r"[가-힣]", english_name):
        rest = re.sub(re.escape(producer), " ", english_name, flags=re.I)
        for q in _build_search_queries(rest, None)[:1]:
            if q not in queries and len(q) >= 4:
                queries.append(q)
    if korean_name and len(queries) < 2:
        for q in _build_search_queries(None, korean_name)[:1]:
            if q not in queries:
                queries.append(q)

    for q in queries[:2]:
        try:
            resp = await client.get(
                DAILYSHOT_SEARCH,
                params={"q": q},
                headers={"User-Agent": USER_AGENT, "Accept-Language": "ko-KR,ko;q=0.9"},
                timeout=12.0,
            )
            if resp.status_code != 200:
                continue
            found = _match_dailyshot(_dailyshot_results(resp.text), english_name, korean_name, producer, vintage)
        except Exception as exc:
            logger.debug("dailyshot search failed (%s): %s", q, exc)
            continue
        if found:
            return found
    return []


def _match_dailyshot(
    results: list[dict], english_name: str | None, korean_name: str | None, producer: str | None, vintage: int | None
) -> list[MarketPrice]:
    cands: list[tuple[float, MarketPrice]] = []
    for it in results:
        if int(it.get("service_type") or 0) == DAILYSHOT_OVERSEAS_SERVICE_TYPE or float(it.get("price_usd") or 0) > 0:
            continue
        if str(it.get("category") or "") not in ("", "와인"):
            continue
        name = str(it.get("name") or "")
        en = str(it.get("en_name") or "")
        if NOT_SINGLE_BOTTLE_RE.search(f"{name} {en}"):
            continue
        price = int(it.get("price") or 0)
        if price < 3000:
            continue
        clean_name = re.sub(r"^\[[^\]]*\]\s*", "", name)
        score = name_match_score(english_name, korean_name, en, clean_name, producer)
        if score < MATCH_THRESHOLD:
            continue
        top = it.get("top_product_id") or it.get("id")
        cands.append((score, MarketPrice(
            source="dailyshot",
            item_id=str(it.get("id")),
            title=clean_name or en,
            price_krw=price,
            url=f"https://dailyshot.co/m/item/{top}?item={it.get('id')}",
            vintage=_year(f"{name} {en} {it.get('name_tag') or ''}"),
            store="데일리샷",
        )))
    return _pick_by_vintage(cands, vintage)


def _dailyshot_results(page_html: str) -> list[dict]:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page_html, re.S)
    if not m:
        return []
    data = json.loads(m.group(1))
    out: list[dict] = []
    for q in ((data.get("props") or {}).get("pageProps") or {}).get("dehydratedState", {}).get("queries", []):
        d = (q.get("state") or {}).get("data")
        if isinstance(d, dict) and isinstance(d.get("pages"), list):
            for p in d["pages"]:
                out.extend(p.get("results") or [])
    return out


# ---------------------------------------------------------------- storage

def store_market_prices(conn: Any, wine_id: int, source: str, prices: list[MarketPrice]) -> None:
    """Replace one source's matched listings for a wine."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM domestic_market_prices WHERE wine_id = ? AND source = ?", (wine_id, source))
    conn.executemany(
        """
        INSERT INTO domestic_market_prices (wine_id, source, item_id, title, price_krw, vintage, url, store, matched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [(wine_id, p.source, p.item_id, p.title, p.price_krw, p.vintage, p.url, p.store, now) for p in prices],
    )


def market_price_summary(conn: Any, wine_id: int) -> dict[str, int] | None:
    """One representative price per automated source (median of its listings)."""
    rows = conn.execute(
        "SELECT source, price_krw FROM domestic_market_prices WHERE wine_id = ?", (wine_id,)
    ).fetchall()
    by_src: dict[str, list[int]] = {}
    for r in rows:
        by_src.setdefault(r["source"], []).append(int(r["price_krw"]))
    if not by_src:
        return None
    return {src: int(statistics.median(v)) for src, v in by_src.items()}


# ---------------------------------------------------------------- free-text search (국내가 검색 탭)

async def search_domestic_sources(conn_factory: Any, query: str, limit: int = 20) -> dict[str, Any]:
    """Look a wine up by name across the domestic sources, like the Dotori app does.

    비노봇 is read from the local copy (falling back to its own Korean-title search when the
    copy is empty), 데일리샷 and 도토리와인 are searched live.
    """
    from app.services.domestic_prices import DOTORI_API_BASE  # local: avoids an import cycle
    from urllib.parse import quote
    import uuid

    q = re.sub(r"\s+", " ", query or "").strip()[:80]
    out: dict[str, Any] = {"query": q, "vinobot": [], "dailyshot": [], "dotori": []}
    if len(q) < 2:
        return out

    words = [w for w in re.split(r"\s+", q.lower()) if len(w) >= 2]
    with conn_factory() as conn:
        has_copy = conn.execute("SELECT 1 FROM vinobot_catalog LIMIT 1").fetchone() is not None
        if has_copy and words:
            where = " AND ".join("(lower(title) LIKE ? OR lower(coalesce(eng_name,'')) LIKE ?)" for _ in words)
            params: list[Any] = []
            for w in words:
                params += [f"%{w}%", f"%{w}%"]
            rows = conn.execute(
                f"SELECT * FROM vinobot_catalog WHERE {where} ORDER BY price_krw LIMIT ?", (*params, limit)
            ).fetchall()
            out["vinobot"] = [
                {"title": r["title"], "eng_name": r["eng_name"], "price_krw": r["price_krw"],
                 "updated": r["price_updated"], "url": r["url"]}
                for r in rows
            ]

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:

        async def vinobot_live() -> list[dict]:
            if has_copy or not re.search(r"[가-힣]", q):
                return []
            try:
                r = await client.get(VINOBOT_API, params={"search": q, "per_page": limit, "_fields": VINOBOT_FIELDS})
                rows = [_vinobot_row(it) for it in r.json()] if r.status_code == 200 else []
            except Exception:
                return []
            return [
                {"title": row[1], "eng_name": row[2], "price_krw": row[4], "updated": row[5], "url": row[6]}
                for row in rows if row
            ]

        async def dailyshot() -> list[dict]:
            try:
                r = await client.get(DAILYSHOT_SEARCH, params={"q": q}, headers={"Accept-Language": "ko-KR"})
                results = _dailyshot_results(r.text) if r.status_code == 200 else []
            except Exception:
                return []
            items = []
            for it in results:
                if int(it.get("service_type") or 0) == DAILYSHOT_OVERSEAS_SERVICE_TYPE or float(it.get("price_usd") or 0) > 0:
                    continue
                if str(it.get("category") or "") not in ("", "와인") or int(it.get("price") or 0) < 3000:
                    continue
                top = it.get("top_product_id") or it.get("id")
                items.append({
                    "title": re.sub(r"^\[[^\]]*\]\s*", "", str(it.get("name") or "")),
                    "eng_name": it.get("en_name"),
                    "price_krw": int(it.get("price") or 0),
                    "url": f"https://dailyshot.co/m/item/{top}?item={it.get('id')}",
                })
            return items[:limit]

        async def dotori() -> list[dict]:
            try:
                r = await client.get(
                    f"{DOTORI_API_BASE}/wineSearch/{quote(q, safe='')}",
                    headers={"Accept": "application/json", "client-uuid": str(uuid.uuid4())},
                )
                arr = r.json() if r.status_code == 200 else []
            except Exception:
                return []
            items = []
            for it in arr if isinstance(arr, list) else []:
                avg = int(it.get("price_avg") or 0)
                if avg < 3000:
                    continue
                items.append({
                    "title": it.get("wine_name"),
                    "eng_name": " ".join(x for x in (it.get("winery"), it.get("wine_name_eng")) if x),
                    "price_krw": avg,
                    "price_min_krw": int(it.get("price_min") or 0) or None,
                    "price_max_krw": int(it.get("price_max") or 0) or None,
                    "count": int(it.get("product_cnt") or 0),
                    "url": f"https://idataground.com/wine/{it.get('wine_id')}",
                })
            return items[:limit]

        live_vb, ds, dt = await asyncio.gather(vinobot_live(), dailyshot(), dotori())
    if live_vb:
        out["vinobot"] = live_vb
    out["dailyshot"], out["dotori"] = ds, dt
    return out
