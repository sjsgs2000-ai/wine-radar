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

MAX_ITEMS_PER_STORE = int(os.getenv("MAX_ITEMS_PER_STORE", "1000"))
MAX_ENRICH_PER_RUN = int(os.getenv("MAX_ENRICH_PER_RUN", "120"))
# Background overseas-price lookups (Vivino/Dotori) for wines that still have none
ENRICH_BATCH_SIZE = int(os.getenv("ENRICH_BATCH_SIZE", "60"))
ENRICH_INTERVAL_MINUTES = int(os.getenv("ENRICH_INTERVAL_MINUTES", "5"))
ENRICH_CONCURRENCY = int(os.getenv("ENRICH_CONCURRENCY", "3"))
DEFAULT_CARD_FEE_RATE = float(os.getenv("DEFAULT_CARD_FEE_RATE", "0.01"))

# Overseas Vivino prices collected outside Korea by the GitHub Actions job
# (.github/workflows/overseas-prices.yml). Empty = don't download.
OVERSEAS_PRICES_URL = os.getenv(
    "OVERSEAS_PRICES_URL",
    "https://raw.githubusercontent.com/sjsgs2000-ai/wine-radar/overseas-data/overseas_prices.json",
).strip()
OVERSEAS_SYNC_HOURS = int(os.getenv("OVERSEAS_SYNC_HOURS", "6"))
# Server-side only: skip Korean sites (도토리·와인21·데일리샷) during enrichment
# Vivino refuses quick bursts: seconds between two lookups, and how long to stop after a refusal
VIVINO_MIN_INTERVAL = float(os.getenv("VIVINO_MIN_INTERVAL", "3"))
VIVINO_PAUSE_MINUTES = int(os.getenv("VIVINO_PAUSE_MINUTES", "60"))
ENRICH_SKIP_DOMESTIC = os.getenv("ENRICH_SKIP_DOMESTIC", "").lower() in ("1", "true", "yes")
# Vivino CloudFront WAF refuses rapid bursts: pace requests single-threaded and stop on 403/429
VIVINO_MIN_INTERVAL = float(os.getenv("VIVINO_MIN_INTERVAL", "4.0"))
VIVINO_PAUSE_MINUTES = int(os.getenv("VIVINO_PAUSE_MINUTES", "60"))
VIVINO_PRICE_BATCH_SIZE = int(os.getenv("VIVINO_PRICE_BATCH_SIZE", "35"))
# A single 403/429 from Vivino's WAF is often a transient challenge for one request, not a
# reason to abort a whole run: back off and retry, and only pause the source after this many
# consecutive refusals.
VIVINO_REFUSAL_LIMIT = int(os.getenv("VIVINO_REFUSAL_LIMIT", "3"))
VIVINO_REFUSAL_COOLDOWN_SECONDS = float(os.getenv("VIVINO_REFUSAL_COOLDOWN_SECONDS", "20"))

# iDealwine EU auction price estimate fallback (auction results, NOT retail). Only used for
# high-value collector/old-vintage wines that have no Vivino price; never for the 10-20만원
# everyday target (see app/services/idealwine.py).
IDEALWINE_MIN_INTERVAL = float(os.getenv("IDEALWINE_MIN_INTERVAL", "2.0"))
IDEALWINE_PAUSE_MINUTES = int(os.getenv("IDEALWINE_PAUSE_MINUTES", "180"))
IDEALWINE_MIN_LANDED_KRW = int(os.getenv("IDEALWINE_MIN_LANDED_KRW", "500000"))

# EU retail shelf-price collector (Millesima FR / Tannico IT) for ordinary retail bottles:
# <= EU_RETAIL_MAX_LANDED_KRW landed (main target 10-20만원), only wines with NO overseas
# price yet. 403/429 pauses that shop immediately (see app/services/eu_retail.py).
EU_RETAIL_MIN_INTERVAL = float(os.getenv("EU_RETAIL_MIN_INTERVAL", "3.0"))
EU_RETAIL_PAUSE_MINUTES = int(os.getenv("EU_RETAIL_PAUSE_MINUTES", "180"))
EU_RETAIL_MAX_LANDED_KRW = int(os.getenv("EU_RETAIL_MAX_LANDED_KRW", "1000000"))

# Security: token required for state-changing API calls (unset = private network only)
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()
# Comma-separated list of extra origins allowed to call the API from a browser (default: none)
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class StoreConfig:
    code: str
    name: str
    base_url: str
    platform: str  # shopify | woocommerce | hiddenwine | cafe24 | imweb | purpler
    origin_region: str  # JP | EU | HK_GLOBAL
    origin_label: str
    currency: str  # JPY | EUR | HKD | USD | KRW
    pricing_mode: str  # ddp | ex_tax
    domestic_shipping_krw: int = 0
    intl_shipping_per_bottle_fx: float = 0.0
    fta_eligible: bool = True
    notes: str = ""
    categories: tuple[tuple[str, str], ...] = ()
    # True when the platform's vendor/producer field really names the producer.
    # Some stores put their own name, an importer or internal codes there instead.
    vendor_is_producer: bool = False


