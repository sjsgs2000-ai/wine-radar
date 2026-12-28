"""Daily collection, normalization, free enrichment, vintage scoring, alerts, and snapshotting pipeline."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from collections import Counter
import html
from datetime import datetime, timezone, timedelta
import json
import logging
import re
from typing import Any
import unicodedata

import httpx

from app.collectors import get_collector
from app.config import (
    DEFAULT_CARD_FEE_RATE,
    ENRICH_BATCH_SIZE,
    ENRICH_CONCURRENCY,
    MAX_ENRICH_PER_RUN,
    MAX_ITEMS_PER_STORE,
    STORES,
    USER_AGENT,
    VIVINO_PRICE_BATCH_SIZE,
)
from app.database import get_conn, init_db
from app.services.alerts import detect_and_record_alerts, dispatch_external_notifications
from app.services.domestic_prices import is_cuvee_compatible, recompute_domestic_reference
from app.services.domestic_market import match_vinobot, store_market_prices, sync_vinobot_catalog, vinobot_sync_due
from app.services.enrichment import (
    VIVINO_STATS,
    _clean_vivino_query_no_vintage,
    _distinct,
    _norm_tokens,
    adjust_vivino_price_usd,
    enrich_wine_record,
    extract_store_page_metadata,
    extract_vivino_wine_id,
    fetch_vivino_batch_prices,
    fetch_vivino_enrichment,
    fetch_vivino_wine_vintages,
    select_api_median_price,
    vivino_paused,
    with_producer,
)
from app.services.fx import get_cached_fx_rates, refresh_fx_rates
from app.services.overseas_sync import download_overseas, import_overseas
from app.services.geography import GeoMatch, geo_from_stored, merge_geo
from app.services.normalizer import PROMO_BRACKET_RE, normalize_wine, peer_match_key
from app.services.producers import infer_producers, match_producer, same_producer_key
from app.services.recommender import evaluate_offer
from app.services.tax_calculator import calculate_landed_cost
from app.services.vintage_chart import evaluate_vintage

logger = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))

_pipeline_lock = asyncio.Lock()

# Store comparison (used when a wine has no overseas price): sold-out prices seen this recently
# still count, and a neighbouring vintage this close is used when no store has the same one.
PEER_RECENT_DAYS = 90
PEER_VINTAGE_SPAN = 2


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def _snapshot_previous_offer_state(store_codes: list[str]) -> dict[tuple[str, str], dict[str, Any]]:
    if not store_codes:
        return {}
    placeholders = ",".join("?" for _ in store_codes)
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT store_code, external_id, landed_krw, in_stock, list_price_fx, currency
            FROM offers
            WHERE store_code IN ({placeholders})
            """,
            store_codes,
        ).fetchall()
    return {
        (r["store_code"], r["external_id"]): {
            "landed_krw": int(r["landed_krw"]),
            "in_stock": bool(r["in_stock"]),
            "list_price_fx": float(r["list_price_fx"]) if r["list_price_fx"] is not None else None,
            "currency": r["currency"],
        }
        for r in rows
    }


