"""Explainable 0-100 Wine Buy Recommendation scoring engine.

Transparent 3-pillar breakdown:
1. 가격 매력도 (최대 60점)
   - 배송·세금 포함 실구매가 ÷ 순수 해외 평균가(비비노/와인서처) 배수 기준:
       <= 1.00x : 60점 (배송·세금 포함인데도 해외 평균가 이하!)
       1.25x    : 48점 (한국 직구 기준 매우 저렴)
       1.50x    : 32점 (일반 직구 적정 가격대)
       1.85x    : 12점 (시세 대비 다소 비쌈)
       >= 2.10x :  2점 (가격 메리트 낮음)
2. 비비노 평가 (최대 30점)
   - 평점 + 리뷰 수 베이지안 보정(리뷰 적은 과대평가 방지)
3. 추가 보너스 (최대 10점 — 억지 기본점수 없음!)
   - 상점 자체 세일 할인율 (최대 5점: 20% 세일 = 5점)
   - 평론가 점수 보너스 (최대 3점: RP/JS/WS/WE 90+점 보유 시만 부여, 미등록 시 0점)
   - 추적 직구몰 중 최저가 보너스 (2점: 2개 이상 사이트에 동시 판매 시 최저가)
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any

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
    bonus_detail: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _score_price_value(
    landed_krw: int,
    benchmark_krw: int | None,
    discount_pct: float = 0.0,
) -> tuple[float, float | None, int | None, str]:
    """Return (score_0_to_60, ws_ratio, savings_vs_expected_import_krw, note)."""
    if not benchmark_krw or benchmark_krw <= 0 or landed_krw <= 0:
        base = 24.0 + min(12.0, max(0.0, discount_pct) * 0.4)
        return round(base, 1), None, None, "해외 평균가 매칭 대기(상점 할인율 반영)"

    ratio = round(landed_krw / benchmark_krw, 3)
    expected_import_krw = int(round(benchmark_krw * EXPECTED_KR_IMPORT_MULTIPLIER))
    savings = expected_import_krw - landed_krw

    if ratio <= 1.00:
        pts = 60.0
        note = f"해외 평균가 대비 {ratio:.2f}배 (배송·세금 포함인데도 해외가 이하)"
    elif ratio <= 1.25:
        pts = 60.0 - (ratio - 1.00) * 48.0  # 1.00->60, 1.25->48
        note = f"해외 평균가 대비 {ratio:.2f}배 (직구 예상가 대비 {savings:,}원 절약)"
    elif ratio <= 1.50:
        pts = 48.0 - (ratio - 1.25) * 64.0  # 1.25->48, 1.50->32
        note = f"해외 평균가 대비 {ratio:.2f}배 (합리적 직구 가격대)"
    elif ratio <= 1.85:
        pts = 32.0 - (ratio - 1.50) * 57.1  # 1.50->32, 1.85->12
        note = f"해외 평균가 대비 {ratio:.2f}배 (시세 대비 다소 높음)"
    else:
        pts = max(2.0, 12.0 - (ratio - 1.85) * 20.0)
        note = f"해외 평균가 대비 {ratio:.2f}배 (가격 메리트 낮음)"

    return round(max(0.0, min(60.0, pts)), 1), ratio, savings, note


def _score_vivino(rating: float | None, count: int | None) -> tuple[float, str]:
    """Return (score_0_to_30, note) using Bayesian confidence weighting."""
    if not rating or rating <= 0:
        return 12.0, "비비노 평점 미등록"

    n = max(0, int(count or 0))
    m = 35.0
    prior = 3.90
    if n > 0:
        bayesian_rating = (n * rating + m * prior) / (n + m)
    else:
        bayesian_rating = rating * 0.85 + prior * 0.15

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


def _score_bonus(
    *,
    rp_score: int | None = None,
    js_score: int | None = None,
    ws_critic_score: int | None = None,
    we_score: int | None = None,
    ws_score: int | None = None,
    discount_pct: float = 0.0,
    is_best_store_price: bool = False,
    is_label_damaged: bool = False,
) -> tuple[float, dict[str, Any], str]:
    """Return (score_0_to_10, breakdown_dict, note) with zero hidden baseline points."""
    sale_pts = round(min(5.0, max(0.0, discount_pct) * 0.25), 1)

    critic_vals = [s for s in (rp_score, js_score, ws_critic_score, we_score, ws_score) if s and s >= 88]
    if critic_vals:
        best_critic = max(critic_vals)
        critic_pts = round(min(3.0, max(0.5, (best_critic - 88) * 0.3)), 1)
    else:
        best_critic = None
        critic_pts = 0.0

    best_store_pts = 2.0 if is_best_store_price else 0.0

    notes: list[str] = []
    if discount_pct >= 5:
        notes.append(f"상점 {discount_pct:.0f}% 세일 (+{sale_pts})")
    if best_critic:
        notes.append(f"평론가 최고 {best_critic}점 (+{critic_pts})")
    if is_best_store_price:
        notes.append("추적 직구몰 최저가 (+2.0)")
    if is_label_damaged:
        notes.append("라벨 손상 특가 유의")

    total = round(min(10.0, sale_pts + critic_pts + best_store_pts), 1)
    detail = {
        "sale_pts": sale_pts,
        "critic_pts": critic_pts,
        "best_store_pts": best_store_pts,
        "best_critic": best_critic,
        "discount_pct": round(discount_pct, 1),
    }
    return total, detail, " · ".join(notes)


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
    bonus_pts, bonus_detail, bonus_note = _score_bonus(
        rp_score=rp_score,
        js_score=js_score,
        ws_critic_score=ws_critic_score,
        we_score=we_score,
        ws_score=ws_score,
        discount_pct=discount_pct,
        is_best_store_price=is_best_store_price,
        is_label_damaged=is_label_damaged,
    )

    total = round(min(100.0, price_pts + vivino_pts + bonus_pts), 1)

    if total >= 80.0:
        grade = "S"
    elif total >= 65.0:
        grade = "A"
    elif total >= 48.0:
        grade = "B"
    else:
        grade = "C"

    reason_parts = [price_note, vivino_note]
    if bonus_note:
        reason_parts.append(bonus_note)
    if not in_stock:
        reason_parts.append("현재 품절")

    return RecommendationResult(
        buy_score=total,
        buy_grade=grade,
        ws_ratio=ws_ratio,
        savings_vs_import_krw=savings,
        price_score=price_pts,
        vivino_score=vivino_pts,
        critic_deal_score=bonus_pts,
        bonus_detail=bonus_detail,
        reason=" · ".join(reason_parts),
    )
