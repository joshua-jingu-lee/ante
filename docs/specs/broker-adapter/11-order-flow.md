# Broker Adapter 모듈 세부 설계 - 주문 처리 흐름

> 인덱스: [README.md](README.md)

# 주문 처리 흐름

### market/limit 주문 (즉시 실행)

```
Bot → OrderRequestEvent (market/limit)
  → RuleEngine 검증 → OrderValidatedEvent
  → Treasury 자금 예약 → OrderApprovedEvent
  → APIGateway rate limit → 보낼 준비 → 제출 기록 → 계좌와 봇의 관문 → BrokerAdapter.place_order()
  → KIS API 주문 접수 → 주문번호 반환 → OrderSubmittedEvent → OrderTracker.open(…) → 추적 기록의 확인
  → 체결 확인 → OrderFilledEvent
        - 백스톱  : REST get_order_history 폴 (정합성 보증, 항상)
        단일 멱등 choke point(FillApplier)로 수렴 → 포지션 정확히 1회 반영
  → Treasury 자금 정산 + Trade 포지션 업데이트
```

**체결 확인 경로 (#1946)**: 모의투자·실전투자 무관하게 체결이 내부에
반영되도록, REST `get_order_history` 백스톱 폴(`FillReconcileScheduler`)이 정합성을
보증한다. 체결은 `FillApplier`(단일 멱등 choke point)로 수렴하여 같은 체결을
몇 번 관측하든 포지션은 정확히 한 번 반영된다. 상세는
[18-fill-recovery.md](18-fill-recovery.md)를 참조한다.

### stop_limit 주문 (#3867)

실전투자 계좌와 실전 모드의 `mock` 계좌의 `stop_limit`은 지정가와 같은 길로 증권사에 나간다. 그 밖의 계좌의 `stop_limit`과 모든 `stop`은 규칙 엔진이 예산을 잡기 전에 거부한다([04 「받는 주문 유형」](04-broker-adapter-interface.md#받는-주문-유형)).

```
Bot → OrderRequestEvent (stop_limit)
  → RuleEngine 검증 (낼 때 한 번) → OrderValidatedEvent
  → Treasury 자금 예약 (매수이면 지정가로) → OrderApprovedEvent
  → APIGateway → 보낼 준비 → 제출 기록 → 계좌와 봇의 관문 → BrokerAdapter.place_order(stop_price=조건 가격)
  → 주문번호 반환 → OrderSubmittedEvent → OrderTracker.open(…) → 추적 기록의 확인
  → 증권사가 가격을 지켜보고 발동 → 체결 확인 → 정산 (지정가와 같다)
```

**받아들인 `stop_limit`은 증권사에 걸리거나 거부가 드러난다.**

| 끝 | 증권사 | 드러나는 것 |
|---|---|---|
| 접수 | 걸림 | `OrderSubmittedEvent`, 열린 주문의 조회 |
| 값의 검사, 증권사의 거부, 연결 없음 | 없음 | `OrderFailedEvent`, 알림 「스톱지정가를 내지 못함 — 직접 확인 필요」 |
| 계좌의 정지나 확인 실패나 준비 안 됨 | 없음 | `OrderFailedEvent`, 계좌 관문의 알림 |
| 삭제 중인 봇 | 없음 | `OrderFailedEvent`, 알림 「삭제 중이거나 삭제된 봇의 주문을 내지 않음」 |
| 접수 여부 미상, 제출 도중의 정지 | 모름 | `OrderFailedEvent`, 알림 「주문 접수 여부 미상」 |
| 제출 앞의 대기(호출 한도, 브로커 얻기, 계좌 확인)에서 정지가 끊음 | 없음 | `OrderFailedEvent`, 알림 「스톱지정가를 내지 못함 — 직접 확인 필요」 |
| 접수 뒤 추적 기록이 없음 | 걸림 | `OrderSubmittedEvent`, 알림 「주문의 추적 기록이 없음 — 직접 확인 필요」 |
| 보내기 전에 적지 못한 매수([18 §4.5](18-fill-recovery.md#45-제출-기록-2998)) | 없음 | `OrderFailedEvent`, 알림 「보내기 전에 주문을 적지 못함 — 직접 확인 필요」 |
| 보내기 전에 적지 못한 매도 | 위의 끝 그대로 | 위의 끝의 것과 알림 「보내기 전에 주문을 적지 못함 — 직접 확인 필요」 |
| 접수 뒤의 거부나 밖에서의 취소 | 사라짐 | 스톱지정가의 감시([18 §6.4](18-fill-recovery.md#64-스톱지정가의-감시-3858)) |

- 거래 시간 규칙(`trading_hours`)이 켜진 계좌에서 그 시간 밖에 낸 것은 증권사에 닿기 전에 규칙 엔진이 거부한다. 매도이면 알림이 나고([rule-engine/07](../rule-engine/07-rule-engine-core.md) 「거부의 알림」) 매수에는 알림이 없다. 실전 국내 계좌에는 기본으로 켜져 있고 기본 시간은 09:00에서 15:30이다.
- 규칙을 지났어도 접수 시간 밖이면 증권사가 거부하고 제출 실패의 알림이 난다. 받는 시간은 08:30에서 15:30이다(증권사들의 고객 안내로 확인한 수준).
- 서버를 끄거나 다시 띄워도 증권사에 남는다. 추적기가 유형, 조건 가격, 낸 날을 이어받는다.
- 열린 `stop_limit`이 있는 동안 체결의 폴([18](18-fill-recovery.md))이 이력을 조회한다. 열린 지정가와 같다.
- 매수의 예약은 [treasury/04](../treasury/04-treasury-interface.md)의 「매수 `stop_limit`의 예약」이 정본이다.

### Active-order readiness gate (계층 3, 최후보루, #2396)

> 계약 확정: #2396. 실제 동작은 구현 #2397(축 i readiness 모델, 선행) + #2398(축 ii active-order gate) 머지 후. 본 절은 스펙 계약만 정의한다.

게이트웨이의 새 주문의 길(`_on_order_approved`)은 active-order gate(계층 3, fail-closed)를 적용한다. 이는 [account/02-design-decisions.md — D-ACC-09](../account/02-design-decisions.md#d-acc-09-runtime-readiness-축은-accountstatus와-직교한다)의 3계층 defense-in-depth 중 최후보루다.

- **위치 (#2398 attempt4-a, P1)**: `broker.place_order` **직전**(즉 `rate_limiter.acquire()`·`_get_broker()` await **이후**) 단일 지점에서 재확인한다. gate를 `acquire()`(최대 ~60s await)·`_get_broker()` **앞**에 두면 그 대기 중 `mark_not_ready`/suspend가 끼어 **stale 통과**로 실주문이 나가므로(TOCTOU), 가장 늦은 비가역 시점 직전에 단일 재확인한다. 재확인 직후 `place_order`가 동기 시작하므로 각 await 후 중복 체크는 불요하다. `not_ready`면 broker를 호출하지 않는다.
- **평가 축 (둘 중 하나라도 막으면 거부)**: 이 단일 재확인 지점에서 **readiness(`runtime_readiness.active_trading_ready`) AND status(SUSPENDED)** 를 함께 본다(in-flight 런타임 저하·kill-switch의 최종 backstop). status 축은 **단일 fresh fetch**(`broker.place_order` 직전 account 1회 조회)로 readiness(broker_type/trading_mode)와 함께 평가하며(중복 fetch 금지), routing 단계의 stale 스냅샷을 재사용하지 않는다 — status는 런타임 가변 kill-switch라 await **이후** 최신값을 읽어야 in-flight suspend를 잡는다.
  - verified `SUSPENDED` → `account_suspended`(G7 in-flight backstop).
  - `STATUS_UNAVAILABLE`(account_service present인데 live 조회 예외/status 미상) → `account_status_unavailable` fail-closed(스냅샷 fallback 금지).
  - `None`(account_service 미구성) 또는 verified non-SUSPENDED → status 축 통과(readiness 축으로 진행).
  - status 3-state 도출은 계층1(`RuleEngine`)과 **동일 공유 헬퍼**(`ante.account.gate.resolve_account_status` / `derive_account_status`)를 쓴다(중복 구현 금지, SSOT).
- **정정의 재확인**: 같은 자리의 정정(`broker.modify_order` 직전)에도 계좌 상태를 다시 보고, 정지면 `account_suspended`, 조회 불가면 `account_status_unavailable`의 `OrderModifyRejectedEvent`와 알림 한 건으로 끝낸다.
- **fail-closed**: registry 미주입 / 조회 예외도 `not_ready`로 취급해 차단한다. 런타임 저하(토큰 만료·세션 단절, `is_connected` 미토글)는 계층3 fail-closed가 백스톱이다([must_fix E]).

**reserve 해제 정합 (load-bearing invariant, [must_fix I], normative)**: 계층 3 시점엔 이미 Treasury reserve가 잡혀 있다(계층1·2를 통과한 후 `OrderApprovedEvent`가 발행됐기 때문). 따라서 계층3 거부는 **반드시** `OrderApprovedEvent` payload의 `bot_id` + `order_id` + `account_id`를 보존한 `OrderFailedEvent`로 귀결되어야 한다. Treasury `_on_order_failed`가 이 이벤트를 구독해 `release_reservation(bot_id, order_id)` + `_is_my_event(account_id)`로 reserve를 정확 해제한다(`reserved_amount`는 해제 키가 아니다 — 내부 ledger 조회).

구현상 관문이 `error_code="account_not_ready"`인 `APIError`를 raise하면, `_on_order_approved`의 except가 `OrderFailedEvent`로 자동 변환한다. **직접 raise만 하고 `OrderFailedEvent`를 미발행(except 우회)하면 reserve가 영구 고착되어 회귀**하므로 normative로 명시한다.

**defense-in-depth 3계층 census (단일 EventBus 파이프라인)**:

| 계층 | 위치 | 평가 축 | 발행 이벤트 | reserve 상태 |
|---|---|---|---|---|
| 계층1 | `RuleEngine._on_order_request` (account_id 필터 직후) | status(SUSPENDED) primary + readiness | `OrderRejectedEvent` | reserve 이전 — 누수 없음 |
| 계층2 | `Treasury._on_order_validated` (reserve 직전) | readiness | `OrderRejectedEvent` | reserve 미실행 — 해제 불요 |
| 계층3 | `gateway._on_order_approved` (`broker.place_order` 직전 — `acquire`/`_get_broker` await **이후**) | readiness AND status(SUSPENDED) in-flight backstop | `OrderFailedEvent` | reserve 잡힘 — 정확 해제 트리거 |

readiness reason 토큰은 `account_not_ready`로 통일(SSOT)하고, 상세는 missing flag 목록 suffix로 붙인다. status 축 reason은 `account_suspended`(verified SUSPENDED) / `account_status_unavailable`(검증 불가 fail-closed)다. 세 계층 모두 `NotificationEvent(level=error, category=system)`를 1회 발행해 운영자 가시성을 보장한다. 계층3은 `place_order` 직전 단일 재확인 지점이므로 동일 주문에 알림은 정확히 1회다.
