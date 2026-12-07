"""Unit tests for 100% free multi-region fair ex-tax price consensus engine."""

from app.services.enrichment import ReferenceQuote, _scale_to_750ml, compute_fair_ex_tax_krw
from app.services.normalizer import normalize_wine


def test_consensus_trimmed_median_with_outlier():
    quotes = [
        ReferenceQuote("millesimes_fr", "프랑스 Millésimes", "FR", "EUR", 125.0, 148000, "FR VAT 제외", "Pontet 2016", is_eu_primary=True),
        ReferenceQuote("hedonism_uk", "영국 Hedonism", "GB", "GBP", 120.0, 165000, "UK VAT 제외", "Pontet 2016", is_eu_primary=True),
        ReferenceQuote("vivino_us", "비비노 US", "US", "USD", 145.0, 156000, "US 보정", "Pontet 2016", is_eu_primary=False),
        ReferenceQuote("crushwine_us", "미국 Crush", "US", "USD", 450.0, 500000, "이상치", "Pontet 2016", is_eu_primary=False),
    ]
    fair_krw, src, conf = compute_fair_ex_tax_krw(quotes)
    assert conf == "high"
    assert fair_krw is not None
    assert 148000 <= fair_krw <= 166000  # Outlier 500k trimmed cleanly!
    assert src is not None and src.startswith("free_consensus_")


def test_two_quotes_wide_spread_prefers_eu_primary():
    quotes = [
        ReferenceQuote("millesimes_fr", "프랑스 Millésimes", "FR", "EUR", 120.0, 142000, "FR VAT 제외", "Wine 2020", is_eu_primary=True),
        ReferenceQuote("vivino_us", "비비노 US", "US", "USD", 280.0, 300000, "US 보정", "Wine 2020", is_eu_primary=False),
    ]
    fair_krw, src, conf = compute_fair_ex_tax_krw(quotes)
    assert fair_krw == 142000
    assert src == "millesimes_fr"
    assert conf == "medium"


def test_scale_750ml_handles_magnum_and_rejects_cases():
    scaled_mag, note = _scale_to_750ml("Chateau Margaux 2018 Magnum 1.5L", 1000.0)
    assert scaled_mag == 500.0
    assert "매그넘" in note

    case_res, _ = _scale_to_750ml("Chateau Margaux 2018 Case of 6 Bottles", 3000.0)
    assert case_res is None


def test_raffle_ticket_filtered_and_inline_english_extracted():
    ticket = normalize_wine("볼랭저 라 그랑 아네 2018 와인 뽑기 티켓")
    assert ticket.is_non_wine is True

    gd = normalize_wine(
        "샤또 린치 바쥬 2008",
        vendor="Gooddeal Wine",
        body_text="샤또 린치 바쥬 2008 Chateau Lynch-Bages 2008은 보르도 포이약의 그랑 뱅입니다.",
    )
    assert gd.is_non_wine is False
    assert gd.vintage == 2008
    assert "Lynch-Bages" in gd.english_name
