# Trade 모듈 세부 설계 - 설계 결정 - 거래 기록 (TradeRecord)

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# 거래 기록 (TradeRecord)

구현: `src/ante/trade/models.py` 참조

#### TradeType

| 값 | 설명 |
|----|------|
| `BUY` | 매수 |
| `SELL` | 매도 |
| `ADJUSTMENT` | 대사 보정 (포지션 수량/단가 조정 기록) |

#### TradeStatus

| 값 | 설명 |
|----|------|
| `FILLED` | 체결 완료 |
| `CANCELLED` | 취소됨 |
| `REJECTED` | 거부됨 (룰 위반 등) |
| `FAILED` | 실행 실패 |
| `ADJUSTED` | 대사 보정으로 추가된 기록 |
| `MODIFIED` | 주문 정정 완료 (v1=price-only, `OrderModifyExecutedEvent` → 별도 row, #2391) |

#### TradeRecord 필드

| 필드 | 타입 | 설명 |
|------|------|------|
| `trade_id` | `UUID \| str` | 고유 ID (OrderFilledEvent.event_id 활용). DB 행을 읽을 때 UUID로 파싱하지 못하면 저장된 문자열 그대로 (#865) |
| `account_id` | `str` | 계좌 ID |
| `bot_id` | `str` | 실행 봇 ID |
| `strategy_id` | `str` | 전략 ID |
| `symbol` | `str` | 종목 코드 |
| `side` | `str` | `"buy"` \| `"sell"` |
| `quantity` | `float` | 체결 수량 |
| `price` | `float` | 체결 가격 |
| `status` | `TradeStatus` | 거래 상태 |
| `order_type` | `str` | `"market"` \| `"limit"` \| `"stop"` \| `"stop_limit"` |
| `reason` | `str` | Signal의 reason 전달 |
| `commission` | `float` | 수수료 (기본값 0.0) |
| `currency` | `str` | 결제 통화 (기본값 `"KRW"`) |
| `timestamp` | `datetime \| None` | 체결 시각 |
| `order_id` | `str \| None` | 증권사 주문 ID (추적용) |
| `exchange` | `str` | 거래소 코드 (기본값 `"KRX"`) |

**근거**:
- `reason` 필드: AI Agent가 생성한 전략의 판단 근거가 체결까지 전달되어 추후 분석 가능
- `commission`: 수수료 포함으로 정확한 순수익 계산
- CANCELLED, REJECTED, FAILED 상태도 기록 — "주문했으나 체결되지 않은" 이력도 분석 대상
- 증권사 어댑터를 거치는 주문(가상 계좌의 주문이 아닌 것)은 관측된 체결의 증분마다 거래 행을 하나 만든다 — 그 행의 `quantity`는 증분이고 `status`는 `filled`다. 주문의 부분 체결 상태(`partially_filled`)는 주문 추적의 것이며 거래 행의 상태에는 없다([03-08-fill-recovery.md](03-08-fill-recovery.md)).
