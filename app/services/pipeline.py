"""Daily collection, normalization, free enrichment, vintage scoring, alerts, and snapshotting pipeline."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
import json
import logging
from typing import Any

import httpx

from app.collectors import get_collector
from app.config import (
    DEFAULT_CARD_FEE_RATE,
    MAX_ENRICH_PER_RUN,
    MAX_ITEMS_PER_STORE,
    STORES,
    USER_AGENT,
)
from app.database import get_conn, init_db
from app.services.alerts import detect_and_record_alerts, dispatch_external_notifications
from app.services.enrichment import enrich_wine_record
from app.services.fx import get_cached_fx_rates, refresh_fx_rates
from app.services.normalizer import normalize_wine
from app.services.recommender import evaluate_offer
from app.services.tax_calculator import calculate_landed_cost
from app.services.vintage_chart import evaluate_vintage

logger = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))

_pipeline_lock = asyncio.Lock()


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
            SELECT store_code, external_id, landed_krw, in_stock
            FROM offers
            WHERE store_code IN ({placeholders})
            """,
            store_codes,
        ).fetchall()
    return {
        (r["store_code"], r["external_id"]): {
            "landed_krw": int(r["landed_krw"]),
            "in_stock": bool(r["in_stock"]),
        }
        for r in rows
    }


