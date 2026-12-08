"""Real-Time Wine Alert Engine (Price Drops, Instant Group-Buy Drops, Restocks, Target Hits).

Monitors collection diffs and dispatches optional 100% free push notifications
to Telegram Bot API and/or Discord Webhooks while recording every alert in SQLite.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from typing import Any

import httpx

from app.config import STORES
from app.database import get_conn

logger = logging.getLogger(__name__)

# Stores where new uploads / group-buys sell out fast and deserve instant drop alerts
INSTANT_BUY_STORES = {"townwine", "directwine", "gooddealwine"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_alert_settings() -> dict[str, Any]:
    """Load persisted alert settings (merged with environment variable defaults)."""
    defaults = {
        "enabled": True,
        "notify_price_drop": True,
        "notify_instant_drop": True,
        "notify_restock": True,
        "notify_target_hit": True,
        "min_drop_pct": 3.0,
        "min_drop_krw": 10000,
        "min_new_drop_score": 68.0,
        "instant_stores": sorted(INSTANT_BUY_STORES),
        "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", ""),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", ""),
        "discord_webhook_url": os.getenv("DISCORD_WEBHOOK_URL", ""),
    }
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM alert_settings WHERE id = 1").fetchone()
        if not row:
            return defaults
        d = dict(row)
        stores_raw = d.get("instant_stores_json")
        try:
            instant_stores = json.loads(stores_raw) if stores_raw else defaults["instant_stores"]
        except Exception:
            instant_stores = defaults["instant_stores"]

        return {
            "enabled": bool(d.get("enabled", 1)),
            "notify_price_drop": bool(d.get("notify_price_drop", 1)),
            "notify_instant_drop": bool(d.get("notify_instant_drop", 1)),
            "notify_restock": bool(d.get("notify_restock", 1)),
            "notify_target_hit": bool(d.get("notify_target_hit", 1)),
            "min_drop_pct": float(d.get("min_drop_pct") or 3.0),
            "min_drop_krw": int(d.get("min_drop_krw") or 10000),
            "min_new_drop_score": float(d.get("min_new_drop_score") or 68.0),
            "instant_stores": instant_stores,
            "telegram_bot_token": d.get("telegram_bot_token") or defaults["telegram_bot_token"],
            "telegram_chat_id": d.get("telegram_chat_id") or defaults["telegram_chat_id"],
            "discord_webhook_url": d.get("discord_webhook_url") or defaults["discord_webhook_url"],
        }


SECRET_FIELDS = ("telegram_bot_token", "discord_webhook_url")
MASK_CHAR = "•"


def mask_secret(value: str | None) -> str:
    """Show only the last 4 characters of a secret (bot token / webhook URL)."""
    v = str(value or "")
    if not v:
        return ""
    tail = v[-4:] if len(v) > 8 else ""
    return MASK_CHAR * 8 + tail


def masked_alert_settings() -> dict[str, Any]:
    s = get_alert_settings()
    out = dict(s)
    out["telegram_configured"] = bool(s.get("telegram_bot_token") and s.get("telegram_chat_id"))
    out["discord_configured"] = bool(s.get("discord_webhook_url"))
    for f in SECRET_FIELDS:
        out[f] = mask_secret(s.get(f))
    return out


def save_alert_settings(updates: dict[str, Any]) -> dict[str, Any]:
    current = get_alert_settings()
    clean = {k: v for k, v in updates.items() if v is not None}
    # A masked value echoed back by the UI means "unchanged"
    for f in SECRET_FIELDS:
        if isinstance(clean.get(f), str) and MASK_CHAR in clean[f]:
            clean.pop(f)
    merged = {**current, **clean}
    now_iso = _now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO alert_settings (
                id, enabled, notify_price_drop, notify_instant_drop, notify_restock,
                notify_target_hit, min_drop_pct, min_drop_krw, min_new_drop_score,
                instant_stores_json, telegram_bot_token, telegram_chat_id,
                discord_webhook_url, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                enabled = excluded.enabled,
                notify_price_drop = excluded.notify_price_drop,
                notify_instant_drop = excluded.notify_instant_drop,
                notify_restock = excluded.notify_restock,
                notify_target_hit = excluded.notify_target_hit,
                min_drop_pct = excluded.min_drop_pct,
                min_drop_krw = excluded.min_drop_krw,
                min_new_drop_score = excluded.min_new_drop_score,
                instant_stores_json = excluded.instant_stores_json,
                telegram_bot_token = excluded.telegram_bot_token,
                telegram_chat_id = excluded.telegram_chat_id,
                discord_webhook_url = excluded.discord_webhook_url,
                updated_at = excluded.updated_at
            """,
            (
                1 if merged["enabled"] else 0,
                1 if merged["notify_price_drop"] else 0,
                1 if merged["notify_instant_drop"] else 0,
                1 if merged["notify_restock"] else 0,
                1 if merged["notify_target_hit"] else 0,
                float(merged["min_drop_pct"]),
                int(merged["min_drop_krw"]),
                float(merged["min_new_drop_score"]),
                json.dumps(merged["instant_stores"], ensure_ascii=False),
                str(merged["telegram_bot_token"] or ""),
                str(merged["telegram_chat_id"] or ""),
                str(merged["discord_webhook_url"] or ""),
                now_iso,
            ),
        )
    return masked_alert_settings()


