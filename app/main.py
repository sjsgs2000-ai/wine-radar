"""FastAPI server, REST API endpoints, and daily KST scheduler for WineRadar."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
from typing import Any
from urllib.parse import quote_plus

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import httpx

from app.config import (
    AUTO_SCHEDULE_ENABLED,
    BASE_DIR,
    DAILY_COLLECT_HOUR,
    DAILY_COLLECT_MINUTE,
    STORES,
    USER_AGENT,
)
from app.database import get_conn, init_db
from app.models import (
    BenchmarkUpdateRequest,
    CollectRequest,
    TaxCalculationRequest,
    WishlistToggleRequest,
)
from app.services.enrichment import enrich_wine_record
from app.services.fx import get_cached_fx_rates, get_fx_metadata, refresh_fx_rates
from app.services.pipeline import KST, rescore_all_offers, run_collection_pipeline
from app.services.recommender import evaluate_offer
from app.services.tax_calculator import calculate_landed_cost

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone=KST)


async def _scheduled_daily_job() -> None:
    logger.info("Starting scheduled daily WineRadar collection job...")
    try:
        res = await run_collection_pipeline(trigger_type="daily_cron")
        logger.info("Scheduled daily collection finished: %s", res.get("items_collected"))
    except Exception as exc:
        logger.exception("Scheduled daily collection failed: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if AUTO_SCHEDULE_ENABLED:
        scheduler.add_job(
            _scheduled_daily_job,
            CronTrigger(hour=DAILY_COLLECT_HOUR, minute=DAILY_COLLECT_MINUTE, timezone=KST),
            id="daily_wine_collect",
            replace_existing=True,
        )
        scheduler.start()
        logger.info(
            "Daily collection scheduler started (%02d:%02d KST)",
            DAILY_COLLECT_HOUR,
            DAILY_COLLECT_MINUTE,
        )
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)


app = FastAPI(
    title="WineRadar — 와인 직구 구매 추천 API",
    description="10개 와인 직구대행 사이트의 배송·세금 포함 실구매가를 매일 무료 수집하고 다중 해외 시세(프랑스·영국·미국·비비노)와 평점으로 추천합니다.",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _winesearcher_search_url(english_name: str, vintage: int | None, country: str | None = None) -> str:
    clean = english_name.strip()
    if vintage:
        clean = clean.replace(str(vintage), "").strip()
    slug = quote_plus(clean.lower())
    v_seg = str(vintage) if vintage else "1"
    loc = "usa" if (country or "").lower() in ("usa", "united states") else "europe"
    return f"https://www.wine-searcher.com/find/{slug}/{v_seg}/{loc}/usd"


def _format_offer_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    store_cfg = STORES.get(d["store_code"])
    d["store_name"] = store_cfg.name if store_cfg else d["store_code"]
    d["origin_region"] = store_cfg.origin_region if store_cfg else "ETC"
    d["origin_label"] = store_cfg.origin_label if store_cfg else "해외"
    d["winesearcher_url"] = _winesearcher_search_url(
        d.get("english_name") or d.get("canonical_name") or d.get("raw_title") or "",
        d.get("vintage"),
        d.get("country"),
    )
    if not d.get("vivino_url"):
        q = quote_plus(d.get("english_name") or d.get("canonical_name") or "")
        d["vivino_search_url"] = f"https://www.vivino.com/search/wines?q={q}"
    else:
        d["vivino_search_url"] = d["vivino_url"]

    for json_col, target_key in (
        ("tax_breakdown_json", "tax_breakdown"),
        ("score_breakdown_json", "score_breakdown"),
        ("benchmark_sources_json", "benchmark_sources"),
    ):
        raw_json = d.pop(json_col, None)
        if raw_json:
            try:
                d[target_key] = json.loads(raw_json)
            except Exception:
                d[target_key] = None
        else:
            d[target_key] = None

    d["in_stock"] = bool(d.get("in_stock"))
    d["is_group_buy"] = bool(d.get("is_group_buy"))
    d["is_label_damaged"] = bool(d.get("is_label_damaged"))
    d["is_flash_sale"] = bool(d.get("is_flash_sale"))
    d["is_wishlisted"] = bool(d.get("is_wishlisted"))
    return d


@app.get("/api/health")
def health() -> dict[str, Any]:
    next_run = None
    job = scheduler.get_job("daily_wine_collect") if scheduler.running else None
    if job and job.next_run_time:
        next_run = job.next_run_time.isoformat()
    with get_conn() as conn:
        offer_cnt = conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
    return {
        "status": "ok",
        "offers_count": offer_cnt,
        "stores_configured": len(STORES),
        "scheduler_active": scheduler.running,
        "next_daily_run_kst": next_run,
        "pricing_engine": "100% Free Multi-Region Consensus (FR/UK/US/Vivino)",
    }


@app.get("/api/summary")
def get_summary() -> dict[str, Any]:
    with get_conn() as conn:
        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_offers,
                SUM(CASE WHEN in_stock = 1 THEN 1 ELSE 0 END) AS in_stock_offers,
                SUM(CASE WHEN in_stock = 1 AND buy_grade = 'S' THEN 1 ELSE 0 END) AS s_grade_count,
                SUM(CASE WHEN in_stock = 1 AND buy_grade IN ('S', 'A') THEN 1 ELSE 0 END) AS recommended_count,
                SUM(CASE WHEN benchmark_krw IS NOT NULL THEN 1 ELSE 0 END) AS benchmarked_count,
                AVG(CASE WHEN in_stock = 1 AND ws_ratio IS NOT NULL THEN ws_ratio END) AS avg_ws_ratio
            FROM offers
            """
        ).fetchone()

        store_rows = conn.execute(
            """
            SELECT
                store_code,
                COUNT(*) AS total,
                SUM(CASE WHEN in_stock = 1 THEN 1 ELSE 0 END) AS in_stock,
                AVG(CASE WHEN in_stock = 1 THEN buy_score END) AS avg_score,
                MIN(CASE WHEN in_stock = 1 THEN landed_krw END) AS min_landed_krw,
                MAX(last_seen_at) AS last_seen_at
            FROM offers
            GROUP BY store_code
            """
        ).fetchall()
        store_map = {r["store_code"]: dict(r) for r in store_rows}

        last_run = conn.execute(
            "SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()

        wishlist_cnt = conn.execute("SELECT COUNT(*) FROM wishlist").fetchone()[0]

    stores_out = []
    for code, cfg in STORES.items():
        st = store_map.get(code, {})
        stores_out.append(
            {
                "code": code,
                "name": cfg.name,
                "base_url": cfg.base_url,
                "platform": cfg.platform,
                "origin_region": cfg.origin_region,
                "origin_label": cfg.origin_label,
                "currency": cfg.currency,
                "pricing_mode": cfg.pricing_mode,
                "domestic_shipping_krw": cfg.domestic_shipping_krw,
                "notes": cfg.notes,
                "total_offers": st.get("total", 0),
                "in_stock_offers": st.get("in_stock", 0),
                "avg_score": round(st["avg_score"], 1) if st.get("avg_score") else None,
                "min_landed_krw": st.get("min_landed_krw"),
                "last_seen_at": st.get("last_seen_at"),
            }
        )

    next_run = None
    job = scheduler.get_job("daily_wine_collect") if scheduler.running else None
    if job and job.next_run_time:
        next_run = job.next_run_time.isoformat()

    return {
        "kpis": {
            "total_offers": stats["total_offers"] or 0,
            "in_stock_offers": stats["in_stock_offers"] or 0,
            "s_grade_count": stats["s_grade_count"] or 0,
            "recommended_count": stats["recommended_count"] or 0,
            "benchmarked_count": stats["benchmarked_count"] or 0,
            "avg_ws_ratio": round(stats["avg_ws_ratio"], 2) if stats["avg_ws_ratio"] else None,
            "wishlist_count": wishlist_cnt,
        },
        "stores": stores_out,
        "fx_rates": get_fx_metadata(),
        "last_run": dict(last_run) if last_run else None,
        "next_daily_run_kst": next_run,
        "daily_schedule_kst": f"{DAILY_COLLECT_HOUR:02d}:{DAILY_COLLECT_MINUTE:02d} KST",
        "pricing_engine": "비비노 무료 시세(지역·세전 보정) + 직구몰 교차 비교",
    }


@app.get("/api/recommendations")
def list_recommendations(
    store: str | None = Query(default=None),
    origin: str | None = Query(default=None),
    wine_type: str | None = Query(default=None),
    grade: str | None = Query(default=None),
    min_price: int | None = Query(default=None, ge=0),
    max_price: int | None = Query(default=None, ge=0),
    min_vivino: float | None = Query(default=None, ge=1.0, le=5.0),
    in_stock_only: bool = Query(default=True),
    benchmarked_only: bool = Query(default=False),
    wishlist_only: bool = Query(default=False),
    q: str | None = Query(default=None),
    sort: str = Query(default="buy_score"),
    limit: int = Query(default=48, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    where = ["1 = 1"]
    params: list[Any] = []

    if store:
        where.append("o.store_code = ?")
        params.append(store)
    if origin:
        matching_stores = [c for c, cfg in STORES.items() if cfg.origin_region == origin]
        if matching_stores:
            placeholders = ",".join("?" for _ in matching_stores)
            where.append(f"o.store_code IN ({placeholders})")
            params.extend(matching_stores)
    if wine_type:
        where.append("w.wine_type = ?")
        params.append(wine_type)
    if grade:
        where.append("o.buy_grade = ?")
        params.append(grade.upper())
    if min_price is not None:
        where.append("o.landed_krw >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("o.landed_krw <= ?")
        params.append(max_price)
    if min_vivino is not None:
        where.append("w.vivino_rating >= ?")
        params.append(min_vivino)
    if in_stock_only:
        where.append("o.in_stock = 1")
    if benchmarked_only:
        where.append("o.benchmark_krw IS NOT NULL")
    if wishlist_only:
        where.append("wl.offer_id IS NOT NULL")
    if q and q.strip():
        like = f"%{q.strip()}%"
        where.append(
            "(o.raw_title LIKE ? OR w.canonical_name LIKE ? OR w.english_name LIKE ? OR w.region LIKE ? OR w.producer LIKE ?)"
        )
        params.extend([like, like, like, like, like])

    order_map = {
        "buy_score": "o.buy_score DESC, CASE WHEN o.ws_ratio IS NULL THEN 99 ELSE o.ws_ratio END ASC",
        "ws_ratio": "CASE WHEN o.ws_ratio IS NULL THEN 99 ELSE o.ws_ratio END ASC, o.buy_score DESC",
        "vivino": "COALESCE(w.vivino_rating, 0) DESC, COALESCE(w.vivino_ratings_count, 0) DESC, o.buy_score DESC",
        "price_asc": "o.landed_krw ASC",
        "price_desc": "o.landed_krw DESC",
        "discount": "COALESCE(o.discount_pct, 0) DESC, o.buy_score DESC",
    }
    order_clause = order_map.get(sort, order_map["buy_score"])
    where_sql = " AND ".join(where)

    with get_conn() as conn:
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT
                o.*,
                w.canonical_name, w.english_name, w.korean_name, w.producer,
                w.vintage, w.is_nv, w.wine_type, w.region, w.country, w.volume_ml,
                w.vivino_rating, w.vivino_ratings_count, w.vivino_url,
                w.vivino_price_usd, w.vivino_price_krw, w.vivino_market_country,
                w.ws_price_usd, w.ws_price_krw, w.ws_score, w.ws_source,
                w.fair_price_krw, w.fair_price_source, w.fair_price_confidence,
                w.benchmark_sources_json,
                w.rp_score, w.js_score, w.ws_critic_score, w.we_score,
                CASE WHEN wl.offer_id IS NOT NULL THEN 1 ELSE 0 END AS is_wishlisted,
                wl.target_krw AS wishlist_target_krw,
                wl.memo AS wishlist_memo
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE {where_sql}
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_format_offer_row(r) for r in rows],
    }


@app.get("/api/offers/{offer_id}")
def get_offer_detail(offer_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                o.*,
                w.canonical_name, w.english_name, w.korean_name, w.producer,
                w.vintage, w.is_nv, w.wine_type, w.region, w.country, w.volume_ml,
                w.vivino_rating, w.vivino_ratings_count, w.vivino_url,
                w.vivino_price_usd, w.vivino_price_krw, w.vivino_market_country,
                w.ws_price_usd, w.ws_price_krw, w.ws_score, w.ws_source,
                w.fair_price_krw, w.fair_price_source, w.fair_price_confidence,
                w.benchmark_sources_json,
                w.rp_score, w.js_score, w.ws_critic_score, w.we_score,
                CASE WHEN wl.offer_id IS NOT NULL THEN 1 ELSE 0 END AS is_wishlisted,
                wl.target_krw AS wishlist_target_krw,
                wl.memo AS wishlist_memo
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE o.id = ?
            """,
            (offer_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="와인 상품을 찾을 수 없습니다.")

        offer = _format_offer_row(row)

        snapshots = conn.execute(
            """
            SELECT snapshot_date, list_price_fx, landed_krw, in_stock, buy_score
            FROM price_snapshots
            WHERE offer_id = ?
            ORDER BY snapshot_date ASC
            LIMIT 90
            """,
            (offer_id,),
        ).fetchall()

        peers = conn.execute(
            """
            SELECT id, store_code, currency, list_price_fx, landed_krw, in_stock, url, buy_score, buy_grade
            FROM offers
            WHERE wine_id = ? AND id != ?
            ORDER BY landed_krw ASC
            """,
            (offer["wine_id"], offer_id),
        ).fetchall()

    peer_list = []
    for p in peers:
        pd = dict(p)
        cfg = STORES.get(pd["store_code"])
        pd["store_name"] = cfg.name if cfg else pd["store_code"]
        peer_list.append(pd)

    offer["price_history"] = [dict(s) for s in snapshots]
    offer["other_stores"] = peer_list
    return offer


@app.patch("/api/wines/{wine_id}/benchmark")
def update_wine_benchmark(wine_id: int, body: BenchmarkUpdateRequest) -> dict[str, Any]:
    """Allow manual input/override of Wine-Searcher price or critic/Vivino ratings."""
    rates = get_cached_fx_rates()
    usd_rate = float(rates.get("USD", 1380.0))

    with get_conn() as conn:
        exists = conn.execute("SELECT id FROM wines WHERE id = ?", (wine_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="와인을 찾을 수 없습니다.")

        ws_usd = body.ws_price_usd
        ws_krw = body.ws_price_krw
        if ws_usd and not ws_krw:
            ws_krw = int(round(ws_usd * usd_rate))
        elif ws_krw and not ws_usd:
            ws_usd = round(ws_krw / usd_rate, 2)

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE wines SET
                ws_price_usd = COALESCE(?, ws_price_usd),
                ws_price_krw = COALESCE(?, ws_price_krw),
                ws_source = CASE WHEN ? IS NOT NULL OR ? IS NOT NULL THEN 'manual_ws' ELSE ws_source END,
                vivino_rating = COALESCE(?, vivino_rating),
                vivino_ratings_count = COALESCE(?, vivino_ratings_count),
                rp_score = COALESCE(?, rp_score),
                js_score = COALESCE(?, js_score),
                ws_critic_score = COALESCE(?, ws_critic_score),
                updated_at = ?
            WHERE id = ?
            """,
            (
                ws_usd,
                ws_krw,
                ws_usd,
                ws_krw,
                body.vivino_rating,
                body.vivino_ratings_count,
                body.rp_score,
                body.js_score,
                body.ws_critic_score,
                now_iso,
                wine_id,
            ),
        )

    rescore_all_offers(fx_rates=rates, record_snapshot=False)
    return {"status": "updated", "wine_id": wine_id}


@app.post("/api/wines/{wine_id}/enrich")
async def enrich_single_wine(wine_id: int) -> dict[str, Any]:
    """Run live 100% free multi-region (FR/UK/US/Vivino) enrichment for a single wine."""
    rates = get_cached_fx_rates()
    usd_rate = float(rates.get("USD", 1380.0))

    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT w.id, w.english_name, w.canonical_name, w.vintage, w.country, o.store_code, o.url
            FROM wines w
            JOIN offers o ON o.wine_id = w.id
            WHERE w.id = ?
            ORDER BY o.in_stock DESC
            LIMIT 1
            """,
            (wine_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="와인을 찾을 수 없습니다.")

    async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        edata = await enrich_wine_record(
            client,
            store_code=row["store_code"],
            offer_url=row["url"],
            english_name=row["english_name"] or row["canonical_name"],
            vintage=row["vintage"],
            fx_rates=rates,
            country_hint=row["country"],
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    viv_krw = int(round(edata.vivino_price_usd * usd_rate)) if edata.vivino_price_usd else None
    quotes_json = (
        json.dumps([q.to_dict() for q in edata.quotes], ensure_ascii=False)
        if edata.quotes
        else None
    )

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE wines SET
                vivino_rating = COALESCE(?, vivino_rating),
                vivino_ratings_count = COALESCE(?, vivino_ratings_count),
                vivino_url = COALESCE(?, vivino_url),
                vivino_price_usd = COALESCE(?, vivino_price_usd),
                vivino_price_krw = COALESCE(?, vivino_price_krw),
                vivino_market_country = COALESCE(?, vivino_market_country),
                fair_price_krw = COALESCE(?, fair_price_krw),
                fair_price_source = COALESCE(?, fair_price_source),
                fair_price_confidence = COALESCE(?, fair_price_confidence),
                benchmark_sources_json = COALESCE(?, benchmark_sources_json),
                rp_score = COALESCE(?, rp_score),
                js_score = COALESCE(?, js_score),
                ws_critic_score = COALESCE(?, ws_critic_score),
                we_score = COALESCE(?, we_score),
                enriched_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                edata.vivino_rating,
                edata.vivino_ratings_count,
                edata.vivino_url,
                edata.vivino_price_usd,
                viv_krw,
                edata.vivino_market_country,
                edata.fair_price_krw,
                edata.fair_price_source,
                edata.fair_price_confidence,
                quotes_json,
                edata.rp_score,
                edata.js_score,
                edata.ws_critic_score,
                edata.we_score,
                now_iso,
                now_iso,
                wine_id,
            ),
        )

    rescore_all_offers(fx_rates=rates, record_snapshot=False)
    return {
        "status": "enriched",
        "wine_id": wine_id,
        "vivino_rating": edata.vivino_rating,
        "vivino_ratings_count": edata.vivino_ratings_count,
        "fair_price_krw": edata.fair_price_krw,
        "fair_price_confidence": edata.fair_price_confidence,
        "quotes_count": len(edata.quotes),
    }


@app.post("/api/tax/calculate")
async def calculate_tax_endpoint(req: TaxCalculationRequest) -> dict[str, Any]:
    rates = get_cached_fx_rates()
    if req.currency.upper() not in rates:
        rates = await refresh_fx_rates()

    res = calculate_landed_cost(
        price_fx=req.price_fx,
        currency=req.currency,
        fx_rates=rates,
        bottles=req.bottles,
        volume_ml_per_bottle=req.volume_ml_per_bottle,
        intl_shipping_fx=req.intl_shipping_fx,
        domestic_shipping_krw=req.domestic_shipping_krw,
        pricing_mode=req.pricing_mode,
        fta_eligible=req.fta_eligible,
        card_fee_rate=req.card_fee_rate,
    )
    out = res.to_dict()

    if req.winesearcher_usd:
        usd_rate = float(rates.get("USD", 1380.0))
        bench_krw = int(round(req.winesearcher_usd * usd_rate * (req.volume_ml_per_bottle / 750.0)))
        ev = evaluate_offer(
            landed_krw=res.per_bottle_landed_krw,
            benchmark_krw=bench_krw,
            vivino_rating=req.vivino_rating,
            vivino_ratings_count=200 if req.vivino_rating else None,
        )
        out["evaluation"] = {
            **ev.to_dict(),
            "benchmark_krw": bench_krw,
        }
    return out


@app.post("/api/wishlist/{offer_id}")
def add_to_wishlist(offer_id: int, body: WishlistToggleRequest | None = None) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        exists = conn.execute("SELECT id FROM offers WHERE id = ?", (offer_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="상품을 찾을 수 없습니다.")
        conn.execute(
            """
            INSERT INTO wishlist (offer_id, target_krw, memo, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(offer_id) DO UPDATE SET
                target_krw = excluded.target_krw,
                memo = excluded.memo
            """,
            (
                offer_id,
                body.target_krw if body else None,
                body.memo if body else None,
                now_iso,
            ),
        )
    return {"status": "saved", "offer_id": offer_id}


@app.delete("/api/wishlist/{offer_id}")
def remove_from_wishlist(offer_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute("DELETE FROM wishlist WHERE offer_id = ?", (offer_id,))
    return {"status": "removed", "offer_id": offer_id}


@app.post("/api/collect")
async def trigger_collection(
    background_tasks: BackgroundTasks,
    body: CollectRequest | None = None,
    sync: bool = Query(default=False),
) -> dict[str, Any]:
    stores = body.stores if body else None
    max_items = body.max_items_per_store if body else None
    enrich_limit = body.enrich_limit if body else None

    if sync:
        return await run_collection_pipeline(
            store_codes=stores,
            max_items_per_store=max_items,
            enrich_limit=enrich_limit,
            trigger_type="manual_sync",
        )

    background_tasks.add_task(
        run_collection_pipeline,
        store_codes=stores,
        max_items_per_store=max_items,
        enrich_limit=enrich_limit,
        trigger_type="manual_ui",
    )
    return {"status": "started", "message": "백그라운드에서 최신 와인 직구가 수집을 시작했습니다."}


@app.get("/api/runs")
def list_collection_runs(limit: int = Query(default=15, ge=1, le=50)) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM collection_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("stores_json"):
            try:
                d["stores"] = json.loads(d["stores_json"])
            except Exception:
                d["stores"] = []
        out.append(d)
    return out


FRONTEND_DIR = BASE_DIR / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR)), name="assets")


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not built yet.")
    return FileResponse(str(index_file))
