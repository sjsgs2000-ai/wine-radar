"""Korean self-consumption wine import customs tax and landed-cost calculator.

Implements exact Korea Customs Service (관세청) rules for wine (HS 2204):
1. DDP direct-import agencies (와인집, wcellar, 다이렉트와인샵 등):
   - Listed price already includes international shipping and Korean customs taxes.
   - Landed cost = converted KRW + card FX fee + any domestic courier fee (e.g. WineZip 4,000 KRW).
2. Ex-tax overseas direct import (일반 해외직구 / 배대지):
   - Taxable value (과세가격, CIF) = product KRW + international shipping KRW.
   - Small-value self-consumption exemption (소액면세):
     * Condition: product price <= USD 150 AND bottles == 1 AND total volume <= 1,000 ml (1L).
     * Result: Customs duty (관세) = 0, VAT (부가가치세) = 0; Liquor tax (주세 30%) + Education tax (교육세 10% of 주세) still apply (~33% of CIF).
   - General taxation (> USD 150 or > 1 bottle / > 1L):
     * Customs duty (관세): 0% if FTA origin certificate applied (EU, US, Chile, AU, UK, etc.), else 15%.
     * Liquor tax (주세): (CIF + Customs) * 30%.
     * Education tax (교육세): Liquor tax * 10%.
     * VAT (부가가치세): (CIF + Customs + Liquor + Education) * 10%.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any


WINE_CUSTOMS_DUTY_RATE = 0.15
WINE_LIQUOR_TAX_RATE = 0.30
WINE_EDUCATION_TAX_RATE = 0.10  # 10% of liquor tax (= 3% of base)
VAT_RATE = 0.10
SMALL_DUTY_EXEMPT_USD = 150.0
SMALL_DUTY_EXEMPT_MAX_ML = 1000


@dataclass
class LandedCostResult:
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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def calculate_landed_cost(
    price_fx: float,
    currency: str,
    fx_rates: dict[str, float],
    *,
    bottles: int = 1,
    volume_ml_per_bottle: int = 750,
    intl_shipping_fx: float = 0.0,
    domestic_shipping_krw: int = 0,
    pricing_mode: str = "ddp",
    fta_eligible: bool = True,
    card_fee_rate: float = 0.01,
) -> LandedCostResult:
    """Compute exact KRW landed cost (shipping + Korean customs taxes + card fee)."""
    cur = currency.upper()
    fx_rate = float(fx_rates.get(cur, 1.0))
    usd_rate = float(fx_rates.get("USD", 1380.0))

    total_volume_ml = bottles * volume_ml_per_bottle
    product_krw = int(round(price_fx * bottles * fx_rate))
    intl_shipping_krw = int(round(intl_shipping_fx * fx_rate))
    cif_krw = product_krw + intl_shipping_krw
    product_usd = round(product_krw / usd_rate, 2) if usd_rate > 0 else 0.0
    cif_usd = round(cif_krw / usd_rate, 2) if usd_rate > 0 else 0.0

    # Overseas card FX fee applies to foreign currency checkout amount
    checkout_krw = product_krw + intl_shipping_krw
    card_fee_krw = int(round(checkout_krw * card_fee_rate)) if cur != "KRW" else 0

    if pricing_mode == "ddp":
        total_landed = product_krw + intl_shipping_krw + domestic_shipping_krw + card_fee_krw
        per_bottle = int(round(total_landed / max(1, bottles)))
        explanation = (
            "관부가세·주세·교육세 및 국제배송비가 판매가에 이미 포함된 직구대행(DDP) 상품입니다."
            + (
                f" 국내 택배비 {domestic_shipping_krw:,}원"
                if domestic_shipping_krw > 0
                else ""
            )
            + (
                f" 및 해외결제 카드 수수료({card_fee_rate * 100:.1f}%)를 반영했습니다."
                if card_fee_krw > 0
                else "."
            )
        )
        return LandedCostResult(
            pricing_mode="ddp",
            currency=cur,
            fx_rate_krw=fx_rate,
            bottles=bottles,
            total_volume_ml=total_volume_ml,
            product_krw=product_krw,
            intl_shipping_krw=intl_shipping_krw,
            domestic_shipping_krw=domestic_shipping_krw,
            cif_krw=cif_krw,
            cif_usd=cif_usd,
            is_small_duty_exempt=False,
            fta_applied=fta_eligible,
            customs_duty_krw=0,
            liquor_tax_krw=0,
            education_tax_krw=0,
            vat_krw=0,
            total_tax_krw=0,
            card_fee_krw=card_fee_krw,
            total_landed_krw=total_landed,
            per_bottle_landed_krw=per_bottle,
            effective_tax_rate_pct=0.0,
            explanation=explanation,
        )

    # Ex-tax overseas direct import: apply Korea Customs Service wine tax rules
    is_small_exempt = (
        product_usd <= SMALL_DUTY_EXEMPT_USD
        and bottles == 1
        and total_volume_ml <= SMALL_DUTY_EXEMPT_MAX_ML
    )

    if is_small_exempt:
        customs_duty = 0
        liquor_tax = int(round(cif_krw * WINE_LIQUOR_TAX_RATE))
        education_tax = int(round(liquor_tax * WINE_EDUCATION_TAX_RATE))
        vat = 0
        fta_applied = False
        explanation = (
            f"물품가 ${product_usd:.1f} (미화 $150 이하) & 1병({total_volume_ml}ml ≤ 1L) "
            "자가소비 소액면세 조건 충족: 관세·부가가치세 면제, 주세(30%)·교육세(주세의 10%)만 부과됩니다."
        )
    else:
        fta_applied = fta_eligible
        customs_duty = 0 if fta_applied else int(round(cif_krw * WINE_CUSTOMS_DUTY_RATE))
        liquor_base = cif_krw + customs_duty
        liquor_tax = int(round(liquor_base * WINE_LIQUOR_TAX_RATE))
        education_tax = int(round(liquor_tax * WINE_EDUCATION_TAX_RATE))
        vat_base = cif_krw + customs_duty + liquor_tax + education_tax
        vat = int(round(vat_base * VAT_RATE))
        if fta_applied:
            explanation = (
                "일반 통관 + FTA 원산지 증명 적용: 관세 0% 면제, "
                "주세(30%) + 교육세(3%) + 부가가치세(10%) → 과세가격 대비 약 46.3% 세금 부과."
            )
        else:
            explanation = (
                "일반 통관 (FTA 미적용): 관세(15%) + 주세(30%) + 교육세(주세의 10%) + "
                "부가가치세(10%) → 과세가격 대비 약 68.2% 세금 부과."
            )

    total_tax = customs_duty + liquor_tax + education_tax + vat
    total_landed = cif_krw + total_tax + domestic_shipping_krw + card_fee_krw
    per_bottle = int(round(total_landed / max(1, bottles)))
    effective_rate = round((total_tax / cif_krw) * 100.0, 2) if cif_krw > 0 else 0.0

    return LandedCostResult(
        pricing_mode="ex_tax",
        currency=cur,
        fx_rate_krw=fx_rate,
        bottles=bottles,
        total_volume_ml=total_volume_ml,
        product_krw=product_krw,
        intl_shipping_krw=intl_shipping_krw,
        domestic_shipping_krw=domestic_shipping_krw,
        cif_krw=cif_krw,
        cif_usd=cif_usd,
        is_small_duty_exempt=is_small_exempt,
        fta_applied=fta_applied,
        customs_duty_krw=customs_duty,
        liquor_tax_krw=liquor_tax,
        education_tax_krw=education_tax,
        vat_krw=vat,
        total_tax_krw=total_tax,
        card_fee_krw=card_fee_krw,
        total_landed_krw=total_landed,
        per_bottle_landed_krw=per_bottle,
        effective_tax_rate_pct=effective_rate,
        explanation=explanation,
    )
