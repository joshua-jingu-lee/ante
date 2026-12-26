# Strategy 모듈 세부 설계 - 설계 결정 - Signal 핵심 필드

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# Signal 핵심 필드

구현: `src/ante/strategy/base.py` 참조

필드: [`Signal`](../../architecture/generated/dataclass-fields.md#signal) (코드에서 생성된다).

`trading_session`은 지금 정규 세션만 지원한다 — 이 값을 읽는 코드가 없어 `"extended"`를 넣어도 주문은 정규장의 주문 구분으로 나가고 스탑 주문은 정규 세션으로 등록된다.

**근거**:
- `reason`은 이벤트 로그의 주문 요청 이벤트에 남고 체결 행에는 없다([`TradeRecord`](../trade/03-01-trade-record.md)).
- 불변(frozen) 객체로 핸들러 간 전달 시 안전
- `stop_limit`은 on_step() 호출 사이에도 시세로 발동하고, 발동하면 시장가가 아닌 지정가로 나간다 — 가격이 지정가를 지나가면 체결되지 않는다

### 주문 유형과 계좌

계좌마다 받는 유형이 다르다([broker-adapter/04 「받는 주문 유형」](../broker-adapter/04-broker-adapter-interface.md#받는-주문-유형)). `stop`은 없는 유형이고 모든 계좌에서 거부된다. 가상 계좌와 모의투자 계좌는 `stop_limit`도 거부하므로 실전투자의 스탑을 미리 볼 수 없다.

백테스트는 `market`, `limit`, `stop_limit`을 받는다.

- `stop_limit`은 시그널을 낸 스텝의 봉의 가격으로 한 번만 판정하고, 조건이 맞지 않으면 그 주문은 끝난다. 실전투자에서는 등록된 채 뒤의 시세로 발동하므로 결과가 다르다.
- `stop`은 모르는 유형으로 보아 경고 로그를 남기고 체결하지 않는다. 결과에는 손절이 없었다는 표시가 없고 수익률이 손절 없이 계산된다.

### 매수 stop / stop_limit 자금 처리 약속 (#1337)

`stop`은 규칙 엔진이 앞에서 거부해 아래에 닿지 않는다.

매수 `stop` / `stop_limit` 주문은 가격 조건이 충족되어야 실제 매수가 시작된다. 이는 한국 증권사 예약주문 표준 처리 방식과 일치한다.

- **등록만으로는 자금이 잠기지 않는다.** 사용자(또는 다른 봇)는 같은 자금에 대해 다른 매수 주문을 자유롭게 걸 수 있다.
- **트리거 시점에 처음 자금이 검증된다.** 시세가 `stop_price`를 건드리면 stop 주문은 일반 매수 주문(시장가 또는 지정가)으로 변환되고, 이때부터 보통의 매수 주문과 동일한 자금 검증·잠금 절차를 거친다.
- **여러 매수 주문을 동시에 걸어두면**, 가장 먼저 발동되는 주문부터 처리되고 그 시점에 자금이 부족하면 나머지는 거부될 수 있다.
- **취소·만료 시 별도 자금 해제 작업이 없다.** 잠근 게 없으므로 풀 것도 없다.

매도 stop은 보유 포지션 기반이므로 본 약속과 무관하다.

상세 invariant 및 모듈 분담은 [`treasury/04-treasury-interface.md`](../treasury/04-treasury-interface.md)의 "Reserve 정책" 섹션과 [`api-gateway/api-gateway.md`](../api-gateway/api-gateway.md)의 "StopOrderManager — 자금 처리 정책 (#1337)" 섹션을 참조한다.

### 시장가 매수 자금 처리 약속 (#1333)

`Signal(order_type="market", side="buy", price=None)` 은 즉시 실행을 우선하는
공식 지원 시그니처다. 전략 작성자는 시장가 매수에 임의 limit hint 를 넣을
필요가 없다.

- **즉시 실행 주문은 제출 전에 자금이 잠긴다.** stop 주문 처럼 trigger 대기 단계가
  없으므로 `OrderApprovedEvent` 발행 전에 Treasury 가 reserve 금액을 산정한다.
- **현재가는 reserve estimate 일 뿐 주문가가 아니다.** Treasury 는 account-scoped
  resolver (`APIGateway.get_current_price`) 로 현재가를 조회해 `quantity * quote *
  (1 + market_order_reserve_buffer_rate)` 식으로 보수적으로 잠근다. resolved
  quote 는 `OrderApprovedEvent.price` 에 들어가지 않고, BrokerAdapter 는 시장가
  주문 계약 그대로 제출한다.
- **체결 가격은 보장되지 않는다.** Treasury 는 체결 후 실제 체결 금액으로 정산하며,
  reserve 부족분은 `available` 음수까지 허용해 정확히 차감하고
  `market_order_reserve_shortfall` warning 을 logged 한다.
- **quote 조회 실패는 terminal reject.** resolver 미주입/예외 시 broker 호출 전
  `OrderRejectedEvent(reason="market_buy_quote_unavailable: ...")` 가 한 번
  발행되고, 동일 fingerprint 의 무한 반복은 별도 운영/리포팅 이슈에서 다룬다.

매도 시장가는 보유 포지션 기반이므로 reserve 대상이 아니며 본 약속과 무관하다.

상세 invariant 는 [`treasury/04-treasury-interface.md`](../treasury/04-treasury-interface.md) 의 "시장가 매수 quote resolver invariant" 섹션을 참조한다.

### 보유 종목 시세가 없을 때의 매수 거부 (#3102)

봇의 미실현 손실 한도(`UnrealizedLossLimitRule`)가 켜져 있고 봇 할당 예산이 0보다 크면, 매수(지정가·시장가 공통)는 봇의 모든 보유 종목을 잔고 동기화의 시세로 평가한다. 그 시세가 없거나 낡은 보유 종목이 있으면(마지막으로 성공한 동기화 뒤에 바뀐 포지션은 빼고), 또는 그 평가의 합계가 유한하지 않으면 룰 평가 없이 `OrderRejectedEvent(reason="holding_quote_unavailable: <종목>: <상세>")`가 한 번 발행되고 알림은 없다. `market_buy_quote_unavailable`과는 다른 사유라, 시장가가 그 사유로 거부된 뒤 지정가로 다시 낸 주문이 받는 거부는 이 사유일 수 있다. 판정은 [`rule-engine/07-rule-engine-core.md`](../rule-engine/07-rule-engine-core.md) 「보유 종목 시세 (#3102)」가 SSOT다.
