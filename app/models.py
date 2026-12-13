"""Pydantic request and response models for WineRadar API."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field


class TaxCalculationRequest(BaseModel):
    price_fx: float = Field(..., gt=0, description="병당 또는 전체 상품 외화 가격")
    currency: str = Field(default="EUR", description="통화 코드 (EUR, USD, JPY, HKD, GBP, KRW)")
    bottles: int = Field(default=1, ge=1, le=24, description="구매 병 수")
    volume_ml_per_bottle: int = Field(default=750, ge=187, le=6000, description="병당 용량(ml)")
    intl_shipping_fx: float = Field(default=25.0, ge=0, description="국제 배송비 (외화, 총액)")
    domestic_shipping_krw: int = Field(default=0, ge=0, description="국내 추가 택배비 (원)")
    pricing_mode: str = Field(default="ex_tax", description="ex_tax(일반 해외직구) | ddp(관부가세·배송비 포함 직구대행)")
    fta_eligible: bool = Field(default=True, description="FTA 원산지 증명 적용 여부 (EU/미국 등 관세 0%)")
    card_fee_rate: float = Field(default=0.01, ge=0, le=0.05, description="해외결제 카드 수수료율")
    winesearcher_usd: float | None = Field(default=None, gt=0, description="와인서처 평균가 (USD, 선택)")
    vivino_rating: float | None = Field(default=None, ge=1.0, le=5.0, description="비비노 평점 (선택)")


class BenchmarkUpdateRequest(BaseModel):
    ws_price_usd: float | None = Field(default=None, gt=0, description="와인서처 글로벌 평균가 (USD, 세전)")
    ws_price_krw: int | None = Field(default=None, gt=0, description="와인서처 평균가 (KRW 직접 입력 시)")
    domestic_price_krw: int | None = Field(default=None, gt=0, description="직접 입력 국내 실구매가 (KRW, 와인21 제외)")
    vivino_rating: float | None = Field(default=None, ge=1.0, le=5.0)
    vivino_ratings_count: int | None = Field(default=None, ge=0)
    rp_score: int | None = Field(default=None, ge=50, le=100)
    js_score: int | None = Field(default=None, ge=50, le=100)
    ws_critic_score: int | None = Field(default=None, ge=50, le=100)


class DomesticPriceReportRequest(BaseModel):
    channel_name: str = Field(..., min_length=1, max_length=60, description="국내 구매처 (예: 코스트코, 와인앤모어, 바틀벙커, 도토리/어쏨 참고)")
    price_krw: int = Field(..., ge=5000, le=50_000_000, description="국내 실구매가 (원)")
    vintage: int | None = Field(default=None, ge=1950, le=2026)
    note: str | None = Field(default=None, max_length=200)
    purchased_at: str | None = Field(default=None, max_length=30)


class AlertSettingsUpdateRequest(BaseModel):
    enabled: bool | None = None
    notify_price_drop: bool | None = None
    notify_instant_drop: bool | None = None
    notify_restock: bool | None = None
    notify_target_hit: bool | None = None
    min_drop_pct: float | None = Field(default=None, ge=0.5, le=50.0)
    min_drop_krw: int | None = Field(default=None, ge=1000, le=500_000)
    min_new_drop_score: float | None = Field(default=None, ge=40.0, le=95.0)
    instant_stores: list[str] | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    discord_webhook_url: str | None = None


class CollectRequest(BaseModel):
    stores: list[str] | None = Field(default=None, description="수집할 스토어 코드 목록 (미지정 시 전체)")
    max_items_per_store: int | None = Field(default=None, ge=0, le=5000)
    enrich_limit: int | None = Field(default=None, ge=0, le=500)


class WishlistToggleRequest(BaseModel):
    target_krw: int | None = Field(default=None, gt=0)
    memo: str | None = Field(default=None, max_length=300)


class TaxBreakdownResponse(BaseModel):
    pricing_mode: str
    currency: str
    fx_rate_krw: float
    bottles: int
    total_volume_ml: int
    product_krw: int
    intl_shipping_krw: int
    domestic_shipping_krw: int
    cif_krw: int
    cif_usd: float
    is_small_duty_exempt: bool
    fta_applied: bool
    customs_duty_krw: int
    liquor_tax_krw: int
    education_tax_krw: int
    vat_krw: int
    total_tax_krw: int
    card_fee_krw: int
    total_landed_krw: int
    per_bottle_landed_krw: int
    effective_tax_rate_pct: float
    explanation: str
    evaluation: dict[str, Any] | None = None