STORES: dict[str, StoreConfig] = {
    "winezip": StoreConfig(
        code="winezip",
        vendor_is_producer=True,
        name="와인집 (WineZip)",
        base_url="https://winezip.co.kr",
        platform="shopify",
        origin_region="JP",
        origin_label="일본 발송",
        currency="JPY",
        pricing_mode="ddp",
        domestic_shipping_krw=4000,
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
        notes="와인가 + 국제배송비 + 관세·주세·교육세·부가세 전액 포함(DDP)",
    ),
    "directwine": StoreConfig(
        code="directwine",
        vendor_is_producer=True,
        name="다이렉트와인.샵",
        base_url="https://www.directwine.shop",
        platform="shopify",
        origin_region="EU",
        origin_label="유럽(독일) 발송",
        currency="EUR",
        pricing_mode="ddp",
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
        notes="컬렉터 공동구매 견적가(HKD) · 미국/프랑스/홍콩 소싱",
    ),
    "xwine": StoreConfig(
        code="xwine",
        vendor_is_producer=True,
        name="엑스와인 (xwine.club)",
        base_url="https://xwine.club",
        platform="shopify",
        origin_region="EU",
        origin_label="유럽 발송",
        currency="EUR",
        pricing_mode="ddp",
        notes="유럽 하이엔드 와인 직구대행(EUR · DDP)",
    ),
    "gooddealwine": StoreConfig(
        code="gooddealwine",
        name="굿딜와인 (GoodDeal)",
        base_url="https://gooddealwine.store",
        platform="shopify",
        origin_region="EU",
        origin_label="영국·프랑스 발송",
        currency="KRW",
        pricing_mode="ddp",
        notes="관세·주세·교육세·부가세·배송비 전액 포함 원화 결제(DDP)",
    ),
    "selectwine": StoreConfig(
        code="selectwine",
        name="셀렉트와인 (SELECTWINE)",
        base_url="https://selectwine.kr",
        platform="shopify",
        origin_region="EU",
        origin_label="프랑스 발송",
        currency="EUR",
        pricing_mode="ddp",
        notes="프랑스 현지 직송 · 세금 및 국제 운송료 포함(DDP)",
    ),
    "hiddenwine": StoreConfig(
        code="hiddenwine",
        vendor_is_producer=True,
        name="히든와인 (Hiddenwine)",
        base_url="https://hiddenwine.co.kr",
        platform="hiddenwine",
        origin_region="HK_GLOBAL",
        origin_label="글로벌 직구",
        currency="USD",
        pricing_mode="ddp",
        notes="전 세계 프리미엄·희귀 와인 직구 이커머스(USD 결제)",
    ),
    "bibiwine": StoreConfig(
        code="bibiwine",
        name="비비와인 (Bibiwine)",
        base_url="https://bibiwine.kr",
        platform="cafe24",
        origin_region="EU",
        origin_label="유럽 발송",
        currency="KRW",
        pricing_mode="ddp",
        notes="배송료 및 통관 세금 전액 대납 포함(원화 DDP · 무료배송)",
        categories=(
            ("Red", "/category/%EB%A0%88%EB%93%9C%EC%99%80%EC%9D%B8/61/"),
            ("White", "/category/%ED%99%94%EC%9D%B4%ED%8A%B8%EC%99%80%EC%9D%B8/62/"),
            ("Sparkling", "/category/%EC%83%B4%ED%8E%98%EC%9D%B8/28/"),
            ("GroupBuy", "/category/%EA%B3%B5%EB%8F%99%EA%B5%AC%EB%A7%A4/64/"),
        ),
    ),
    "vinolution": StoreConfig(
        code="vinolution",
        name="비놀루션 (Vinolution)",
        base_url="https://vinolution.co.kr",
        platform="imweb",
        origin_region="EU",
        origin_label="프랑스(파리) 발송",
        currency="KRW",
        pricing_mode="ddp",
        notes="프랑스 현지 직송 · 배송비 및 세금 포함(원화 DDP, 한국 IP 권장)",
        categories=(
            ("Red", "/rouge"),
            ("White", "/88"),
            ("Sparkling", "/champagne"),
        ),
    ),
    "purpler": StoreConfig(
        code="purpler",
        vendor_is_producer=True,
        name="퍼플러 (Purpler)",
        base_url="https://www.purpler.co.kr",
        platform="purpler",
        origin_region="HK_GLOBAL",
        origin_label="글로벌 구매대행",
        currency="KRW",
        pricing_mode="ddp",
        notes="와인 구매대행 · 세금과 배송비 모두 포함된 원화가",
    ),
}