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

필드: [`TradeRecord`](../../architecture/generated/dataclass-fields.md#traderecord) (코드에서 생성된다).

**근거**:
- `reason` 필드: 체결의 행의 `reason`은 비어 있다. 거부·실패·취소·정정·대사 보정의 행에는 그 사건의 사유가 담긴다. 어느 전략이 낸 거래인가는 `strategy_id`·`bot_id`·내부 `order_id`로 추적하고, 시그널의 사유의 원문은 이벤트 로그(`event_log`)의 주문 요청 이벤트에 저장된다 — 그 저장은 무기한(정리 미배선)이고 발행 도중의 저장 실패는 로그만 남기는 best-effort다.
- `commission`: 수수료 포함으로 정확한 순수익 계산
- CANCELLED, REJECTED, FAILED 상태도 기록 — "주문했으나 체결되지 않은" 이력도 분석 대상
- 증권사 어댑터를 거치는 주문(가상 계좌의 주문이 아닌 것)은 관측된 체결의 증분마다 거래 행을 하나 만든다 — 그 행의 `quantity`는 증분이고 `status`는 `filled`다. 주문의 부분 체결 상태(`partially_filled`)는 주문 추적의 것이며 거래 행의 상태에는 없다([03-08-fill-recovery.md](03-08-fill-recovery.md)).
