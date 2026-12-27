# Rule Engine 모듈 세부 설계 - RuleContext

> 인덱스: [README.md](README.md)

# RuleContext

> 소스: `src/ante/rule/base.py`

RuleEngine이 OrderRequestEvent와 Account 상태를 조합하여 생성하는 룰 평가 컨텍스트.

필드: [`RuleContext`](../../architecture/generated/dataclass-fields.md#rulecontext) (코드에서 생성된다).

필드의 뜻:

- `current_price`: 평가에 쓰는 현재가. 시장가 매수는 주입된 시세 조회의 값이다(게이트웨이 캐시의 값이라 최대 5초 낡을 수 있다, [07 #3097](07-rule-engine-core.md)). 그 밖의 주문은 주문 가격이다(지정가·`stop_limit`은 지정가). 가격이 없는 주문(시장가 매도)은 `0.0`이다. 주문 정정 평가에서는 정정 가격이다.
- `current_position`: 주문 종목의 봇 보유 수량. 미실현 손익 계산과 같은 `TradeService.get_positions` 결과에서 채운다. TradeService가 주입되지 않았거나 조회가 실패하면 `0.0`(실패 시 매수는 [07 #3047](07-rule-engine-core.md)에 따라 거부). 주문 정정 평가에서는 채우지 않는다.
- `unrealized_pnl`: 봇의 미실현 손익. UnrealizedLossLimitRule의 분자. 켜진 UnrealizedLossLimitRule이 있는 계층(계좌 룰 또는 그 전략의 룰)의 매수이고 봇 할당 예산이 0보다 크면, 봇의 모든 보유 종목을 Treasury의 동기화 시세로 평가한 `Σ 보유 수량 × (시세 − 평단)`이다(시장가 매수의 주문 종목만 `current_price`, [07 #3102](07-rule-engine-core.md)). 그 밖의 주문은 주문 종목의 보유만 `current_price`로 평가하고 다른 종목은 0이다. 주문 정정 평가에서는 정정 가격으로 주문 종목만 평가한다. 엔진이 방향을 채운 뒤의 방향이 매수인 정정은 UnrealizedLossLimitRule을 빼고 평가하므로 이 값을 읽지 않는다([07 #3117](07-rule-engine-core.md)). 방향을 알 수 없는 정정은 이 룰이 원래 거부하지 않는다.
- `total_exposure`·`total_asset`: 총 노출과 총 자산. 매수의 주문 평가는 Treasury의 `get_exposure_inputs`에서, 매도와 정정의 평가는 `get_summary`의 `ante_eval_amount`와 `total_evaluation`에서 채운다([07 #3955](07-rule-engine-core.md)).
- `exposure_unavailable`: 총 노출을 판정할 수 없는 까닭의 글. 비면 판정할 수 있다. 엔진은 매수의 주문 평가에서만 채운다.
- `metadata`: 추가 메타데이터. 엔진이 싣는 키는 `recent_trade_count`(그 계층에 켜진 TradeFrequencyRule이 있을 때, 매수 평가에만 — [06-rule-catalog.md](06-rule-catalog.md) 「용어 산식」의 최근 체결 주문 수)다. `current_time`은 TradingHoursRule의 테스트용 주입점이다.

### `account_status` dead field caveat (#2396)

> 계약 확정: #2396. 실제 active-order gate 동작은 구현 #2398(축 ii) 머지 후.

`RuleContext.account_status`는 룰 평가 context 필드이나, **현재 어떤 룰도 이 필드를 읽지 않는 dead field**다. active-order readiness gate(`account_not_ready` 거부)는 룰 catalog가 아니라 **별도 preflight 게이트**로 구현한다 — `RuntimeReadinessRegistry`([account/02-design-decisions.md — D-ACC-09](../account/02-design-decisions.md#d-acc-09-runtime-readiness-축은-accountstatus와-직교한다)) + `RuleEngine._on_order_request` preflight 계층1([07-rule-engine-core.md](07-rule-engine-core.md) "account readiness gate" 참조). 즉 `account_not_ready` 거부는 룰 평가 결과가 아니라 preflight 게이트의 직접 거부다.

`account_status` dead field 정리(제거 vs 유지)는 본 readiness gate 작업과 별개이며 **별 PR로 권고**한다(open question).

### EvaluationResult (dataclass)

> 소스: `src/ante/rule/base.py`

전체 룰 평가 종합 결과.

필드: [`EvaluationResult`](../../architecture/generated/dataclass-fields.md#evaluationresult) (코드에서 생성된다).

필드의 뜻:

- `rejection_reason`: 거부 사유 (BLOCK/REJECT 시).