def detect_and_record_alerts(
    previous_state: dict[tuple[str, str], dict[str, Any]],
    store_codes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Compare current DB offers against pre-collection state and record new alerts.

    Only offers of ``store_codes`` (the stores collected in this run) are examined, so a
    quick scan of three stores never reports the other stores' listings as "new".
    A store with no previous snapshot at all (first collection) produces no "new" alerts.
    Price drops are judged on the store's own listed price, so exchange-rate drift alone
    never triggers a price-drop alert.
    """
    settings = get_alert_settings()
    if not settings["enabled"]:
        return []

    instant_stores = set(settings.get("instant_stores") or INSTANT_BUY_STORES)
    min_drop_pct = float(settings["min_drop_pct"])
    min_drop_krw = int(settings["min_drop_krw"])
    min_new_score = float(settings["min_new_drop_score"])

    now_iso = _now_iso()
    created_alerts: list[dict[str, Any]] = []

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                o.id AS offer_id, o.store_code, o.external_id, o.raw_title, o.url,
                o.landed_krw, o.in_stock, o.is_group_buy, o.is_flash_sale,
                o.list_price_fx, o.currency,
                o.buy_score, o.buy_grade, o.benchmark_krw, o.ws_ratio,
                w.canonical_name, w.vintage, w.vintage_score,
                wl.target_krw AS wishlist_target_krw
            FROM offers o
            JOIN wines w ON w.id = o.wine_id
            LEFT JOIN wishlist wl ON wl.offer_id = o.id
            WHERE o.in_stock = 1
            """
        ).fetchall()
        scope = set(store_codes) if store_codes is not None else None
        stores_with_history = {k[0] for k in previous_state}

        for r in rows:
            if scope is not None and r["store_code"] not in scope:
                continue
            key = (r["store_code"], r["external_id"])
            prev = previous_state.get(key)
            store_cfg = STORES.get(r["store_code"])
            store_name = store_cfg.name if store_cfg else r["store_code"]
            wine_label = r["canonical_name"] or r["raw_title"]
            cur_krw = int(r["landed_krw"])

            # 1. Brand-new upload / Instant-buy drop (e.g. TownWine group buy opening)
            if prev is None and r["store_code"] in stores_with_history:
                is_instant = (
                    r["store_code"] in instant_stores
                    or bool(r["is_group_buy"])
                    or bool(r["is_flash_sale"])
                    or float(r["buy_score"] or 0) >= min_new_score
                )
                if settings["notify_instant_drop"] and is_instant:
                    badge = "⚡ 공구/즉시구매 신규 오픈" if r["store_code"] == "townwine" or r["is_group_buy"] else "🆕 신규 특가 입고"
                    created_alerts.append(
                        {
                            "offer_id": r["offer_id"],
                            "store_code": r["store_code"],
                            "alert_type": "instant_drop",
                            "severity": "urgent" if r["store_code"] == "townwine" or r["buy_grade"] == "S" else "high",
                            "title": f"[{store_name}] {badge}: {wine_label}",
                            "message": f"실구매가 {cur_krw:,}원 · {r['buy_grade']}등급 ({r['buy_score']:.1f}점)",
                            "old_price_krw": None,
                            "new_price_krw": cur_krw,
                            "price_diff_krw": None,
                            "price_diff_pct": None,
                            "url": r["url"],
                        }
                    )
                continue

            if prev is None:
                continue

            prev_krw = int(prev.get("landed_krw") or 0)
            prev_stock = bool(prev.get("in_stock"))

            # 2. Restock alert (sold out -> back in stock)
            if settings["notify_restock"] and not prev_stock:
                if r["store_code"] in instant_stores or float(r["buy_score"] or 0) >= 60.0 or r["wishlist_target_krw"]:
                    created_alerts.append(
                        {
                            "offer_id": r["offer_id"],
                            "store_code": r["store_code"],
                            "alert_type": "restock",
                            "severity": "high",
                            "title": f"[{store_name}] 🔄 품절 재입고: {wine_label}",
                            "message": f"재입고 실구매가 {cur_krw:,}원 · {r['buy_grade']}등급 ({r['buy_score']:.1f}점)",
                            "old_price_krw": prev_krw or None,
                            "new_price_krw": cur_krw,
                            "price_diff_krw": (cur_krw - prev_krw) if prev_krw else None,
                            "price_diff_pct": None,
                            "url": r["url"],
                        }
                    )

            # 3. Price drop alert — based on the store's listed price (not FX-converted KRW)
            prev_fx = prev.get("list_price_fx")
            cur_fx = float(r["list_price_fx"]) if r["list_price_fx"] is not None else None
            same_currency = prev.get("currency") in (None, r["currency"])
            if prev_fx and cur_fx and same_currency:
                listed_drop_pct = (prev_fx - cur_fx) / prev_fx * 100.0 if cur_fx < prev_fx else 0.0
            else:
                listed_drop_pct = (prev_krw - cur_krw) / prev_krw * 100.0 if prev_krw > cur_krw > 0 else 0.0
            if settings["notify_price_drop"] and prev_krw > 0 and listed_drop_pct > 0:
                pct = round(listed_drop_pct, 1)
                diff = int(round(prev_krw * listed_drop_pct / 100.0))
                if pct >= min_drop_pct or diff >= min_drop_krw:
                    created_alerts.append(
                        {
                            "offer_id": r["offer_id"],
                            "store_code": r["store_code"],
                            "alert_type": "price_drop",
                            "severity": "urgent" if pct >= 10.0 else "high",
                            "title": f"[{store_name}] 📉 가격 인하 (-{pct:.1f}%): {wine_label}",
                            "message": f"{prev_krw:,}원 → {cur_krw:,}원 (-{diff:,}원 인하 · {r['buy_grade']}등급)",
                            "old_price_krw": prev_krw,
                            "new_price_krw": cur_krw,
                            "price_diff_krw": -diff,
                            "price_diff_pct": -pct,
                            "url": r["url"],
                        }
                    )

            # 4. Wishlist target price hit
            target_krw = r["wishlist_target_krw"]
            if settings["notify_target_hit"] and target_krw and cur_krw <= int(target_krw):
                # Only trigger if wasn't already <= target_krw before, or just restocked
                if not prev_stock or prev_krw > int(target_krw):
                    created_alerts.append(
                        {
                            "offer_id": r["offer_id"],
                            "store_code": r["store_code"],
                            "alert_type": "target_hit",
                            "severity": "urgent",
                            "title": f"🎯 관심와인 목표가 도달: {wine_label}",
                            "message": f"[{store_name}] 목표가 {int(target_krw):,}원 이하 달성 → 현재 {cur_krw:,}원",
                            "old_price_krw": int(target_krw),
                            "new_price_krw": cur_krw,
                            "price_diff_krw": cur_krw - int(target_krw),
                            "price_diff_pct": None,
                            "url": r["url"],
                        }
                    )

        # Persist created alerts (cap to 80 per run to prevent flood on massive catalog changes)
        for al in created_alerts[:80]:
            cur = conn.execute(
                """
                INSERT INTO alerts (
                    offer_id, store_code, alert_type, severity, title, message,
                    old_price_krw, new_price_krw, price_diff_krw, price_diff_pct,
                    is_read, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    al["offer_id"],
                    al["store_code"],
                    al["alert_type"],
                    al["severity"],
                    al["title"],
                    al["message"],
                    al["old_price_krw"],
                    al["new_price_krw"],
                    al["price_diff_krw"],
                    al["price_diff_pct"],
                    now_iso,
                ),
            )
            al["id"] = int(cur.lastrowid)
            al["created_at"] = now_iso

    return created_alerts[:80]


async def dispatch_external_notifications(alerts: list[dict[str, Any]]) -> dict[str, Any]:
    """Send urgent/high alerts to configured free Telegram Bot and/or Discord Webhook."""
    if not alerts:
        return {"telegram": "skipped", "discord": "skipped"}

    settings = get_alert_settings()
    result = {"telegram": "not_configured", "discord": "not_configured"}

    top_alerts = alerts[:10]
    lines = ["🍷 WineRadar 실시간 직구 알림"]
    for al in top_alerts:
        lines.append(f"• {al['title']}\n  {al['message']}")
        if al.get("url"):
            lines.append(f"  🔗 {al['url']}")
    if len(alerts) > len(top_alerts):
        lines.append(f"...외 {len(alerts) - len(top_alerts)}건의 추가 알림")
    body_text = "\n".join(lines)

    async with httpx.AsyncClient(timeout=10.0) as client:
        tg_token = (settings.get("telegram_bot_token") or "").strip()
        tg_chat = (settings.get("telegram_chat_id") or "").strip()
        if tg_token and tg_chat:
            try:
                r = await client.post(
                    f"https://api.telegram.org/bot{tg_token}/sendMessage",
                    json={
                        "chat_id": tg_chat,
                        "text": body_text[:4000],
                        "disable_web_page_preview": True,
                    },
                )
                result["telegram"] = "sent" if r.status_code == 200 else f"http_{r.status_code}"
            except Exception as exc:
                logger.warning("Telegram push failed: %s", exc)
                result["telegram"] = f"error: {exc}"

        discord_url = (settings.get("discord_webhook_url") or "").strip()
        if discord_url:
            try:
                r = await client.post(
                    discord_url,
                    json={"content": body_text[:1950]},
                )
                result["discord"] = "sent" if r.status_code in (200, 204) else f"http_{r.status_code}"
            except Exception as exc:
                logger.warning("Discord push failed: %s", exc)
                result["discord"] = f"error: {exc}"

    return result