async def run_collection_pipeline(
    *,
    store_codes: list[str] | None = None,
    max_items_per_store: int | None = None,
    enrich_limit: int | None = None,
    trigger_type: str = "manual",
    wait_if_running: bool = False,
) -> dict[str, Any]:
    """Execute end-to-end daily collection across selected wine direct-import sites.

    ``wait_if_running`` lets the daily full collection queue behind a running quick scan
    instead of being silently skipped.
    """
    if _pipeline_lock.locked() and not wait_if_running:
        return {"status": "already_running", "message": "이미 수집 작업이 진행 중입니다."}

    async with _pipeline_lock:
        ensure_geo_backfill()
        init_db()
        target_stores = [s for s in (store_codes or list(STORES.keys())) if s in STORES]
        limit_per_store = MAX_ITEMS_PER_STORE if max_items_per_store is None else max_items_per_store
        max_enrich = MAX_ENRICH_PER_RUN if enrich_limit is None else enrich_limit

        # Capture previous state for real-time price drop / new drop / restock detection
        previous_state = _snapshot_previous_offer_state(target_stores)

        started_at = _now_iso()
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO collection_runs (started_at, status, trigger_type, stores_json)
                VALUES (?, 'running', ?, ?)
                """,
                (started_at, trigger_type, json.dumps(target_stores)),
            )
            run_id = cur.lastrowid

        try:
            fx_rates = await refresh_fx_rates()
            usd_rate = float(fx_rates.get("USD", 1380.0))

            collectors = [(code, get_collector(code)) for code in target_stores]
            results = await asyncio.gather(
                *(c.fetch_offers(max_items=limit_per_store) for _, c in collectors),
                return_exceptions=True,
            )

            total_collected = 0
            per_store_counts: dict[str, int] = {}
            fully_listed_stores: list[str] = []
            enrich_candidates: list[tuple[int, str, str, str, int | None, str | None, str | None]] = []
            seen_enrich_wine_ids: set[int] = set()
            now_iso = _now_iso()

            with get_conn() as conn:
                for (code, _), res in zip(collectors, results):
                    if isinstance(res, Exception):
                        logger.error("[%s] collection failed: %s", code, res)
                        per_store_counts[code] = 0
                        continue

                    store_cfg = STORES[code]
                    count = 0
                    # A complete (non-truncated) catalog lets us mark vanished listings as sold out.
                    if res and (limit_per_store <= 0 or len(res) < limit_per_store):
                        fully_listed_stores.append(code)
                    for raw in res:
                        raw.raw_title = html.unescape(raw.raw_title or "").strip()
                        norm = normalize_wine(
                            raw.raw_title,
                            vendor=raw.vendor,
                            raw_type=raw.raw_type,
                            body_text=raw.body_text,
                            tags=raw.tags,
                            store_code=code,
                        )
                        if norm.is_non_wine:
                            continue

                        v_assess = evaluate_vintage(
                            vintage=norm.vintage,
                            is_nv=norm.is_nv,
                            country=norm.country,
                            region=norm.region,
                            sub_region=norm.sub_region,
                            wine_type=norm.wine_type,
                        )
                        aroma_json = json.dumps(norm.aroma_tags, ensure_ascii=False) if norm.aroma_tags else None

                        existing_wine = conn.execute(
                            """
                            SELECT id, enriched_at, fair_price_krw,
                                   country, region, sub_region
                            FROM wines WHERE wine_key = ?
                            """,
                            (norm.wine_key,),
                        ).fetchone()

                        if existing_wine:
                            wine_id = existing_wine["id"]
                            geo = merge_geo(
                                GeoMatch(norm.country, norm.region, norm.sub_region),
                                geo_from_stored(
                                    existing_wine["country"],
                                    existing_wine["region"],
                                    existing_wine["sub_region"],
                                ),
                            )
                            conn.execute(
                                """
                                UPDATE wines SET
                                    english_name = COALESCE(NULLIF(english_name, ''), ?),
                                    korean_name = COALESCE(korean_name, ?),
                                    producer = COALESCE(?, producer),
                                    wine_type = CASE WHEN wine_type = 'Unknown' THEN ? ELSE wine_type END,
                                    region = ?,
                                    sub_region = ?,
                                    country = ?,
                                    grapes = COALESCE(grapes, ?),
                                    tasting_notes = COALESCE(tasting_notes, ?),
                                    aroma_tags_json = COALESCE(aroma_tags_json, ?),
                                    style_sweetness = COALESCE(style_sweetness, ?),
                                    style_acidity = COALESCE(style_acidity, ?),
                                    style_body = COALESCE(style_body, ?),
                                    style_tannin = COALESCE(style_tannin, ?),
                                    vintage_score = COALESCE(vintage_score, ?),
                                    vintage_grade = COALESCE(vintage_grade, ?),
                                    vintage_note = COALESCE(vintage_note, ?),
                                    drink_window = COALESCE(drink_window, ?),
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    norm.english_name,
                                    norm.korean_name,
                                    norm.producer,
                                    norm.wine_type,
                                    geo.region,
                                    geo.sub_region,
                                    geo.country,
                                    norm.grapes,
                                    norm.tasting_notes,
                                    aroma_json,
                                    norm.style_sweetness,
                                    norm.style_acidity,
                                    norm.style_body,
                                    norm.style_tannin,
                                    v_assess.score,
                                    v_assess.grade,
                                    v_assess.note,
                                    v_assess.drink_window,
                                    now_iso,
                                    wine_id,
                                ),
                            )
                            # Never-enriched wines are done in this run; ones whose overseas
                            # price was not found are retried by the backlog with backoff.
                            needs_enrich = existing_wine["enriched_at"] is None
                        else:
                            w_cur = conn.execute(
                                """
                                INSERT INTO wines (
                                    wine_key, canonical_name, english_name, korean_name,
                                    producer, vintage, is_nv, wine_type, region, sub_region,
                                    country, grapes, tasting_notes, aroma_tags_json,
                                    style_sweetness, style_acidity, style_body, style_tannin,
                                    vintage_score, vintage_grade, vintage_note, drink_window,
                                    volume_ml, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    norm.wine_key,
                                    norm.canonical_name,
                                    norm.english_name,
                                    norm.korean_name,
                                    norm.producer,
                                    norm.vintage,
                                    1 if norm.is_nv else 0,
                                    norm.wine_type,
                                    norm.region,
                                    norm.sub_region,
                                    norm.country,
                                    norm.grapes,
                                    norm.tasting_notes,
                                    aroma_json,
                                    norm.style_sweetness,
                                    norm.style_acidity,
                                    norm.style_body,
                                    norm.style_tannin,
                                    v_assess.score,
                                    v_assess.grade,
                                    v_assess.note,
                                    v_assess.drink_window,
                                    norm.volume_ml,
                                    now_iso,
                                ),
                            )
                            wine_id = int(w_cur.lastrowid)
                            needs_enrich = True

                        landed = calculate_landed_cost(
                            price_fx=raw.list_price_fx,
                            currency=raw.currency,
                            fx_rates=fx_rates,
                            bottles=1,
                            volume_ml_per_bottle=norm.volume_ml,
                            intl_shipping_fx=store_cfg.intl_shipping_per_bottle_fx,
                            domestic_shipping_krw=store_cfg.domestic_shipping_krw,
                            pricing_mode=store_cfg.pricing_mode,
                            fta_eligible=store_cfg.fta_eligible,
                            card_fee_rate=DEFAULT_CARD_FEE_RATE,
                        )

                        discount_pct = 0.0
                        if raw.regular_price_fx and raw.regular_price_fx > raw.list_price_fx:
                            discount_pct = round(
                                ((raw.regular_price_fx - raw.list_price_fx) / raw.regular_price_fx) * 100.0,
                                1,
                            )

                        conn.execute(
                            """
                            INSERT INTO offers (
                                store_code, external_id, wine_id, raw_title, url, image_url,
                                currency, list_price_fx, regular_price_fx, discount_pct,
                                in_stock, is_group_buy, is_label_damaged, is_flash_sale,
                                pricing_mode, landed_krw, product_krw, tax_krw, shipping_krw,
                                card_fee_krw, tax_breakdown_json, first_seen_at, last_seen_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(store_code, external_id) DO UPDATE SET
                                wine_id = excluded.wine_id,
                                raw_title = excluded.raw_title,
                                url = excluded.url,
                                image_url = COALESCE(excluded.image_url, offers.image_url),
                                list_price_fx = excluded.list_price_fx,
                                regular_price_fx = excluded.regular_price_fx,
                                discount_pct = excluded.discount_pct,
                                in_stock = excluded.in_stock,
                                is_group_buy = excluded.is_group_buy,
                                is_label_damaged = excluded.is_label_damaged,
                                is_flash_sale = excluded.is_flash_sale,
                                landed_krw = excluded.landed_krw,
                                product_krw = excluded.product_krw,
                                tax_krw = excluded.tax_krw,
                                shipping_krw = excluded.shipping_krw,
                                card_fee_krw = excluded.card_fee_krw,
                                tax_breakdown_json = excluded.tax_breakdown_json,
                                last_seen_at = excluded.last_seen_at
                            """,
                            (
                                code,
                                raw.external_id,
                                wine_id,
                                raw.raw_title,
                                raw.url,
                                raw.image_url,
                                raw.currency,
                                raw.list_price_fx,
                                raw.regular_price_fx,
                                discount_pct,
                                1 if raw.in_stock else 0,
                                1 if norm.is_group_buy else 0,
                                1 if norm.is_label_damaged else 0,
                                1 if norm.is_flash_sale else 0,
                                store_cfg.pricing_mode,
                                landed.total_landed_krw,
                                landed.product_krw,
                                landed.total_tax_krw,
                                landed.intl_shipping_krw + landed.domestic_shipping_krw,
                                landed.card_fee_krw,
                                json.dumps(landed.to_dict(), ensure_ascii=False),
                                now_iso,
                                now_iso,
                            ),
                        )

                        if needs_enrich and wine_id not in seen_enrich_wine_ids and raw.in_stock:
                            seen_enrich_wine_ids.add(wine_id)
                            enrich_candidates.append(
                                EnrichCandidate(
                                    wine_id=wine_id,
                                    store_code=code,
                                    url=raw.url,
                                    english_name=norm.english_name,
                                    vintage=norm.vintage,
                                    country=norm.country,
                                    korean_name=norm.korean_name,
                                    producer=norm.producer,
                                )
                            )

                        count += 1
                        total_collected += 1
                    per_store_counts[code] = count

                # Listings that vanished from a fully listed store are sold out / delisted.
                for code in fully_listed_stores:
                    conn.execute(
                        "UPDATE offers SET in_stock = 0 WHERE store_code = ? AND last_seen_at < ? AND in_stock = 1",
                        (code, now_iso),
                    )

            ordered_candidates = _interleave_by_store(enrich_candidates)[:max_enrich]
            enriched_count = 0

            if ordered_candidates:
                enriched_count = await _enrich_batch(ordered_candidates, fx_rates)

            with get_conn() as conn:
                resolve_catalogue_producers(conn)
            _delete_orphan_wines()
            rescore_all_offers(fx_rates=fx_rates, record_snapshot=True)

            # Detect & dispatch alerts ONLY for the stores collected in this run
            succeeded_stores = [
                code for (code, _), res in zip(collectors, results) if not isinstance(res, Exception)
            ]
            new_alerts = detect_and_record_alerts(previous_state, store_codes=succeeded_stores)
            push_status = await dispatch_external_notifications(new_alerts)

            finished_at = _now_iso()
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE collection_runs
                    SET finished_at = ?, status = 'completed',
                        items_collected = ?, items_enriched = ?
                    WHERE id = ?
                    """,
                    (finished_at, total_collected, enriched_count, run_id),
                )

            return {
                "run_id": run_id,
                "status": "completed",
                "items_collected": total_collected,
                "items_enriched": enriched_count,
                "alerts_created": len(new_alerts),
                "push_status": push_status,
                "per_store": per_store_counts,
                "fx_rates": fx_rates,
            }
        except Exception as exc:
            logger.exception("Collection pipeline failed")
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE collection_runs
                    SET finished_at = ?, status = 'failed', error_message = ?
                    WHERE id = ?
                    """,
                    (_now_iso(), str(exc)[:500], run_id),
                )
            raise


def _upsert_vivino_vintages(conn: Any, vivino_wine_id: int, vintages: dict[int, int] | None, now_iso: str) -> None:
    if not vivino_wine_id or not vintages:
        return
    for yr, vid in vintages.items():
        if not vid:
            continue
        conn.execute(
            """
            INSERT INTO vivino_wine_vintages (vivino_wine_id, vintage_year, vivino_vintage_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(vivino_wine_id, vintage_year) DO UPDATE SET
                vivino_vintage_id = excluded.vivino_vintage_id,
                updated_at = excluded.updated_at
            """,
            (int(vivino_wine_id), int(yr), int(vid), now_iso),
        )


def apply_enrichment(conn: Any, wine_id: int, edata: Any, usd_rate: float) -> None:
    """Persist one wine's free enrichment result (shared by the pipeline and the single-wine API)."""
    cur_geo_row = conn.execute(
        "SELECT country, region, sub_region, vintage, vivino_wine_id, vivino_vintage_id FROM wines WHERE id = ?",
        (wine_id,),
    ).fetchone()
    cur_geo = (
        geo_from_stored(cur_geo_row["country"], cur_geo_row["region"], cur_geo_row["sub_region"])
        if cur_geo_row
        else GeoMatch()
    )
    geo = merge_geo(cur_geo, edata.geo or GeoMatch())
    now_e = _now_iso()

    viv_wid = (
        getattr(edata, "vivino_wine_id", None)
        or extract_vivino_wine_id(edata.vivino_url)
        or (cur_geo_row["vivino_wine_id"] if cur_geo_row else None)
    )
    viv_vintages = getattr(edata, "vivino_vintages", None) or {}
    if viv_wid and viv_vintages:
        _upsert_vivino_vintages(conn, int(viv_wid), viv_vintages, now_e)
    viv_vid = getattr(edata, "vivino_vintage_id", None) or (
        cur_geo_row["vivino_vintage_id"] if cur_geo_row else None
    )
    if viv_wid and not viv_vid and cur_geo_row:
        yr_key = int(cur_geo_row["vintage"] or 0)
        vrow = conn.execute(
            "SELECT vivino_vintage_id FROM vivino_wine_vintages WHERE vivino_wine_id = ? AND vintage_year = ?",
            (int(viv_wid), yr_key),
        ).fetchone()
        if vrow:
            viv_vid = int(vrow["vivino_vintage_id"])

    if (edata.vivino_market_country or "").upper() == "KR":
        # A Korean-market lookup (local PC) must not replace an overseas price imported
        # from the overseas server, nor store a tax-included Korean price as "overseas".
        edata.vivino_price_usd = None
        edata.vivino_price_basis = None
        edata.vivino_market_country = None
        edata.fair_price_krw = None
        edata.fair_price_source = None
        edata.fair_price_confidence = None
        edata.quotes = []
    viv_krw = (
        int(round(edata.vivino_price_usd * usd_rate))
        if edata.vivino_price_usd
        else None
    )
    quotes_json = (
        json.dumps([q.to_dict() for q in edata.quotes], ensure_ascii=False)
        if edata.quotes
        else None
    )
    aromas_json = (
        json.dumps(edata.aroma_tags, ensure_ascii=False)
        if edata.aroma_tags
        else None
    )
    conn.execute(
        """
        UPDATE wines SET
            producer = COALESCE(producer, ?),
            vivino_rating = COALESCE(?, vivino_rating),
            vivino_ratings_count = COALESCE(?, vivino_ratings_count),
            vivino_url = COALESCE(?, vivino_url),
            vivino_wine_id = COALESCE(?, vivino_wine_id),
            vivino_vintage_id = COALESCE(?, vivino_vintage_id),
            vivino_price_usd = COALESCE(?, vivino_price_usd),
            vivino_price_krw = COALESCE(?, vivino_price_krw),
            vivino_market_country = COALESCE(?, vivino_market_country),
            vivino_price_basis = COALESCE(?, vivino_price_basis),
            fair_price_krw = COALESCE(?, fair_price_krw),
            fair_price_source = COALESCE(?, fair_price_source),
            fair_price_confidence = COALESCE(?, fair_price_confidence),
            benchmark_sources_json = COALESCE(?, benchmark_sources_json),
            dotori_price_avg_krw = COALESCE(?, dotori_price_avg_krw),
            domestic_price_min_krw = COALESCE(?, domestic_price_min_krw),
            domestic_price_max_krw = COALESCE(?, domestic_price_max_krw),
            domestic_price_count = COALESCE(?, domestic_price_count),
            dotori_wine_id = COALESCE(?, dotori_wine_id),
            domestic_price_url = COALESCE(?, domestic_price_url),
            domestic_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE domestic_updated_at END,
            rp_score = COALESCE(?, rp_score),
            js_score = COALESCE(?, js_score),
            ws_critic_score = COALESCE(?, ws_critic_score),
            we_score = COALESCE(?, we_score),
            region = ?,
            sub_region = ?,
            country = ?,
            grapes = COALESCE(?, grapes),
            tasting_notes = COALESCE(?, tasting_notes),
            aroma_tags_json = COALESCE(?, aroma_tags_json),
            food_pairing = COALESCE(?, food_pairing),
            style_sweetness = COALESCE(?, style_sweetness),
            style_acidity = COALESCE(?, style_acidity),
            style_body = COALESCE(?, style_body),
            style_tannin = COALESCE(?, style_tannin),
            enriched_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            getattr(edata, "producer", None),
            edata.vivino_rating,
            edata.vivino_ratings_count,
            edata.vivino_url,
            viv_wid,
            viv_vid,
            edata.vivino_price_usd,
            viv_krw,
            edata.vivino_market_country,
            edata.vivino_price_basis,
            edata.fair_price_krw,
            edata.fair_price_source,
            edata.fair_price_confidence,
            quotes_json,
            edata.domestic_price_avg_krw,
            edata.domestic_price_min_krw,
            edata.domestic_price_max_krw,
            edata.domestic_price_count or None,
            edata.dotori_wine_id,
            edata.domestic_price_url,
            edata.domestic_price_avg_krw,
            now_e,
            edata.rp_score,
            edata.js_score,
            edata.ws_critic_score,
            edata.we_score,
            geo.region,
            geo.sub_region,
            geo.country,
            edata.grapes,
            edata.tasting_notes,
            aromas_json,
            edata.food_pairing,
            edata.style_sweetness,
            edata.style_acidity,
            edata.style_body,
            edata.style_tannin,
            now_e,
            now_e,
            wine_id,
        ),
    )
    if edata.dotori_sightings:
        conn.execute(
            "DELETE FROM domestic_price_reports WHERE wine_id = ? AND note LIKE '[도토리]%'",
            (wine_id,),
        )
        for sg in edata.dotori_sightings[:6]:
            ch_lbl = f"{sg.mart_name} {sg.branch_name}".strip()
            note_lbl = f"[도토리] {'행사' if sg.is_sale else '실구매'}"
            conn.execute(
                """
                INSERT INTO domestic_price_reports (wine_id, channel_name, price_krw, vintage, note, purchased_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wine_id,
                    ch_lbl,
                    sg.price_krw,
                    int(sg.vintage) if sg.vintage.isdigit() else None,
                    note_lbl,
                    sg.purchase_date,
                    now_e,
                ),
            )
    if getattr(edata, "dailyshot_prices", None) is not None:
        store_market_prices(conn, wine_id, "dailyshot", edata.dailyshot_prices)
    refresh_vinobot_match(conn, wine_id)
    recompute_domestic_reference(conn, wine_id)


def refresh_vinobot_match(conn: Any, wine_id: int) -> None:
    """Match one wine against the locally synced 비노봇 price list."""
    w = conn.execute(
        "SELECT english_name, korean_name, producer, vintage FROM wines WHERE id = ?", (wine_id,)
    ).fetchone()
    if not w:
        return
    store_market_prices(
        conn,
        wine_id,
        "vinobot",
        match_vinobot(
            conn,
            english_name=w["english_name"],
            korean_name=w["korean_name"],
            producer=w["producer"],
            vintage=w["vintage"],
        ),
    )


async def sync_vinobot_if_due(force: bool = False) -> int:
    """Weekly: download 비노봇's price list, then re-match every wine and refresh domestic prices."""
    with get_conn() as conn:
        if not force and not vinobot_sync_due(conn):
            return 0
    n = await sync_vinobot_catalog(get_conn)
    if not n:
        return 0
    async with _pipeline_lock:  # don't rescore while a collection run is writing
        with get_conn() as conn:
            for (wid,) in conn.execute("SELECT id FROM wines").fetchall():
                refresh_vinobot_match(conn, wid)
                recompute_domestic_reference(conn, wid)
        rescore_all_offers(record_snapshot=False)
    return n


async def sync_overseas_prices(url: str | None = None) -> dict[str, Any]:
    """Download the overseas-server Vivino prices and apply them to local wines."""
    payload = await download_overseas(url)
    if not payload:
        return {"status": "unavailable", "matched": 0, "priced": 0}
    async with _pipeline_lock:
        with get_conn() as conn:
            res = import_overseas(conn, payload)
        if res["priced"]:
            rescore_all_offers(record_snapshot=False)
    return {"status": "ok", "generated_at": payload.get("generated_at"), **res}


@dataclass
class EnrichCandidate:
    wine_id: int
    store_code: str
    url: str
    english_name: str
    vintage: int | None
    country: str | None
    korean_name: str | None
    producer: str | None


# Retry delays (hours) after an enrichment that found no overseas price
ENRICH_BACKOFF_HOURS = (6, 24, 72, 168)
_enrich_lock = asyncio.Lock()


async def _enrich_batch(cands: list[EnrichCandidate], fx_rates: dict[str, float]) -> int:
    """Enrich wines concurrently (polite to Vivino/Dotori) and persist results + retry schedule."""
    if not cands:
        return 0
    usd_rate = float(fx_rates.get("USD", 1380.0))
    async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        sem = asyncio.Semaphore(ENRICH_CONCURRENCY)

        async def _worker(c: EnrichCandidate):
            async with sem:
                data = await enrich_wine_record(
                    client,
                    store_code=c.store_code,
                    offer_url=c.url,
                    english_name=c.english_name,
                    vintage=c.vintage,
                    fx_rates=fx_rates,
                    country_hint=c.country,
                    korean_name=c.korean_name,
                    producer=c.producer,
                )
                return c.wine_id, data

        results = await asyncio.gather(*(_worker(c) for c in cands), return_exceptions=True)

    found = 0
    now = datetime.now(timezone.utc)
    paused = vivino_paused()
    with get_conn() as conn:
        for c, res in zip(cands, results):
            if isinstance(res, Exception):
                logger.debug("Enrichment failed for wine %s: %s", c.wine_id, res)
                if not paused:
                    _schedule_retry(conn, c.wine_id, now)
                continue
            wid, edata = res
            has_any = any(
                (
                    edata.vivino_price_usd,
                    edata.fair_price_krw,
                    edata.vivino_rating,
                    edata.vivino_url,
                    getattr(edata, "vivino_wine_id", None),
                    edata.domestic_price_avg_krw,
                    edata.tasting_notes,
                )
            )
            if paused and not has_any:
                continue
            apply_enrichment(conn, wid, edata, usd_rate)
            if edata.vivino_price_usd or edata.fair_price_krw:
                conn.execute(
                    "UPDATE wines SET enrich_attempts = 0, enrich_next_at = NULL WHERE id = ?", (wid,)
                )
            elif not paused:
                _schedule_retry(conn, wid, now)
            if edata.vivino_rating or edata.fair_price_krw or edata.domestic_price_avg_krw:
                found += 1
    return found


def _schedule_retry(conn: Any, wine_id: int, now: datetime) -> None:
    row = conn.execute("SELECT enrich_attempts FROM wines WHERE id = ?", (wine_id,)).fetchone()
    attempts = int(row["enrich_attempts"] or 0) if row else 0
    hours = ENRICH_BACKOFF_HOURS[min(attempts, len(ENRICH_BACKOFF_HOURS) - 1)]
    conn.execute(
        "UPDATE wines SET enrich_attempts = ?, enrich_next_at = ?, enriched_at = COALESCE(enriched_at, ?) WHERE id = ?",
        (attempts + 1, (now + timedelta(hours=hours)).isoformat(), now.isoformat(), wine_id),
    )


def _link_missing_vintage_ids(conn: Any) -> int:
    """Attach vivino_vintage_id to wines whose (vivino_wine_id, vintage) already lives in cache."""
    cur = conn.execute(
        """
        UPDATE wines
        SET vivino_vintage_id = (
            SELECT vv.vivino_vintage_id
            FROM vivino_wine_vintages vv
            WHERE vv.vivino_wine_id = wines.vivino_wine_id
              AND vv.vintage_year = CASE WHEN wines.is_nv = 1 OR wines.vintage IS NULL THEN 0 ELSE wines.vintage END
        )
        WHERE vivino_wine_id IS NOT NULL
          AND vivino_vintage_id IS NULL
          AND EXISTS (
              SELECT 1 FROM vivino_wine_vintages vv
              WHERE vv.vivino_wine_id = wines.vivino_wine_id
                AND vv.vintage_year = CASE WHEN wines.is_nv = 1 OR wines.vintage IS NULL THEN 0 ELSE wines.vintage END
          )
        """
    )
    return cur.rowcount or 0


def _vivino_group_key(raw_name: str) -> str | None:
    cq = _clean_vivino_query_no_vintage(raw_name)
    if not cq:
        return None
    toks = _norm_tokens(cq)
    dist = _distinct(toks)
    if not dist or max(len(t) for t in dist) < 4:
        return None
    key = "".join(c for c in unicodedata.normalize("NFKD", cq) if not unicodedata.combining(c)).lower()
    # Skip bare producer-only "domaine <one word>" / "maison <one word>" titles (multiple cuvées exist)
    if len(toks) == 1 and re.match(r"^(domaine|maison)\s+", key):
        return None
    return key


def _propagate_vivino_wine_ids(conn: Any) -> int:
    """Share unambiguous vivino_wine_id across sibling vintages of the exact same wine."""
    rows = conn.execute(
        """
        SELECT id, english_name, canonical_name, producer, wine_type, vivino_wine_id, vivino_url
        FROM wines
        """
    ).fetchall()
    by_sig: dict[str, list[Any]] = {}
    for r in rows:
        raw_name = with_producer(r["english_name"] or r["canonical_name"] or "", r["producer"])
        sig = _vivino_group_key(raw_name)
        if not sig:
            continue
        by_sig.setdefault(sig, []).append(r)

    updated = 0
    now_iso = _now_iso()
    for sig, group in by_sig.items():
        if len(group) < 2:
            continue
        mapped = [r for r in group if r["vivino_wine_id"]]
        unmapped = [r for r in group if not r["vivino_wine_id"]]
        if not mapped or not unmapped:
            continue
        wids = {int(r["vivino_wine_id"]) for r in mapped}
        if len(wids) != 1:
            continue
        donor = mapped[0]
        wid_val = int(donor["vivino_wine_id"])
        donor_url = donor["vivino_url"]
        donor_name = donor["english_name"] or donor["canonical_name"] or sig
        donor_type = donor["wine_type"] or "Unknown"
        for target in unmapped:
            t_name = target["english_name"] or target["canonical_name"] or ""
            t_type = target["wine_type"] or "Unknown"
            if donor_type != "Unknown" and t_type != "Unknown" and donor_type != t_type:
                continue
            if not is_cuvee_compatible(donor_name, t_name):
                continue
            conn.execute(
                """
                UPDATE wines
                SET vivino_wine_id = ?, vivino_url = COALESCE(vivino_url, ?), updated_at = ?
                WHERE id = ? AND vivino_wine_id IS NULL
                """,
                (wid_val, donor_url, now_iso, target["id"]),
            )
            updated += 1
    return updated


async def _run_vivino_price_batches(
    client: httpx.AsyncClient,
    fx_rates: dict[str, float],
    max_batches: int,
) -> dict[str, Any]:
    """Stage 2: Batch-fetch Vivino official market medians via /api/prices for wines with vintage IDs."""
    if max_batches <= 0 or vivino_paused():
        return {"batches": 0, "priced": 0, "upgraded": 0, "market": None}

    with get_conn() as conn:
        now_utc = datetime.now(timezone.utc)
        recent_cutoff = (now_utc - timedelta(days=30)).isoformat()
        # A neighbour-vintage estimate is retried at most once a day: enough to pick up an
        # exact vintage that appears later without re-fetching the same estimates every run.
        estimate_retry_before = (now_utc - timedelta(hours=24)).isoformat()
        targets = conn.execute(
            """
            SELECT w.id, w.vintage, w.is_nv, w.vivino_wine_id, w.vivino_vintage_id,
                   w.vivino_price_usd, w.vivino_market_country, w.fair_price_source,
                   w.country,
                   MAX(CASE WHEN o.in_stock = 1 THEN 1 ELSE 0 END) AS has_in_stock
            FROM wines w
            JOIN offers o ON o.wine_id = w.id
            WHERE w.vivino_wine_id IS NOT NULL
              AND (o.in_stock = 1 OR o.last_seen_at >= ?)
              AND (
                  w.vivino_price_usd IS NULL
                  OR UPPER(COALESCE(w.vivino_market_country, '')) IN ('', 'KR')
                  OR COALESCE(w.fair_price_source, '') != 'vivino_api_median'
              )
              AND (
                  COALESCE(w.fair_price_source, '') != 'vivino_api_neighbor_estimate'
                  OR w.enriched_at IS NULL
                  OR w.enriched_at <= ?
              )
            GROUP BY w.id
            ORDER BY
              -- Wines that still have no overseas price go first; in-stock before sold out.
              (w.vivino_price_usd IS NOT NULL AND UPPER(COALESCE(w.vivino_market_country, '')) NOT IN ('', 'KR')) ASC,
              has_in_stock DESC,
              (SELECT MAX(o2.landed_krw) FROM offers o2 WHERE o2.wine_id = w.id AND o2.in_stock = 1) DESC,
              w.id
            """,
            (recent_cutoff, estimate_retry_before),
        ).fetchall()
        vrows = conn.execute(
            "SELECT vivino_wine_id, vintage_year, vivino_vintage_id FROM vivino_wine_vintages"
        ).fetchall()

    vintages_by_wid: dict[int, dict[int, int]] = {}
    for vr in vrows:
        vintages_by_wid.setdefault(int(vr["vivino_wine_id"]), {})[int(vr["vintage_year"])] = int(
            vr["vivino_vintage_id"]
        )

    primary_vids: list[int] = []
    neighbor_vids: list[int] = []
    wine_ctx: dict[int, tuple[Any, list[int], int | None]] = {}

    for r in targets:
        wid = int(r["vivino_wine_id"])
        target_yr = None if (r["is_nv"] or not r["vintage"]) else int(r["vintage"])
        wid_map = vintages_by_wid.get(wid, {})
        vids: list[int] = []
        own_vid = r["vivino_vintage_id"] or wid_map.get(target_yr or 0)
        if own_vid:
            vids.append(int(own_vid))
            primary_vids.append(int(own_vid))

        cand_neighbors: list[tuple[int, int]] = []
        for yr, vid in wid_map.items():
            if own_vid and int(vid) == int(own_vid):
                continue
            if target_yr is None or target_yr >= 2016:
                if yr == 0 or yr >= 2015:
                    cand_neighbors.append((abs((target_yr or 2020) - (yr or 2020)), int(vid)))
            elif yr > 0 and abs(yr - target_yr) <= 8:
                cand_neighbors.append((abs(target_yr - yr), int(vid)))
        if not cand_neighbors:
            for yr, vid in wid_map.items():
                if not own_vid or int(vid) != int(own_vid):
                    cand_neighbors.append((abs((target_yr or 2020) - (yr or 2020)), int(vid)))

        cand_neighbors.sort(key=lambda x: x[0])
        for _, nvid in cand_neighbors[:4]:
            vids.append(nvid)
            neighbor_vids.append(nvid)
        if vids:
            wine_ctx[int(r["id"])] = (r, vids, target_yr)

    if not wine_ctx:
        return {"batches": 0, "priced": 0, "upgraded": 0, "market": None}

    batch_size = max(1, VIVINO_PRICE_BATCH_SIZE)
    max_vids = max_batches * batch_size
    ordered_vids = list(dict.fromkeys([*primary_vids, *neighbor_vids]))[:max_vids]

    fetched_by_vid: dict[int, dict[str, Any]] = {}
    market_country: str | None = None
    batches_run = 0
    for i in range(0, len(ordered_vids), batch_size):
        if vivino_paused():
            break
        chunk = ordered_vids[i : i + batch_size]
        res_map, mc = await fetch_vivino_batch_prices(client, chunk, fx_rates)
        batches_run += 1
        if mc == "KR":
            market_country = "KR"
            break
        if mc:
            market_country = mc
        fetched_by_vid.update(res_map)

    if market_country == "KR" or not fetched_by_vid:
        return {"batches": batches_run, "priced": 0, "upgraded": 0, "market": market_country}

    usd_rate = float(fx_rates.get("USD", 1380.0))
    now_iso = _now_iso()
    priced = upgraded = 0
    mc_final = (market_country or "US").upper()

    with get_conn() as conn:
        for wine_id, (row, vids, target_yr) in wine_ctx.items():
            entries: list[tuple[int | None, float | None, float | None]] = []
            seen_years: set[int | None] = set()
            for vid in vids:
                info = fetched_by_vid.get(vid)
                if not info:
                    continue
                # Only cache a vintage_id -> year pair when Vivino returned that same
                # vintage object. A substituted neighbour row (different reported id)
                # must not poison the vintage cache.
                reported_id = info.get("reported_vintage_id")
                if info.get("year") is not None and (
                    reported_id is None or int(reported_id) == int(vid)
                ):
                    _upsert_vivino_vintages(conn, int(row["vivino_wine_id"]), {int(info["year"]): vid}, now_iso)
                entry_year = info.get("year")
                if entry_year in seen_years:
                    continue
                seen_years.add(entry_year)
                entries.append((entry_year, info.get("median_usd"), info.get("price_usd")))
            if not entries:
                continue
            usd, basis, conf, src = select_api_median_price(entries, target_yr)
            pure_usd = adjust_vivino_price_usd(usd, mc_final, row["country"])
            if not pure_usd:
                continue
            krw = int(round(pure_usd * usd_rate))
            was_overseas_priced = bool(row["vivino_price_usd"]) and (
                (row["vivino_market_country"] or "").upper() not in ("", "KR")
            )
            # A neighbour-vintage estimate must never replace a real overseas price
            # (an exact Vivino price, merchant price or the iDealwine AUCTION fallback).
            # Only an exact-vintage Vivino price may upgrade an existing benchmark.
            if was_overseas_priced and src not in ("vivino_api_median", "vivino_api_price"):
                continue
            conn.execute(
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
                """,
                (pure_usd, krw, mc_final, basis, krw, src, conf, now_iso, now_iso, wine_id),
            )
            if was_overseas_priced:
                upgraded += 1
            else:
                priced += 1

    return {"batches": batches_run, "priced": priced, "upgraded": upgraded, "market": mc_final}


async def run_vivino_two_stage_sync(
    *,
    harvest_store_limit: int = 80,
    wine_page_limit: int = 20,
    search_limit: int = 15,
    price_batches: int = 12,
) -> dict[str, Any]:
    """Two-stage Vivino sync:
    Stage 1a: Harvest embedded Vivino URLs from DirectWine (0 Vivino hits) + propagate/link IDs.
    Step 1c-early: First slice of /search/wines ID discovery BEFORE any /api/prices call, so a
      403 pause during price batches can never wipe out the run's ID matching.
    Stage 2a: Batch /api/prices for wines that already have cached vintage IDs.
    Stage 1b: Expand unmapped vivino_wine_ids via /w/{wine_id} + batch /api/prices.
    Step 1c: Remaining polite single-threaded /search/wines discovery + batch /api/prices.
    """
    if _enrich_lock.locked() or _pipeline_lock.locked():
        return {"status": "busy"}

    async with _enrich_lock:
        fx_rates = get_cached_fx_rates()
        usd_rate = float(fx_rates.get("USD", 1380.0))
        now_iso = _now_iso()

        # Step 1a: Local URL -> ID backfill + free DirectWine harvest + sibling propagation + link cache
        with get_conn() as conn:
            for wr in conn.execute(
                "SELECT id, vivino_url FROM wines WHERE vivino_wine_id IS NULL AND vivino_url IS NOT NULL"
            ).fetchall():
                wid = extract_vivino_wine_id(wr["vivino_url"])
                if wid:
                    conn.execute("UPDATE wines SET vivino_wine_id = ? WHERE id = ?", (wid, wr["id"]))
            harvest_cands = []
            if harvest_store_limit > 0:
                harvest_cands = conn.execute(
                    """
                    SELECT w.id AS wine_id, o.url
                    FROM wines w
                    JOIN offers o ON o.id = (
                        SELECT o2.id FROM offers o2
                        WHERE o2.wine_id = w.id AND o2.store_code = 'directwine' AND o2.in_stock = 1
                        ORDER BY o2.landed_krw DESC LIMIT 1
                    )
                    WHERE w.vivino_wine_id IS NULL AND w.vivino_url IS NULL
                    ORDER BY o.landed_krw DESC
                    LIMIT ?
                    """,
                    (harvest_store_limit,),
                ).fetchall()

        harvested = 0
        async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
            if harvest_cands:
                sem = asyncio.Semaphore(4)

                async def _harvest_one(row: Any):
                    async with sem:
                        return int(row["wine_id"]), await extract_store_page_metadata(
                            client, "directwine", row["url"]
                        )

                h_results = await asyncio.gather(*(_harvest_one(r) for r in harvest_cands), return_exceptions=True)
                with get_conn() as conn:
                    for hr in h_results:
                        if isinstance(hr, Exception):
                            continue
                        w_id, ed = hr
                        if ed.vivino_wine_id or ed.vivino_url or ed.vivino_rating or ed.rp_score or ed.js_score:
                            conn.execute(
                                """
                                UPDATE wines SET
                                    vivino_url = COALESCE(vivino_url, ?),
                                    vivino_wine_id = COALESCE(vivino_wine_id, ?),
                                    vivino_rating = COALESCE(vivino_rating, ?),
                                    rp_score = COALESCE(rp_score, ?),
                                    js_score = COALESCE(js_score, ?),
                                    ws_critic_score = COALESCE(ws_critic_score, ?),
                                    we_score = COALESCE(we_score, ?),
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    ed.vivino_url,
                                    ed.vivino_wine_id,
                                    ed.vivino_rating,
                                    ed.rp_score,
                                    ed.js_score,
                                    ed.ws_critic_score,
                                    ed.we_score,
                                    now_iso,
                                    w_id,
                                ),
                            )
                            if ed.vivino_wine_id:
                                harvested += 1

            with get_conn() as conn:
                propagated = _propagate_vivino_wine_ids(conn)
                linked = _link_missing_vintage_ids(conn)

            # Step 1c helper: /search/wines ID discovery (also saves the search result's
            # wine_id/vintage_ids even when no price is returned). Defined here so it can run
            # BEFORE the /api/prices batches as well: a 403 pause during price calls must not
            # throw away the run's whole ID-matching budget (see "early ID discovery" below).
            searched_groups: set[str] = set()

            async def _discover_ids_by_search(max_queries: int) -> tuple[int, int, int]:
                if max_queries <= 0 or vivino_paused():
                    return 0, 0, 0
                with get_conn() as conn:
                    cand_rows = conn.execute(
                        """
                        SELECT w.id, w.english_name, w.korean_name, w.canonical_name,
                               w.vintage, w.is_nv, w.country, w.producer, o.landed_krw
                        FROM wines w
                        JOIN offers o ON o.id = (
                            SELECT o2.id FROM offers o2 WHERE o2.wine_id = w.id AND o2.in_stock = 1
                            ORDER BY o2.landed_krw DESC LIMIT 1
                        )
                        WHERE w.vivino_wine_id IS NULL
                          AND (w.vivino_price_usd IS NULL OR UPPER(COALESCE(w.vivino_market_country, '')) = 'KR')
                        ORDER BY o.landed_krw DESC
                        LIMIT 400
                        """
                    ).fetchall()
                query_groups: dict[str, list[Any]] = {}
                for r in cand_rows:
                    raw_en = with_producer(r["english_name"] or r["canonical_name"] or "", r["producer"])
                    cq_key = _vivino_group_key(raw_en)
                    if not cq_key or cq_key in searched_groups:
                        continue
                    query_groups.setdefault(cq_key, []).append((r, raw_en))

                s_run = s_matched = s_priced = 0
                for cq, siblings in list(query_groups.items())[:max_queries]:
                    if vivino_paused():
                        break
                    searched_groups.add(cq)
                    lead_row, lead_en = siblings[0]
                    s_run += 1
                    vdata, vquote = await fetch_vivino_enrichment(
                        client,
                        lead_en,
                        None if lead_row["is_nv"] else lead_row["vintage"],
                        lead_row["country"],
                        fx_rates,
                        producer=lead_row["producer"],
                    )
                    if not vdata.vivino_wine_id:
                        continue
                    s_matched += 1
                    v_map = dict(vdata.vivino_vintages or {})
                    if vdata.vivino_vintage_id:
                        v_map.setdefault(int(lead_row["vintage"] or 0), int(vdata.vivino_vintage_id))
                    with get_conn() as conn:
                        _upsert_vivino_vintages(conn, int(vdata.vivino_wine_id), v_map, _now_iso())
                        for s_row, s_en in siblings:
                            if not is_cuvee_compatible(lead_en, s_en):
                                continue
                            yr_k = 0 if (s_row["is_nv"] or not s_row["vintage"]) else int(s_row["vintage"])
                            vid_for_sib = v_map.get(yr_k)
                            conn.execute(
                                """
                                UPDATE wines SET
                                    vivino_wine_id = COALESCE(vivino_wine_id, ?),
                                    vivino_vintage_id = COALESCE(vivino_vintage_id, ?),
                                    vivino_url = COALESCE(vivino_url, ?),
                                    vivino_rating = COALESCE(vivino_rating, ?),
                                    vivino_ratings_count = COALESCE(vivino_ratings_count, ?),
                                    producer = COALESCE(producer, ?),
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    vdata.vivino_wine_id,
                                    vid_for_sib,
                                    vdata.vivino_url,
                                    vdata.vivino_rating,
                                    vdata.vivino_ratings_count,
                                    vdata.producer,
                                    _now_iso(),
                                    s_row["id"],
                                ),
                            )
                        # Also apply returned lead search price if overseas (Stage 2c will upgrade to official median)
                        if vdata.vivino_price_usd and (vdata.vivino_market_country or "").upper() not in ("", "KR"):
                            pure_usd = adjust_vivino_price_usd(
                                vdata.vivino_price_usd, vdata.vivino_market_country, lead_row["country"]
                            )
                            if pure_usd:
                                krw = int(round(pure_usd * usd_rate))
                                vdata.fair_price_krw = krw
                                vdata.fair_price_source = vquote.source_code if vquote else "vivino_overseas_median"
                                vdata.fair_price_confidence = vquote.confidence if vquote else None
                                vdata.quotes = [vquote] if vquote else []
                                apply_enrichment(conn, int(lead_row["id"]), vdata, usd_rate)
                                s_priced += 1
                return s_run, s_matched, s_priced

            # Step 1c-early: guarantee a slice of ID-only discovery BEFORE /api/prices.
            # Vivino's WAF often lets ~20 requests through and then refuses with 403, which
            # pauses the source for the rest of the run. Running price batches first meant
            # the pause almost always hit before /search/wines ever ran (searches_run: 0 in
            # the 06:25Z and 09:23Z runs), so the 9,000+ ID-less wines never got an ID.
            # Giving ID discovery its first third (at least 1 query) keeps ID matching
            # progressing even when the price phase is refused later.
            total_priced = 0
            total_upgraded = 0
            searches_run = 0
            search_matched = 0
            early_search_budget = 0
            if search_limit > 0 and not vivino_paused():
                early_search_budget = min(int(search_limit), max(1, int(search_limit) // 3))
                sr, sm, sp = await _discover_ids_by_search(early_search_budget)
                searches_run += sr
                search_matched += sm
                total_priced += sp

            # Stage 2a: Price wines that already have cached vintage_ids
            batches_left = max(0, int(price_batches))
            b1 = await _run_vivino_price_batches(client, fx_rates, batches_left)
            batches_left -= b1["batches"]
            total_priced += b1["priced"]
            total_upgraded += b1["upgraded"]

            # Step 1b: Expand unmapped vivino_wine_id -> vintage_ids via /w/{wine_id}
            wine_pages_fetched = 0
            attempted_wids: set[int] = set()
            if wine_page_limit > 0 and not vivino_paused():
                with get_conn() as conn:
                    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
                    wid_rows = conn.execute(
                        """
                        SELECT w.vivino_wine_id,
                               COUNT(*) AS need_cnt,
                               MAX(o.landed_krw) AS max_krw
                        FROM wines w
                        JOIN offers o ON o.wine_id = w.id
                        WHERE w.vivino_wine_id IS NOT NULL
                          AND (o.in_stock = 1 OR o.last_seen_at >= ?)
                          AND w.vivino_vintage_id IS NULL
                          AND (
                              w.vivino_price_usd IS NULL
                              OR UPPER(COALESCE(w.vivino_market_country, '')) = 'KR'
                              OR COALESCE(w.fair_price_source, '') != 'vivino_api_median'
                          )
                          AND (SELECT COUNT(*) FROM vivino_wine_vintages vv WHERE vv.vivino_wine_id = w.vivino_wine_id) < 2
                        GROUP BY w.vivino_wine_id
                        ORDER BY MAX(CASE WHEN o.in_stock = 1 THEN 1 ELSE 0 END) DESC, need_cnt DESC, max_krw DESC
                        LIMIT ?
                        """,
                        (recent_cutoff, wine_page_limit),
                    ).fetchall()
                for wr in wid_rows:
                    if vivino_paused():
                        break
                    wid = int(wr["vivino_wine_id"])
                    if wid in attempted_wids:
                        continue
                    attempted_wids.add(wid)
                    page_data = await fetch_vivino_wine_vintages(client, wid)
                    if not page_data:
                        continue
                    wine_pages_fetched += 1
                    with get_conn() as conn:
                        _upsert_vivino_vintages(conn, wid, page_data.get("vintages"), _now_iso())
                        conn.execute(
                            """
                            UPDATE wines SET
                                vivino_url = COALESCE(vivino_url, ?),
                                vivino_rating = COALESCE(vivino_rating, ?),
                                vivino_ratings_count = COALESCE(vivino_ratings_count, ?),
                                producer = COALESCE(producer, ?),
                                updated_at = ?
                            WHERE vivino_wine_id = ?
                            """,
                            (
                                page_data.get("vivino_url"),
                                page_data.get("vivino_rating"),
                                page_data.get("vivino_ratings_count"),
                                page_data.get("producer"),
                                _now_iso(),
                                wid,
                            ),
                        )
                        linked += _link_missing_vintage_ids(conn)

            # Stage 2b: Batch price newly expanded vintage_ids
            if batches_left > 0 and wine_pages_fetched > 0 and not vivino_paused():
                b2 = await _run_vivino_price_batches(client, fx_rates, batches_left)
                batches_left -= b2["batches"]
                total_priced += b2["priced"]
                total_upgraded += b2["upgraded"]

            # Step 1c: Remaining /search/wines discovery for still unmatched wines
            remaining_searches = max(0, int(search_limit) - early_search_budget)
            if remaining_searches > 0 and not vivino_paused():
                sr, sm, sp = await _discover_ids_by_search(remaining_searches)
                searches_run += sr
                search_matched += sm
                total_priced += sp

            # Stage 2c: Batch price/upgrade any vintages discovered in Step 1c
            if batches_left > 0 and search_matched > 0 and not vivino_paused():
                b3 = await _run_vivino_price_batches(client, fx_rates, batches_left)
                batches_left -= b3["batches"]
                total_priced += b3["priced"]
                total_upgraded += b3["upgraded"]

        rescore_all_offers(fx_rates=fx_rates, record_snapshot=False)
        return {
            "status": "paused" if vivino_paused() else "ok",
            "harvested_directwine": harvested,
            "propagated_ids": propagated,
            "linked_vintages": linked,
            "wine_pages_fetched": wine_pages_fetched,
            "searches_run": searches_run,
            "search_matched": search_matched,
            "price_batches_used": int(price_batches) - batches_left,
            "priced": total_priced,
            "upgraded_to_api_median": total_upgraded,
            "vivino_stats": dict(VIVINO_STATS),
            "paused": vivino_paused(),
            **enrichment_backlog_counts(),
        }


def enrichment_backlog_counts() -> dict[str, int]:
    """How many in-stock wines still wait for an overseas price (for the status panel)."""
    now_iso = _now_iso()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN w.enriched_at IS NULL THEN 1 ELSE 0 END) AS never,
              SUM(CASE WHEN w.enriched_at IS NOT NULL AND w.vivino_price_usd IS NULL AND w.fair_price_krw IS NULL
                        AND w.ws_price_krw IS NULL AND w.ws_price_usd IS NULL THEN 1 ELSE 0 END) AS no_price,
              SUM(CASE WHEN (w.enriched_at IS NULL OR (w.vivino_price_usd IS NULL AND w.fair_price_krw IS NULL
                        AND w.ws_price_krw IS NULL AND w.ws_price_usd IS NULL))
                        AND (w.enrich_next_at IS NULL OR w.enrich_next_at <= ?) THEN 1 ELSE 0 END) AS due,
              COUNT(*) AS total
            FROM wines w
            WHERE EXISTS (SELECT 1 FROM offers o WHERE o.wine_id = w.id AND o.in_stock = 1)
            """,
            (now_iso,),
        ).fetchone()
    return {k: int(row[k] or 0) for k in ("never", "no_price", "due", "total")}


async def run_enrichment_backlog(limit: int | None = None) -> dict[str, Any]:
    """Look up overseas prices for wines that still lack one, a batch at a time.

    Runs every few minutes from the scheduler (and on demand), so a newly listed wine gets
    its Vivino price within minutes instead of waiting for the next daily collection.
    Never-enriched wines come first, then those whose retry time has come.
    """
    if _enrich_lock.locked() or _pipeline_lock.locked():
        return {"status": "busy"}
    async with _enrich_lock:
        batch = ENRICH_BATCH_SIZE if limit is None else limit
        now_iso = _now_iso()
        with get_conn() as conn:
            rows = conn.execute(
                """
                SELECT w.id AS wine_id, w.english_name, w.korean_name, w.vintage, w.country, w.producer,
                       o.store_code, o.url
                FROM wines w
                JOIN offers o ON o.id = (
                    SELECT o2.id FROM offers o2 WHERE o2.wine_id = w.id AND o2.in_stock = 1
                    ORDER BY o2.buy_score DESC LIMIT 1
                )
                WHERE (w.enriched_at IS NULL
                       OR (w.vivino_price_usd IS NULL AND w.fair_price_krw IS NULL
                           AND w.ws_price_krw IS NULL AND w.ws_price_usd IS NULL))
                  AND (w.enrich_next_at IS NULL OR w.enrich_next_at <= ?)
                ORDER BY (w.enriched_at IS NOT NULL), w.enrich_attempts, o.landed_krw DESC
                LIMIT ?
                """,
                (now_iso, batch),
            ).fetchall()
        cands = [
            EnrichCandidate(
                wine_id=r["wine_id"],
                store_code=r["store_code"],
                url=r["url"],
                english_name=r["english_name"] or r["korean_name"] or "",
                vintage=r["vintage"],
                country=r["country"],
                korean_name=r["korean_name"],
                producer=r["producer"],
            )
            for r in rows
        ]
        if not cands:
            return {"status": "idle", "processed": 0, "found": 0, **enrichment_backlog_counts()}
        fx_rates = get_cached_fx_rates()
        found = await _enrich_batch(cands, fx_rates)
        with get_conn() as conn:
            resolve_catalogue_producers(conn)
        rescore_all_offers(fx_rates=fx_rates, record_snapshot=False)
        return {"status": "ok", "processed": len(cands), "found": found, **enrichment_backlog_counts()}


def _interleave_by_store(candidates: list[EnrichCandidate]) -> list[EnrichCandidate]:
    buckets: dict[str, list[EnrichCandidate]] = {}
    for c in candidates:
        buckets.setdefault(c.store_code, []).append(c)
    out: list[EnrichCandidate] = []
    while any(buckets.values()):
        for key in list(buckets.keys()):
            if buckets[key]:
                out.append(buckets[key].pop(0))
    return out


GEO_SCHEMA_VERSION = "4"  # 4: split Japan regions & scrub legacy Wine21 domestic_price_krw


def _delete_orphan_wines() -> int:
    """Remove wine rows no offer points to any more (e.g. after a wine key change)."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM wines WHERE id NOT IN (SELECT DISTINCT wine_id FROM offers)"
        )
        return cur.rowcount or 0


PRICE_SCHEMA_VERSION = "3"  # 3: pure Vivino official market median (x1.0) + 2-stage ID cache


def ensure_price_schema() -> int:
    """Queue wines priced by an older overseas-price method for a fresh Vivino lookup.

    The background backlog then recomputes them at its normal pace; until then the old
    benchmark stays in place.
    """
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'price_schema_version'").fetchone()
        if row and row["value"] == PRICE_SCHEMA_VERSION:
            return 0
        cur = conn.execute(
            """
            UPDATE wines SET enriched_at = NULL, enrich_attempts = 0, enrich_next_at = NULL
            WHERE vivino_price_usd IS NOT NULL
            """
        )
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES ('price_schema_version', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (PRICE_SCHEMA_VERSION,),
        )
        return cur.rowcount


def ensure_geo_backfill() -> int:
    """Re-map every stored wine onto the canonical geography taxonomy once per schema version."""
    ensure_price_schema()
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'geo_schema_version'").fetchone()
    if row and row["value"] == GEO_SCHEMA_VERSION:
        return 0
    updated = backfill_wine_metadata_and_vintages()
    with get_conn() as conn:
        # Older versions stored the Dotori average directly in domestic_street_krw
        conn.execute(
            """
            UPDATE wines SET dotori_price_avg_krw = domestic_street_krw
            WHERE dotori_price_avg_krw IS NULL AND dotori_wine_id IS NOT NULL AND domestic_street_krw IS NOT NULL
            """
        )
        # Wine21 importer prices (domestic_price_krw) are no longer used for comparison
        conn.execute("UPDATE wines SET domestic_price_krw = NULL WHERE domestic_price_krw IS NOT NULL")
        for (wid,) in conn.execute("SELECT id FROM wines").fetchall():
            recompute_domestic_reference(conn, wid)
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES ('geo_schema_version', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (GEO_SCHEMA_VERSION,),
        )
    return updated


def backfill_wine_metadata_and_vintages() -> int:
    """Re-derive canonical country/region/sub-region, grapes, style and vintage chart for stored wines.

    Store titles are the primary source; previously stored values (which may be raw
    Dotori/Wine21/Vivino strings from older versions) are mapped onto the taxonomy and
    only used to refine a consistent, deeper level.
    """
    now_iso = _now_iso()
    updated = 0
    with get_conn() as conn:
        wines = conn.execute(
            """
            SELECT w.id, w.canonical_name, w.english_name, w.korean_name, w.producer,
                   w.vintage, w.is_nv, w.wine_type, w.region, w.sub_region, w.country,
                   w.grapes, w.aroma_tags_json,
                   (SELECT o.raw_title FROM offers o WHERE o.wine_id = w.id ORDER BY o.last_seen_at DESC LIMIT 1) AS raw_title,
                   (SELECT o.store_code FROM offers o WHERE o.wine_id = w.id ORDER BY o.last_seen_at DESC LIMIT 1) AS store_code
            FROM wines w
            """
        ).fetchall()

        for w in wines:
            title_src = w["raw_title"] or w["canonical_name"] or w["english_name"] or ""
            # The stored producer may be a store/importer label from older versions: it is
            # only kept when the title confirms it (normalize_wine validates the vendor).
            norm = normalize_wine(title_src, vendor=w["producer"], store_code=w["store_code"])
            # Older versions used the store vendor (often an importer such as "Millesimes")
            # as the English name of Korean-titled wines: re-derive it when that happened.
            fix_english = bool(
                w["producer"]
                and w["english_name"]
                and norm.producer != w["producer"]
                and w["english_name"].startswith(w["producer"])
            )
            geo = merge_geo(
                GeoMatch(norm.country, norm.region, norm.sub_region),
                geo_from_stored(w["country"], w["region"], w["sub_region"]),
            )
            wine_type = w["wine_type"] if w["wine_type"] != "Unknown" else norm.wine_type
            grapes = w["grapes"] or norm.grapes
            aroma_json = w["aroma_tags_json"] or (
                json.dumps(norm.aroma_tags, ensure_ascii=False) if norm.aroma_tags else None
            )

            v_assess = evaluate_vintage(
                vintage=w["vintage"],
                is_nv=bool(w["is_nv"]),
                country=geo.country,
                region=geo.region,
                sub_region=geo.sub_region,
                wine_type=wine_type,
            )

            conn.execute(
                """
                UPDATE wines SET
                    wine_type = ?,
                    region = ?,
                    sub_region = ?,
                    country = ?,
                    grapes = ?,
                    aroma_tags_json = ?,
                    style_sweetness = COALESCE(style_sweetness, ?),
                    style_acidity = COALESCE(style_acidity, ?),
                    style_body = COALESCE(style_body, ?),
                    style_tannin = COALESCE(style_tannin, ?),
                    vintage_score = ?,
                    vintage_grade = ?,
                    vintage_note = ?,
                    drink_window = ?,
                    producer = ?,
                    english_name = CASE WHEN ? THEN ? ELSE english_name END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    wine_type,
                    geo.region,
                    geo.sub_region,
                    geo.country,
                    grapes,
                    aroma_json,
                    norm.style_sweetness,
                    norm.style_acidity,
                    norm.style_body,
                    norm.style_tannin,
                    v_assess.score,
                    v_assess.grade,
                    v_assess.note,
                    v_assess.drink_window,
                    norm.producer,
                    1 if fix_english else 0,
                    norm.english_name,
                    now_iso,
                    w["id"],
                ),
            )
            updated += 1
        resolve_catalogue_producers(conn)
    return updated


