"""Explainable 0-100 Wine Buy Recommendation scoring engine.

Combines three pillars:
1. Price Value vs International Benchmark (up to 50 pts)
   - Wine-Searcher / Vivino global price is EX-TAX overseas retail.
   - Normal Korean direct-import landed cost (shipping + taxes) is ~1.50x ex-tax global price.
   - Therefore, landed_krw / benchmark_krw:
       <= 1.05x : 50 pts (글로벌 세전가 수준! 역대급 특가)
       1.20x    : 42 pts (한국 직구 기준 매우 저렴)
       1.35x    : 34 pts (합리적 직구가)
       1.50x    : 25 pts (일반 직구 평균 수준)
       1.75x    : 13 pts (다소 비쌈)
       >= 2.00x :  4 pts (프리미엄 과다)
2. Vivino Community Rating with Bayesian review-count confidence (up to 30 pts)
   - Uses Bayesian shrinkage toward 3.90 prior so high ratings with many reviews rank highest.
3. Critic Scores & Deal Signals (up to 20 pts)
   - RP / JS / WS / WE critic points (90~100)
   - Store sale discount (compare_at_price vs current price)
   - Lowest price across tracked stores bonus
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any

# Expected Korean landed cost multiplier over ex-tax overseas Wine-Searcher price
EXPECTED_KR_IMPORT_MULTIPLIER = 1.50


@dataclass
class RecommendationResult:
    buy_score: float
    buy_grade: str  # S | A | B | C
    ws_ratio: float | None
    savings_vs_import_krw: int | None
    price_score: float
    vivino_score: float
    critic_deal_score: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _score_price_value(
    landed_krw: int,
    benchmark_krw: int | None,
    discount_pct: float = 0.0,
) -> tuple[float, float | None, int | None, str]:
    """Return (score_0_to_50, ws_ratio, savings_vs_expected_import_krw, note)."""
    if not benchmark_krw or benchmark_krw <= 0 or landed_krw <= 0:
        # Fallback when international benchmark is not yet matched
        base = 20.0 + min(12.0, max(0.0, discount_pct) * 0.4)
        return round(base, 1), None, None, "해외 기준가 매칭 대기(상점 할인율 반영)"

    ratio = round(landed_krw / benchmark_krw, 3)
    expected_import_krw = int(round(benchmark_krw * EXPECTED_KR_IMPORT_MULTIPLIER))
    savings = expected_import_krw - landed_krw

    if ratio <= 1.00:
        pts = 50.0
        note = f"글로벌 기준가 대비 {ratio:.2f}배 (세금·배송 포함인데도 해외 세전가 이하!)"
    elif ratio <= 1.25:
        # 1.00 -> 50, 1.25 -> 40
        pts = 50.0 - (ratio - 1.00) * 40.0
        note = f"글로벌 기준가 대비 {ratio:.2f}배 (직구 예상가 대비 {savings:,}원 절약)"
    elif ratio <= 1.50:
        # 1.25 -> 40, 1.50 -> 26
        pts = 40.0 - (ratio - 1.25) * 56.0
        note = f"글로벌 기준가 대비 {ratio:.2f}배 (합리적 직구 가격대)"
    elif ratio <= 1.85:
        # 1.50 -> 26, 1.85 -> 10
        pts = 26.0 - (ratio - 1.50) * 45.7
        note = f"글로벌 기준가 대비 {ratio:.2f}배 (시세 대비 다소 높음)"
    else:
        pts = max(2.0, 10.0 - (ratio - 1.85) * 15.0)
        note = f"글로벌 기준가 대비 {ratio:.2f}배 (가격 메리트 낮음)"

    return round(max(0.0, min(50.0, pts)), 1), ratio, savings, note


def _score_vivino(rating: float | None, count: int | None) -> tuple[float, str]:
    """Return (score_0_to_30, note) using Bayesian confidence weighting."""
    if not rating or rating <= 0:
        return 12.0, "비비노 평점 미등록"

    # Bayesian shrinkage toward 3.90 with prior weight m=35
    n = max(0, int(count or 0))
    m = 35.0
    prior = 3.90
    if n > 0:
        bayesian_rating = (n * rating + m * prior) / (n + m)
    else:
        # Rating present (e.g. from store page) without review count -> slight conservative damping
        bayesian_rating = rating * 0.85 + prior * 0.15

    # Map 3.5 -> 5 pts, 4.0 -> 15 pts, 4.3 -> 22.5 pts, 4.6+ -> 30 pts
    pts = ((bayesian_rating - 3.3) / (4.6 - 3.3)) * 30.0
    pts = round(max(2.0, min(30.0, pts)), 1)

    cnt_str = f" ({n:,}명)" if n > 0 else ""
    if rating >= 4.4:
        note = f"비비노 ★{rating:.1f}{cnt_str} 최상위 평점"
    elif rating >= 4.1:
        note = f"비비노 ★{rating:.1f}{cnt_str} 우수 평점"
    else:
        note = f"비비노 ★{rating:.1f}{cnt_str}"
    return pts, note


def _score_critics_and_deal(
    *,
    rp_score: int | None = None,
    js_score: int | None = None,
    ws_critic_score: int | None = None,
    we_score: int | None = None,
    ws_score: int | None = None,
    discount_pct: float = 0.0,
    is_best_store_price: bool = False,
    is_label_damaged: bool = False,
) -> tuple[float, str]:
    """Return (score_0_to_20, note)."""
    critic_vals = [s for s in (rp_score, js_score, ws_critic_score, we_score, ws_score) if s and s >= 80]
    critic_pts = 0.0
    notes: list[str] = []

    if critic_vals:
        best_critic = max(critic_vals)
        # 90 -> 5 pts, 95 -> 10 pts, 98+ -> 13 pts
        critic_pts = min(13.0, max(2.0, (best_critic - 85) * 1.0))
        notes.append(f"평론가 최고 {best_critic}점")
    else:
        critic_pts = 4.0

    deal_pts = min(5.0, max(0.0, discount_pct) * 0.25)
    if discount_pct >= 10:
        notes.append(f"상점 {discount_pct:.0f}% 세일")

    if is_best_store_price:
        deal_pts += 2.0
        notes.append("추적 상점 중 최저가")

    if is_label_damaged:
        notes.append("레이블 손상 특가 유의")

    total = round(max(0.0, min(20.0, critic_pts + deal_pts)), 1)
    return total, " · ".join(notes) if notes else "일반 상시 판매가"


def evaluate_offer(
    *,
    landed_krw: int,
    benchmark_krw: int | None,
    vivino_rating: float | None = None,
    vivino_ratings_count: int | None = None,
    rp_score: int | None = None,
    js_score: int | None = None,
    ws_critic_score: int | None = None,
    we_score: int | None = None,
    ws_score: int | None = None,
    discount_pct: float = 0.0,
    is_best_store_price: bool = False,
    is_label_damaged: bool = False,
    in_stock: bool = True,
) -> RecommendationResult:
    """Calculate overall 0-100 Buy Score and grade (S/A/B/C)."""
    price_pts, ws_ratio, savings, price_note = _score_price_value(landed_krw, benchmark_krw, discount_pct)
    vivino_pts, vivino_note = _score_vivino(vivino_rating, vivino_ratings_count)
    critic_pts, critic_note = _score_critics_and_deal(
        rp_score=rp_score,
        js_score=js_score,
        ws_critic_score=ws_critic_score,
        we_score=we_score,
        ws_score=ws_score,
        discount_pct=discount_pct,
        is_best_store_price=is_best_store_price,
        is_label_damaged=is_label_damaged,
    )

    total = round(min(100.0, price_pts + vivino_pts + critic_pts), 1)

    if total >= 78.0:
        grade = "S"
    elif total >= 64.0:
        grade = "A"
    elif total >= 48.0:
        grade = "B"
    else:
        grade = "C"

    reason_parts = [price_note, vivino_note]
    if critic_note and critic_note != "일반 상시 판매가":
        reason_parts.append(critic_note)
    if not in_stock:
        reason_parts.append("현재 품절(재입고 대기)")

    return RecommendationResult(
        buy_score=total,
        buy_grade=grade,
        ws_ratio=ws_ratio,
        savings_vs_import_krw=savings,
        price_score=price_pts,
        vivino_score=vivino_pts,
        critic_deal_score=critic_pts,
        reason=" · ".join(reason_parts),
    )
