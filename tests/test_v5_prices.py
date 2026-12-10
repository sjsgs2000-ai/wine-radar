"""v5: vintage-aware overseas price, confidence weighting."""

from __future__ import annotations

from app.services.enrichment import _compute_robust_all_vintage_usd
from app.services.recommender import evaluate_offer

FX = {"USD": 1300.0}


def _v(year, amount, vol=750):
    return {"vintage": {"year": year}, "price": {"amount": amount, "currency": {"code": "USD"}, "bottle_type": {"volume_ml": vol}}}


def test_flat_outlier_price_is_dropped():
    # Real Vivino quotes for Gaja Sperss (Dec 2026): one seller lists $1,225 for four vintages
    items = [_v(2001, 1103), _v(2005, 1225), _v(2018, 1280, 1500), _v(2016, 1225), _v(2015, 1225),
             _v(2020, 495), _v(2010, 1225), _v(2021, 777.95), _v(2019, 462.99)]
    usd, basis, conf = _compute_robust_all_vintage_usd(items, 2014, FX)
    assert usd == 640.0  # was 1,225 with the old all-vintage median
    assert "일괄가 4개 제외" in basis and conf in ("medium", "low")


def test_common_shelf_price_is_kept():
    # $577.49 on three Opus One vintages is close to the other vintages: keep it
    items = [_v(2015, 480), _v(2016, 465), _v(2017, 577.49), _v(2018, 577.49), _v(2019, 577.49),
             _v(2021, 439.8), _v(2022, 449), _v(2012, 624.99), _v(2013, 719.99)]
    usd, basis, conf = _compute_robust_all_vintage_usd(items, 2019, FX)
    assert usd == 577.49 and conf == "high" and "일괄가" not in basis


def test_exact_vintage_far_from_neighbours_is_blended_low():
    items = [_v(2018, 400), _v(2019, 60), _v(2020, 62), _v(2021, 58)]
    usd, basis, conf = _compute_robust_all_vintage_usd(items, 2018, FX)
    assert conf == "low" and usd < 400


def test_without_exact_vintage_nearest_weighs_most():
    items = [_v(2015, 100), _v(2016, 104), _v(2022, 160)]
    usd, basis, conf = _compute_robust_all_vintage_usd(items, 2017, FX)
    assert usd == 104 and "가장 가까운 2016년" in basis and conf == "medium"


def test_confidence_weights_price_points():
    hi = evaluate_offer(landed_krw=100_000, benchmark_krw=100_000, benchmark_confidence="high")
    lo = evaluate_offer(landed_krw=100_000, benchmark_krw=100_000, benchmark_confidence="low")
    assert hi.price_score == 50.0 and lo.price_score < hi.price_score and lo.price_score > 22
    assert lo.price_confidence == "low" and hi.price_confidence == "high"


def test_benchmark_above_domestic_is_implausible():
    # overseas ex-tax "benchmark" 300k vs Korean shelf price 280k: wrong match, down-weight
    ev = evaluate_offer(landed_krw=150_000, benchmark_krw=300_000, domestic_krw=280_000, benchmark_confidence="high")
    ok = evaluate_offer(landed_krw=150_000, benchmark_krw=300_000, benchmark_confidence="high")
    assert ev.price_confidence == "low" and ev.price_score < ok.price_score
    assert "신뢰도 낮음" in ev.reason