async def run_collection_pipeline(
    *,
    store_codes: list[str] | None = None,
    max_items_per_store: int | None = None,
    enrich_limit: int | None = None,
    trigger_type: str = "manual",
) -> dict[str, Any]:
    """Execute end-to-end daily collection across selected wine direct-import sites."""
    if _pipeline_lock.locked():
        return {"status": "already_running", "message": "이미 수집 작업이 진행 중입니다."}

    async with _pipeline_lock:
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
                    for raw in res:
                        norm = normalize_wine(
                            raw.raw_title,
                            vendor=raw.vendor,
                            raw_type=raw.raw_type,
                            body_text=raw.body_text,
                            tags=raw.tags,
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
                            "SELECT id, enriched_at, fair_price_krw, domestic_price_krw FROM wines WHERE wine_key = ?",
                            (norm.wine_key,),
                        ).fetchone()

                        if existing_wine:
                            wine_id = existing_wine["id"]
                            conn.execute(
                                """
                                UPDATE wines SET
                                    english_name = COALESCE(NULLIF(english_name, ''), ?),
                                    korean_name = COALESCE(korean_name, ?),
                                    producer = COALESCE(producer, ?),
                                    wine_type = CASE WHEN wine_type = 'Unknown' THEN ? ELSE wine_type END,
                                    region = COALESCE(region, ?),
                                    sub_region = COALESCE(sub_region, ?),
                                    country = COALESCE(country, ?),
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
                                    now_iso,
                                    wine_id,
                                ),
                            )
                            needs_enrich = (
                                existing_wine["enriched_at"] is None
                                or existing_wine["fair_price_krw"] is None
                            )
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
                                (
                                    wine_id,
                                    code,
                                    raw.url,
                                    norm.english_name,
                                    norm.vintage,
                                    norm.country,
                                    norm.korean_name,
                                )
                            )

                        count += 1
                        total_collected += 1
                    per_store_counts[code] = count

            ordered_candidates = _interleave_by_store(enrich_candidates)[:max_enrich]
            enriched_count = 0

            if ordered_candidates:
                async with httpx.AsyncClient(
                    follow_redirects=True,
                    headers={"User-Agent": USER_AGENT},
                ) as client:
                    sem = asyncio.Semaphore(2)

                    async def _worker(cand: tuple[int, str, str, str, int | None, str | None, str | None]):
                        wid, scode, ourl, ename, vint, ctry, kname = cand
                        async with sem:
                            data = await enrich_wine_record(
                                client,
                                store_code=scode,
                                offer_url=ourl,
                                english_name=ename,
                                vintage=vint,
                                fx_rates=fx_rates,
                                country_hint=ctry,
                                korean_name=kname,
                            )
                            return wid, data

                    enriched_results = await asyncio.gather(
                        *(_worker(c) for c in ordered_candidates),
                        return_exceptions=True,
                    )

                with get_conn() as conn:
                    for res in enriched_results:
                        if isinstance(res, Exception):
                            continue
                        wid, edata = res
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
                        now_e = _now_iso()
                        conn.execute(
                            """
                            UPDATE wines SET
                                vivino_rating = COALESCE(?, vivino_rating),
                                vivino_ratings_count = COALESCE(?, vivino_ratings_count),
                                vivino_url = COALESCE(?, vivino_url),
                                vivino_price_usd = COALESCE(?, vivino_price_usd),
                                vivino_price_krw = COALESCE(?, vivino_price_krw),
                                vivino_market_country = COALESCE(?, vivino_market_country),
                                vivino_price_basis = COALESCE(?, vivino_price_basis),
                                fair_price_krw = COALESCE(?, fair_price_krw),
                                fair_price_source = COALESCE(?, fair_price_source),
                                fair_price_confidence = COALESCE(?, fair_price_confidence),
                                benchmark_sources_json = COALESCE(?, benchmark_sources_json),
                                domestic_street_krw = COALESCE(?, domestic_street_krw),
                                domestic_price_min_krw = COALESCE(?, domestic_price_min_krw),
                                domestic_price_max_krw = COALESCE(?, domestic_price_max_krw),
                                domestic_price_count = COALESCE(?, domestic_price_count),
                                dotori_wine_id = COALESCE(?, dotori_wine_id),
                                domestic_price_source = COALESCE(?, domestic_price_source),
                                domestic_price_url = COALESCE(?, domestic_price_url),
                                domestic_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE domestic_updated_at END,
                                rp_score = COALESCE(?, rp_score),
                                js_score = COALESCE(?, js_score),
                                ws_critic_score = COALESCE(?, ws_critic_score),
                                we_score = COALESCE(?, we_score),
                                region = COALESCE(region, ?),
                                sub_region = COALESCE(?, sub_region),
                                country = COALESCE(country, ?),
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
                                edata.vivino_rating,
                                edata.vivino_ratings_count,
                                edata.vivino_url,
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
                                edata.domestic_price_source,
                                edata.domestic_price_url,
                                edata.domestic_price_avg_krw,
                                now_e,
                                edata.rp_score,
                                edata.js_score,
                                edata.ws_critic_score,
                                edata.we_score,
                                edata.region,
                                edata.sub_region,
                                edata.country,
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
                                wid,
                            ),
                        )
                        if edata.dotori_sightings:
                            conn.execute(
                                "DELETE FROM domestic_price_reports WHERE wine_id = ? AND note LIKE '[도토리]%'",
                                (wid,),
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
                                        wid,
                                        ch_lbl,
                                        sg.price_krw,
                                        int(sg.vintage) if sg.vintage.isdigit() else None,
                                        note_lbl,
                                        sg.purchase_date,
                                        now_e,
                                    ),
                                )
                        if edata.vivino_rating or edata.fair_price_krw or edata.domestic_price_avg_krw:
                            enriched_count += 1

            rescore_all_offers(fx_rates=fx_rates, record_snapshot=True)

            # Detect & dispatch price-drop / instant-drop / restock / target-hit alerts
            new_alerts = detect_and_record_alerts(previous_state)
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


def _interleave_by_store(
    candidates: list[tuple[int, str, str, str, int | None, str | None, str | None]]
) -> list[tuple[int, str, str, str, int | None, str | None, str | None]]:
    buckets: dict[str, list[tuple[int, str, str, str, int | None, str | None, str | None]]] = {}
    for c in candidates:
        buckets.setdefault(c[1], []).append(c)
    out: list[tuple[int, str, str, str, int | None, str | None, str | None]] = []
    while any(buckets.values()):
        for key in list(buckets.keys()):
            if buckets[key]:
                out.append(buckets[key].pop(0))
    return out


