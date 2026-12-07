"""Unit tests for Buy Recommendation scoring engine."""

from app.services.recommender import evaluate_offer


def test_steal_deal_high_vivino_and_critic_gets_s_grade():
    # Landed 150,000 KRW vs global ex-tax 140,000 KRW (ratio 1.07x -> incredible deal in Korea!)
    ev = evaluate_offer(
        landed_krw=150000,
        benchmark_krw=140000,
        vivino_rating=4.5,
        vivino_ratings_count=1200,
        rp_score=97,
        discount_pct=15.0,
    )
    assert ev.buy_grade == "S"
    assert ev.buy_score >= 82.0
    assert ev.ws_ratio is not None and ev.ws_ratio < 1.1
    assert ev.savings_vs_import_krw is not None and ev.savings_vs_import_krw > 50000


def test_overpriced_low_rating_gets_c_grade():
    ev = evaluate_offer(
        landed_krw=300000,
        benchmark_krw=140000,
        vivino_rating=3.6,
        vivino_ratings_count=300,
    )
    assert ev.buy_grade == "C"
    assert ev.buy_score < 48.0


def test_bayesian_smoothing_prefers_higher_review_count():
    low_cnt = evaluate_offer(
        landed_krw=180000,
        benchmark_krw=140000,
        vivino_rating=4.7,
        vivino_ratings_count=2,
    )
    high_cnt = evaluate_offer(
        landed_krw=180000,
        benchmark_krw=140000,
        vivino_rating=4.6,
        vivino_ratings_count=1500,
    )
    assert high_cnt.vivino_score > low_cnt.vivino_score
