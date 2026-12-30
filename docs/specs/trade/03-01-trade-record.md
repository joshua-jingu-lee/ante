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

값과 전이: `src/ante/trade/models.py`의 `TradeStatus`·`TRADE_STATUS_TRANSITIONS`(소스가 정본이다).

#### TradeRecord 필드

필드: [`TradeRecord`](../../architecture/generated/dataclass-fields.md#traderecord) (코드에서 생성된다).

**근거**:
- `reason` 필드: 체결의 행의 `reason`은 비어 있다. 거부·실패·취소·정정·대사 보정의 행에는 그 사건의 사유가 담긴다. 어느 전략이 낸 거래인가는 `strategy_id`·`bot_id`·내부 `order_id`로 추적하고, 시그널의 사유의 원문은 이벤트 로그(`event_log`)의 주문 요청 이벤트에 저장된다 — 그 저장은 무기한이고 발행 도중의 저장 실패는 로그만 남기는 best-effort다. 체결·취소·정정·거부·실패의 행은 보존 기간과 무관하게 `order_id`가 원래의 주문 요청의 `event_id`다. 다만 v0.13.0까지 저장된 거부·실패의 행은 `order_id`가 비어 있고 채우지 않는다 — 그런 행은 보존 기간 안에서만 거부나 실패의 이벤트로 원래의 주문 요청을 찾는다([보존 정책](../eventbus/eventbus.md#이벤트-히스토리-저장)). v0.13.0까지 발동된 스탑의 요청의 사유는 `stop_triggered: <스탑 ID>`이고, 전략의 원문은 등록의 요청 이벤트에 있다.
- `commission`: 체결의 행은 계좌의 요율로 셈한 [수수료](../broker-adapter/06-broker-presets.md#체결의-수수료)다. 대사 보정의 행은 0이다
- `currency`: `price`와 `commission`의 통화다. 실제 시장에 붙는 증권사 타입의 계좌면 [프리셋](../account/03-data-model.md#broker_presets)의 통화, 그 밖이면 계좌에 저장된 통화다. 이미 저장된 행은 고치지 않는다. 계좌의 시장을 읽지 못한 거래는 `XXX`(ISO 4217의 「통화를 정할 수 없음」)로 적고 오류 로그를 남긴다. 그때 보정 행의 거래소는 `XXXX`(ISO 10383의 「시장 없음」)다
- CANCELLED, REJECTED, FAILED 상태도 기록 — "주문했으나 체결되지 않은" 이력도 분석 대상
- 증권사 어댑터를 거치는 주문(가상 계좌의 주문이 아닌 것)은 관측된 체결의 증분마다 거래 행을 하나 만든다 — 그 행의 `quantity`는 증분이고 `status`는 `filled`다. 주문의 부분 체결 상태(`partially_filled`)는 주문 추적의 것이며 거래 행의 상태에는 없다([03-08-fill-recovery.md](03-08-fill-recovery.md)).
