"""Application configuration and store definitions for WineRadar."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", str(BASE_DIR / "data" / "wine_radar.db")))
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))

DAILY_COLLECT_HOUR = int(os.getenv("DAILY_COLLECT_HOUR", "8"))
DAILY_COLLECT_MINUTE = int(os.getenv("DAILY_COLLECT_MINUTE", "0"))
AUTO_SCHEDULE_ENABLED = os.getenv("AUTO_SCHEDULE_ENABLED", "true").lower() in ("1", "true", "yes")

MAX_ITEMS_PER_STORE = int(os.getenv("MAX_ITEMS_PER_STORE", "60"))
MAX_ENRICH_PER_RUN = int(os.getenv("MAX_ENRICH_PER_RUN", "40"))
DEFAULT_CARD_FEE_RATE = float(os.getenv("DEFAULT_CARD_FEE_RATE", "0.01"))
WINESEARCHER_API_KEY = os.getenv("WINESEARCHER_API_KEY", "").strip()

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class StoreConfig:
    code: str
    name: str
    base_url: str
    platform: str  # shopify | woocommerce
    origin_region: str  # JP | EU | HK_GLOBAL
    origin_label: str
    currency: str  # JPY | EUR | HKD | USD
    pricing_mode: str  # ddp | ex_tax
    domestic_shipping_krw: int = 0
    intl_shipping_per_bottle_fx: float = 0.0
    fta_eligible: bool = True
    notes: str = ""


STORES: dict[str, StoreConfig] = {
    "winezip": StoreConfig(
        code="winezip",
        name="와인집 (WineZip)",
        base_url="https://winezip.co.kr",
        platform="shopify",
        origin_region="JP",
        origin_label="일본 발송",
        currency="JPY",
        pricing_mode="ddp",
        domestic_shipping_krw=4000,
        intl_shipping_per_bottle_fx=0.0,
        fta_eligible=False,
        notes="관부가세·해외배송비 포함(DDP) 판매가 + 국내 택배비 4,000원",
    ),
    "wcellar": StoreConfig(
        code="wcellar",
        name="더블유셀러 (wcellar)",
        base_url="https://wcellar.kr",
        platform="woocommerce",
        origin_region="EU",
        origin_label="유럽(독일) 발송",
        currency="EUR",
        pricing_mode="ddp",
        domestic_shipping_krw=0,
        intl_shipping_per_bottle_fx=0.0,
        fta_eligible=True,
        notes="와인가 + 국제배송비 + 관세·주세·교육세·부가세 전액 포함(DDP)",
    ),
    "directwine": StoreConfig(
        code="directwine",
        name="다이렉트와인.샵",
        base_url="https://www.directwine.shop",
        platform="shopify",
        origin_region="EU",
        origin_label="유럽(독일) 발송",
        currency="EUR",
        pricing_mode="ddp",
        domestic_shipping_krw=0,
        intl_shipping_per_bottle_fx=0.0,
        fta_eligible=True,
        notes="관부가세·주세·교육세·배송비 포함(DDP) · 비비노/평론가 점수 제공",
    ),
    "townwine": StoreConfig(
        code="townwine",
        name="타운와인 (town.wine)",
        base_url="https://town.wine",
        platform="shopify",
        origin_region="HK_GLOBAL",
        origin_label="홍콩·글로벌 공구",
        currency="HKD",
        pricing_mode="ddp",
        domestic_shipping_krw=0,
        intl_shipping_per_bottle_fx=0.0,
        fta_eligible=True,
        notes="컬렉터 공동구매 견적가(HKD) · 미국/프랑스/홍콩 소싱",
    ),
    "xwine": StoreConfig(
        code="xwine",
        name="엑스와인 (xwine.club)",
        base_url="https://xwine.club",
        platform="shopify",
        origin_region="EU",
        origin_label="유럽 발송",
        currency="EUR",
        pricing_mode="ddp",
        domestic_shipping_krw=0,
        intl_shipping_per_bottle_fx=0.0,
        fta_eligible=True,
        notes="유럽 하이엔드 와인 직구대행(EUR)",
    ),
}