def resolve_catalogue_producers(conn: Any) -> dict[str, int]:
    """Fill missing producers and places using the whole catalogue.

    1. Producers shared by several titles ("Peter Michael ...", "도멘 고비 ...") or a
       leading "Domaine X" name (``infer_producers``).
    2. Producer -> place: the curated producer table, else the place most other wines of
       the same producer already have (only when they agree).
    """
    rows = conn.execute(
        """
        SELECT w.id, w.producer, w.country, w.region, w.sub_region, w.canonical_name,
               w.vintage, w.is_nv, w.wine_type,
               (SELECT o.raw_title FROM offers o WHERE o.wine_id = w.id ORDER BY o.last_seen_at DESC LIMIT 1) AS raw_title
        FROM wines w
        """
    ).fetchall()
    titles = {
        r["id"]: PROMO_BRACKET_RE.sub("", html.unescape(r["raw_title"] or r["canonical_name"] or "")).strip()
        for r in rows
    }
    inferred = infer_producers(titles)
    producers: dict[int, str | None] = {}
    filled_producer = 0
    for r in rows:
        prod = r["producer"]
        if not prod and r["id"] in inferred:
            prod = inferred[r["id"]]
            conn.execute("UPDATE wines SET producer = ? WHERE id = ?", (prod, r["id"]))
            filled_producer += 1
        producers[r["id"]] = prod

    # Votes: producer key -> list of known places
    votes: dict[str, list[tuple[str, str | None]]] = {}
    for r in rows:
        key = same_producer_key(producers[r["id"]])
        if key and r["country"]:
            votes.setdefault(key, []).append((r["country"], r["region"]))

    filled_geo = 0
    for r in rows:
        if r["country"] and r["region"]:
            continue
        prod = producers[r["id"]]
        if not prod:
            continue
        current = GeoMatch(r["country"], r["region"], r["sub_region"])
        hit = match_producer(prod)
        cand = hit.geo if hit and hit.geo.depth else GeoMatch()
        if cand.region == "Burgundy" or current.depth >= 2:
            cand = GeoMatch(cand.country, cand.region)  # no guessed village (see normalizer)
        if not cand.depth:
            vs = votes.get(same_producer_key(prod) or "", [])
            if len(vs) >= 2:
                countries = Counter(c for c, _ in vs)
                top_c, n_c = countries.most_common(1)[0]
                if n_c / len(vs) >= 0.75:
                    regions = Counter(rg for c, rg in vs if c == top_c and rg)
                    top_r = None
                    if regions:
                        rg, n_r = regions.most_common(1)[0]
                        if n_r / n_c >= 0.75:
                            top_r = rg
                    cand = GeoMatch(top_c, top_r)
        new = merge_geo(current, cand)
        if new != current and new.depth > current.depth:
            va = evaluate_vintage(
                vintage=r["vintage"],
                is_nv=bool(r["is_nv"]),
                country=new.country,
                region=new.region,
                sub_region=new.sub_region,
                wine_type=r["wine_type"],
            )
            conn.execute(
                """UPDATE wines SET country = ?, region = ?, sub_region = ?,
                       vintage_score = ?, vintage_grade = ?, vintage_note = ?, drink_window = ?
                   WHERE id = ?""",
                (new.country, new.region, new.sub_region, va.score, va.grade, va.note, va.drink_window, r["id"]),
            )
            filled_geo += 1
    return {"producers": filled_producer, "geo": filled_geo}


