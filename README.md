# WineRadar — 100% 무료 와인 직구 실구매가 비교 & 구매 추천 웹 앱

유료 API를 일절 사용하지 않고 **10개 일본·유럽·글로벌 와인 직구대행 사이트**의 배송·세금 포함 실구매가(Landed Cost)를 매일 자동 수집하고, **프랑스·영국·미국·비비노 다중 무료 해외 세전평균가**와 **비비노 평점 · 평론가 점수**를 종합해 구매 추천 점수를 산출하는 풀스택 웹 애플리케이션입니다.

## 지원 직구 사이트 (10곳)

| 사이트 | 권역 | 통화 | 플랫폼 | 가격 정책 |
|---|---|---|---|---|
| **와인집 (`winezip.co.kr`)** | 일본 발송 | JPY | Shopify | 관부가세·해외배송 포함(DDP) + 국내택배비 4,000원 |
| **wcellar (`wcellar.kr`)** | 유럽(독일) 발송 | EUR | WooCommerce | 관세·주세·교육세·부가세·배송비 포함(DDP) |
| **다이렉트와인.샵 (`directwine.shop`)** | 유럽(독일) 발송 | EUR | Shopify | DDP + 비비노/RP/JS/WS/WE 점수 자동 추출 |
| **타운와인 (`town.wine`)** | 홍콩·글로벌 공구 | HKD | Shopify (Variant 분해) | 컬렉터 공동구매 견적가 |
| **엑스와인 (`xwine.club`)** | 유럽 발송 | EUR | Shopify | 유럽 하이엔드 직구대행(DDP) |
| **굿딜와인 (`gooddealwine.store`)** | 영국·프랑스 발송 | KRW | Shopify | 관부가세·배송비 전액 포함 원화 DDP (뽑기 티켓 자동 제외) |
| **셀렉트와인 (`selectwine.kr`)** | 프랑스 발송 | EUR | Shopify | 세금·국제운송료 포함 DDP |
| **히든와인 (`hiddenwine.co.kr`)** | 글로벌 직구 | USD | Custom REST API | 전 세계 프리미엄·희귀 와인 직구 |
| **비비와인 (`bibiwine.kr`)** | 유럽 발송 | KRW | Cafe24 HTML | 세금 대납 및 무료배송 원화 DDP |
| **비놀루션 (`vinolution.co.kr`)** | 프랑스(파리) 발송 | KRW | Imweb HTML | 배송비·세금 포함 원화 DDP (한국 IP 실행 시 자동 수집) |

> **유사 사이트 확장**: [`app/config.py`](app/config.py)의 `STORES`에 Shopify / WooCommerce / Cafe24 / Imweb 설정 블록만 추가하면 즉시 수집 대상에 포함됩니다.

## 100% 무료 합리적 해외평균가(세전 기준가) 산출 방식

비비노 단일 지역 가격의 왜곡(예: 미국 비비노가의 3단계 유통 마진 착시)을 피하기 위해 **유료 API 없이 다중 무료 출처를 지역·세전 보정해 이상치 제거 중앙값**을 계산합니다.

1. **🇫🇷 프랑스 Millésimes (`millesimes.com`)**: 프랑스 현지 EUR 소매가 ÷ `1.20` (TVA 20% 제외 → 순수 유럽 세전가)
2. **🇬🇧 영국 Hedonism (`hedonism.co.uk`)**: 런던 GBP 소매가 ÷ `1.20` (UK VAT 20% 제외 → 순수 영국 세전가)
3. **🇺🇸 미국 Crush Wine / Parcelle NY**: 뉴욕 파인와인 USD 가격 × 원산지 보정 (유럽 와인 `0.85`, 미국/신대륙 `0.95`)
4. **🌍 비비노 (`vivino.com`)**: 평점·리뷰 수와 함께 응답의 `market.country`를 자동 감지해 US 마켓 유럽 와인은 `-18%`, EU/UK 마켓은 `÷ 1.20` 세전 보정
5. **🇰🇷 국내 직구몰 10곳 교차 중앙값**: 동일 와인이 2개 이상 직구몰에 있으면 타 직구몰 대비 최저가 여부와 가격 차이를 함께 표시

- **3곳 이상 매칭**: 이상치 제거 중앙값(`다중 해외시세`)
- **2곳 매칭**: 두 가격 차이가 크면 유럽/영국 현지 세전가 우선 적용
- 상세 모달에서 **어느 해외 사이트에서 얼마로 매칭·보정되었는지 전체 산출 내역**을 투명하게 확인하고, 원클릭 와인서처 확인 및 수동 보정도 가능합니다.

## 빠른 실행 방법

```bash
pip install -r requirements.txt
python -m app.cli collect --max-items 50 --enrich-limit 40
python -m app.cli serve
```

## 테스트

```bash
pytest -v
```
