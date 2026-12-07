"""Unit tests for Korean wine import customs tax & landed cost calculation."""

from app.services.tax_calculator import calculate_landed_cost

FX = {"KRW": 1.0, "USD": 1400.0, "EUR": 1500.0, "JPY": 9.0, "HKD": 180.0}


def test_ddp_store_does_not_double_tax():
    # WineZip Japan DDP: JPY 20,000 + 4,000 KRW domestic courier + 1% card fee
    res = calculate_landed_cost(
        price_fx=20000,
        currency="JPY",
        fx_rates=FX,
        domestic_shipping_krw=4000,
        pricing_mode="ddp",
        card_fee_rate=0.01,
    )
    assert res.total_tax_krw == 0
    assert res.product_krw == 180000
    assert res.card_fee_krw == 1800
    assert res.total_landed_krw == 185800
    assert res.per_bottle_landed_krw == 185800


def test_ex_tax_small_value_exemption_under_150_usd_one_bottle():
    # $100 bottle + $20 intl shipping = $120 CIF (168,000 KRW)
    # 1 bottle 750ml <= 1L and product $100 <= $150 -> Customs 0, VAT 0, Liquor 30%, Education 3%
    res = calculate_landed_cost(
        price_fx=100,
        currency="USD",
        fx_rates=FX,
        bottles=1,
        volume_ml_per_bottle=750,
        intl_shipping_fx=20,
        pricing_mode="ex_tax",
        fta_eligible=False,
        card_fee_rate=0.0,
    )
    assert res.is_small_duty_exempt is True
    assert res.customs_duty_krw == 0
    assert res.vat_krw == 0
    assert res.liquor_tax_krw == int(round(168000 * 0.30))
    assert res.education_tax_krw == int(round(res.liquor_tax_krw * 0.10))
    assert res.effective_tax_rate_pct == 33.0


def test_ex_tax_fta_over_150_usd():
    # EUR 200 bottle + EUR 20 shipping = EUR 220 CIF (330,000 KRW), FTA eligible -> ~46.3% tax
    res = calculate_landed_cost(
        price_fx=200,
        currency="EUR",
        fx_rates=FX,
        bottles=1,
        intl_shipping_fx=20,
        pricing_mode="ex_tax",
        fta_eligible=True,
        card_fee_rate=0.0,
    )
    assert res.is_small_duty_exempt is False
    assert res.fta_applied is True
    assert res.customs_duty_krw == 0
    assert abs(res.effective_tax_rate_pct - 46.3) < 0.05


def test_ex_tax_non_fta_over_150_usd():
    # Non-FTA general taxation -> 15% customs + 30% liquor + 10% edu + 10% VAT = 68.245%
    res = calculate_landed_cost(
        price_fx=200,
        currency="USD",
        fx_rates=FX,
        bottles=2,
        intl_shipping_fx=40,
        pricing_mode="ex_tax",
        fta_eligible=False,
        card_fee_rate=0.0,
    )
    assert res.is_small_duty_exempt is False
    assert res.customs_duty_krw > 0
    assert abs(res.effective_tax_rate_pct - 68.25) < 0.05
    assert res.per_bottle_landed_krw == int(round(res.total_landed_krw / 2))