def rescore_all_offers(
    *, fx_rates: dict[str, float] | None = None, record_snapshot: bool = False
) -> int:
    """Recompute landed KRW, pure overseas benchmark, domestic savings, vintage chart & Buy Scores."""
    rates = fx_rates or get_cached_fx_rates()
    usd_rate = float(rates.get("USD", 1380.0))
    today = _today_kst()
    now_iso = _now_iso()

    with get_conn() as conn:
        # Group offers of the same bottle across stores. Stores word one wine differently, so
        # besides the wine id an order-insensitive name key is used (see peer_match_key).
        wine_rows = conn.execute(
            "SELECT id, english_name, canonical_name, vintage, volume_ml, region, sub_region, country FROM wines"
        ).fetchall()
        group_of: dict[int, Any] = {}  # wine id -> same-bottle group (vintage included)
        family_of: dict[int, Any] = {}  # wine id -> same cuvée, any vintage
        vintage_of: dict[int, int | None] = {}
        for w in wine_rows:
            key = peer_match_key(
                w["english_name"] or w["canonical_name"],
                w["vintage"],
                w["volume_ml"],
                " ".join(x for x in (w["region"], w["sub_region"], w["country"]) if x),
            )
            group_of[w["id"]] = key if key else ("wine", w["id"])
            if key:
                family_of[w["id"]] = (key[0], key[1], key[3])
                vintage_of[w["id"]] = key[2]

        # Store-comparison prices: in stock, or sold out but seen in the last PEER_RECENT_DAYS
        recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=PEER_RECENT_DAYS)).isoformat()
        peer_rows = conn.execute(
            """
            SELECT wine_id, store_code, landed_krw, in_stock
            FROM offers
            WHERE landed_krw > 0 AND (in_stock = 1 OR last_seen_at >= ?)
            ORDER BY landed_krw ASC
            """,
            (recent_cutoff,),
        ).fetchall()
        prices_by_wine: dict[Any, list[int]] = {}  # in-stock prices per bottle group (best-price bonus)
        # family -> vintage -> store -> cheapest price
        family_prices: dict[Any, dict[int | None, dict[str, int]]] = {}
        for pr in peer_rows:
            wid = pr["wine_id"]
            if pr["in_stock"]:
                g = group_of.get(wid, ("wine", wid))
                prices_by_wine.setdefault(g, []).append(int(pr["landed_krw"]))
            fam = family_of.get(wid)
            if fam:
                by_v = family_prices.setdefault(fam, {}).setdefault(vintage_of.get(wid), {})
                by_v.setdefault(pr["store_code"], int(pr["landed_krw"]))

        rows = conn.execute(
            """
            SELECT
                o.id AS offer_id, o.store_code, o.wine_id, o.currency, o.list_price_fx,
                o.discount_pct, o.in_stock, o.is_label_damaged, o.pricing_mode,
                w.volume_ml, w.is_nv, w.vintage, w.country, w.region, w.sub_region, w.wine_type,
                w.vintage_score, w.vintage_grade,
                w.vivino_rating, w.vivino_ratings_count,
                w.vivino_price_usd, w.vivino_price_krw, w.vivino_market_country,
                w.ws_price_usd, w.ws_price_krw, w.ws_score, w.ws_source,
                w.fair_price_krw, w.fair_price_source, w.fair_price_confidence,
                w.domestic_street_krw,
                w.rp_score, w.js_score, w.ws_critic_score, w.we_score
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            """
        ).fetchall()

        updated = 0
        for r in rows:
            cfg = STORES.get(r["store_code"])
            landed = calculate_landed_cost(
                price_fx=float(r["list_price_fx"]),
                currency=r["currency"],
                fx_rates=rates,
                bottles=1,
                volume_ml_per_bottle=int(r["volume_ml"] or 750),
                intl_shipping_fx=cfg.intl_shipping_per_bottle_fx if cfg else 0.0,
                domestic_shipping_krw=cfg.domestic_shipping_krw if cfg else 0,
                pricing_mode=r["pricing_mode"] or (cfg.pricing_mode if cfg else "ddp"),
                fta_eligible=cfg.fta_eligible if cfg else True,
                card_fee_rate=DEFAULT_CARD_FEE_RATE,
            )

            benchmark_krw: int | None = None
            benchmark_source: str | None = None
            benchmark_conf: str | None = None
            group = group_of.get(r["wine_id"], ("wine", r["wine_id"]))
            peer_prices = prices_by_wine.get(group, [])

            # Overseas ex-tax benchmark priority: manual Wine-Searcher → pure overseas
            # Vivino median (rejecting KR domestic prices) → legacy fair_price_krw fallback.
            # Prices from the tracked KR stores themselves are NOT used as a benchmark.
            if r["ws_price_krw"] and int(r["ws_price_krw"]) > 0:
                benchmark_krw = int(r["ws_price_krw"])
                benchmark_source = r["ws_source"] or "manual_ws"
            elif r["ws_price_usd"] and float(r["ws_price_usd"]) > 0:
                benchmark_krw = int(round(float(r["ws_price_usd"]) * usd_rate))
                benchmark_source = r["ws_source"] or "manual_ws"
            elif r["vivino_price_usd"] and float(r["vivino_price_usd"]) > 0:
                adj_usd = adjust_vivino_price_usd(
                    float(r["vivino_price_usd"]), r["vivino_market_country"], r["country"]
                )
                if adj_usd:
                    benchmark_krw = int(round(adj_usd * usd_rate))
                    src = r["fair_price_source"] or "vivino_overseas_median"
                    benchmark_source = (
                        "vivino_overseas_median" if src == "vivino_adjusted" else src
                    )
                    benchmark_conf = r["fair_price_confidence"]
                    if benchmark_source == "idealwine_eu":
                        # Auction estimate (hammer + premium + VAT), not a retail benchmark:
                        # always low confidence so the price score is pulled toward neutral.
                        benchmark_conf = "low"
            elif (
                r["fair_price_krw"]
                and int(r["fair_price_krw"]) > 0
                and (r["vivino_market_country"] or "").upper() != "KR"
            ):
                benchmark_krw = int(r["fair_price_krw"])
                src = r["fair_price_source"] or "vivino_overseas_median"
                benchmark_source = (
                    "vivino_overseas_median" if src == "vivino_adjusted" else src
                )
                benchmark_conf = r["fair_price_confidence"]
                if benchmark_source == "idealwine_eu":
                    benchmark_conf = "low"

            vol = int(r["volume_ml"] or 750)
            if benchmark_krw and vol != 750:
                benchmark_krw = int(round(benchmark_krw * (vol / 750.0)))

            # Domestic comparison price: hand-entered reports or Dotori average (never Wine21 MSRP)
            domestic_ref_krw = (
                int(r["domestic_street_krw"])
                if r["domestic_street_krw"] and int(r["domestic_street_krw"]) > 0
                else None
            )

            # Ensure vintage assessment is populated even if wine was inserted earlier
            v_score = r["vintage_score"]
            v_grade = r["vintage_grade"]
            if v_score is None and not v_grade:
                va = evaluate_vintage(
                    vintage=r["vintage"],
                    is_nv=bool(r["is_nv"]),
                    country=r["country"],
                    region=r["region"],
                    sub_region=r["sub_region"],
                    wine_type=r["wine_type"],
                )
                v_score = va.score
                v_grade = va.grade

            is_best = bool(len(peer_prices) > 1 and landed.total_landed_krw <= peer_prices[0])

            # Cheapest OTHER store selling the same wine (only scored when there is no overseas
            # price): the same vintage first, else the nearest vintage within PEER_VINTAGE_SPAN.
            peer_krw: int | None = None
            peer_store: str | None = None
            peer_vintage: int | None = None
            peer_exact = True
            fam = family_of.get(r["wine_id"])
            if fam:
                my_v = vintage_of.get(r["wine_id"])
                candidates: list[tuple[int, int, str, int | None]] = []  # (distance, price, store, vintage)
                for v, stores in family_prices.get(fam, {}).items():
                    if v == my_v:
                        dist = 0
                    elif v is not None and my_v is not None and abs(v - my_v) <= PEER_VINTAGE_SPAN:
                        dist = abs(v - my_v)
                    else:
                        continue
                    for s, p in stores.items():
                        if s != r["store_code"]:
                            candidates.append((dist, p, s, v))
                if candidates:
                    dist, peer_krw, peer_code, peer_vintage = min(candidates)
                    peer_exact = dist == 0
                    peer_cfg = STORES.get(peer_code)
                    peer_store = peer_cfg.name if peer_cfg else peer_code

            ev = evaluate_offer(
                landed_krw=landed.total_landed_krw,
                benchmark_krw=benchmark_krw,
                domestic_krw=domestic_ref_krw,
                vivino_rating=r["vivino_rating"],
                vivino_ratings_count=r["vivino_ratings_count"],
                vintage_score=v_score,
                vintage_grade=v_grade,
                is_nv=bool(r["is_nv"]),
                rp_score=r["rp_score"],
                js_score=r["js_score"],
                ws_critic_score=r["ws_critic_score"],
                we_score=r["we_score"],
                ws_score=r["ws_score"],
                discount_pct=float(r["discount_pct"] or 0.0),
                is_best_store_price=is_best,
                is_label_damaged=bool(r["is_label_damaged"]),
                in_stock=bool(r["in_stock"]),
                benchmark_confidence=benchmark_conf,
                peer_krw=peer_krw,
                peer_store=peer_store,
                peer_vintage=None if peer_exact else peer_vintage,
            )

            conn.execute(
                """
                UPDATE offers SET
                    landed_krw = ?,
                    product_krw = ?,
                    tax_krw = ?,
                    shipping_krw = ?,
                    card_fee_krw = ?,
                    tax_breakdown_json = ?,
                    benchmark_krw = ?,
                    benchmark_source = ?,
                    ws_ratio = ?,
                    savings_vs_import_krw = ?,
                    savings_vs_domestic_krw = ?,
                    buy_score = ?,
                    buy_grade = ?,
                    score_breakdown_json = ?,
                    recommendation_reason = ?
                WHERE id = ?
                """,
                (
                    landed.total_landed_krw,
                    landed.product_krw,
                    landed.total_tax_krw,
                    landed.intl_shipping_krw + landed.domestic_shipping_krw,
                    landed.card_fee_krw,
                    json.dumps(landed.to_dict(), ensure_ascii=False),
                    benchmark_krw,
                    benchmark_source,
                    ev.ws_ratio,
                    ev.savings_vs_import_krw,
                    ev.savings_vs_domestic_krw,
                    ev.buy_score,
                    ev.buy_grade,
                    json.dumps(ev.to_dict(), ensure_ascii=False),
                    ev.reason,
                    r["offer_id"],
                ),
            )

            if record_snapshot:
                conn.execute(
                    """
                    INSERT INTO price_snapshots (
                        offer_id, snapshot_date, list_price_fx, landed_krw, in_stock, buy_score, captured_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(offer_id, snapshot_date) DO UPDATE SET
                        list_price_fx = excluded.list_price_fx,
                        landed_krw = excluded.landed_krw,
                        in_stock = excluded.in_stock,
                        buy_score = excluded.buy_score,
                        captured_at = excluded.captured_at
                    """,
                    (
                        r["offer_id"],
                        today,
                        float(r["list_price_fx"]),
                        landed.total_landed_krw,
                        int(r["in_stock"]),
                        ev.buy_score,
                        now_iso,
                    ),
                )
            updated += 1
        return updated