def backfill_wine_metadata_and_vintages() -> int:
    """Populate sub_region, grapes, aromas, style profile, and vintage chart score for existing DB wines."""
    now_iso = _now_iso()
    updated = 0
    with get_conn() as conn:
        wines = conn.execute(
            """
            SELECT id, canonical_name, english_name, korean_name, producer,
                   vintage, is_nv, wine_type, region, sub_region, country,
                   grapes, tasting_notes, aroma_tags_json,
                   style_sweetness, style_acidity, style_body, style_tannin,
                   vintage_score
            FROM wines
            """
        ).fetchall()

        for w in wines:
            title_src = f"{w['canonical_name'] or ''} {w['english_name'] or ''}".strip()
            norm = normalize_wine(title_src, vendor=w["producer"])
            region = w["region"] or norm.region
            sub_region = w["sub_region"] or norm.sub_region
            country = w["country"] or norm.country
            wine_type = w["wine_type"] if w["wine_type"] != "Unknown" else norm.wine_type
            grapes = w["grapes"] or norm.grapes
            aroma_json = w["aroma_tags_json"] or (
                json.dumps(norm.aroma_tags, ensure_ascii=False) if norm.aroma_tags else None
            )

            v_assess = evaluate_vintage(
                vintage=w["vintage"],
                is_nv=bool(w["is_nv"]),
                country=country,
                region=region,
                sub_region=sub_region,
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
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    wine_type,
                    region,
                    sub_region,
                    country,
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
                    now_iso,
                    w["id"],
                ),
            )
            updated += 1
    return updated


def rescore_all_offers(
    *, fx_rates: dict[str, float] | None = None, record_snapshot: bool = False
) -> int:
    """Recompute landed KRW, pure overseas benchmark, domestic savings, vintage chart & Buy Scores."""
    rates = fx_rates or get_cached_fx_rates()
    usd_rate = float(rates.get("USD", 1380.0))
    today = _today_kst()
    now_iso = _now_iso()

    with get_conn() as conn:
        peer_rows = conn.execute(
            """
            SELECT wine_id, landed_krw
            FROM offers
            WHERE in_stock = 1
            ORDER BY wine_id, landed_krw ASC
            """
        ).fetchall()
        prices_by_wine: dict[int, list[int]] = {}
        for pr in peer_rows:
            prices_by_wine.setdefault(pr["wine_id"], []).append(int(pr["landed_krw"]))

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
                w.domestic_price_krw, w.domestic_street_krw,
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
            peer_prices = prices_by_wine.get(r["wine_id"], [])

            if r["ws_price_krw"] and int(r["ws_price_krw"]) > 0:
                benchmark_krw = int(r["ws_price_krw"])
                benchmark_source = r["ws_source"] or "manual_ws"
            elif r["ws_price_usd"] and float(r["ws_price_usd"]) > 0:
                benchmark_krw = int(round(float(r["ws_price_usd"]) * usd_rate))
                benchmark_source = r["ws_source"] or "manual_ws"
            elif r["vivino_price_usd"] and float(r["vivino_price_usd"]) > 0:
                benchmark_krw = int(round(float(r["vivino_price_usd"]) * usd_rate))
                benchmark_source = "vivino_global"
            elif r["fair_price_krw"] and int(r["fair_price_krw"]) > 0:
                benchmark_krw = int(r["fair_price_krw"])
                benchmark_source = r["fair_price_source"] or "vivino_global"
            elif len(peer_prices) >= 2:
                med_landed = peer_prices[len(peer_prices) // 2]
                benchmark_krw = int(round(med_landed / 1.45))
                benchmark_source = "kr_stores_consensus"

            vol = int(r["volume_ml"] or 750)
            if benchmark_krw and vol != 750 and benchmark_source != "kr_stores_consensus":
                benchmark_krw = int(round(benchmark_krw * (vol / 750.0)))

            # Prefer domestic street price (user-reported or estimated shop price), else domestic MSRP
            domestic_ref_krw = (
                int(r["domestic_street_krw"])
                if r["domestic_street_krw"] and int(r["domestic_street_krw"]) > 0
                else (int(r["domestic_price_krw"]) if r["domestic_price_krw"] else None)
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
