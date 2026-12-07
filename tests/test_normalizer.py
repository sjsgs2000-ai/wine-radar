"""Unit tests for wine title normalizer and deduplication."""

from app.services.normalizer import normalize_wine


def test_korean_directwine_title_extracts_english_from_body():
    n = normalize_wine(
        "[데일리픽 12월 8일 12PM 오픈] 샤또 레 카름 오 브리옹 2000",
        vendor="Chateau Les Carmes Haut-Brion",
        raw_type="Red",
        body_text="Chateau Les Carmes Haut-Brion 2000\n프랑스 보르도 페삭 레오냥 와이너리",
    )
    assert n.vintage == 2000
    assert n.wine_type == "Red"
    assert n.region == "Bordeaux"
    assert n.english_name == "Chateau Les Carmes Haut-Brion 2000"
    assert n.is_flash_sale is True
    assert n.is_non_wine is False


def test_non_wine_filtering():
    n = normalize_wine("키르쉬 임포트 50주년 스카치 위스키 테이스팅 박스")
    assert n.is_non_wine is True

    g = normalize_wine("Zalto Universal Wine Glass")
    assert g.is_non_wine is True


def test_champagne_nv_and_group_buy_flags():
    n = normalize_wine("Benoît Lahaye Champagne Blanc de Blancs DG 2026 (공동구매)")
    assert n.wine_type == "Sparkling"
    assert n.region == "Champagne"
    assert n.is_group_buy is True


def test_label_damaged_and_magnum():
    n = normalize_wine("[레이블 불량 특가] Domaine Leflaive Meursault 2020 1500ml")
    assert n.is_label_damaged is True
    assert n.volume_ml == 1500
    assert n.wine_type == "White"
    assert n.region == "Burgundy"
