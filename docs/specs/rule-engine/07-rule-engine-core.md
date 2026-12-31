# Rule Engine 모듈 세부 설계 - RuleEngine 코어

> 인덱스: [README.md](README.md)

# RuleEngine 코어

> 소스: `src/ante/rule/engine.py`

RuleEngine은 룰을 로드하고 평가하는 메인 엔진입니다.

### 생성자

정의: `ante.rule.engine.RuleEngine` (코드가 정본이다).

`eventbus`는 positional이고, 그 외 인자는 모두 keyword-only(`*,` 이후)입니다. `account_id`는 default fallback 없이 **필수**이며, 생성자 내부에서 `require_account_id(account_id, context="rule_engine.__init__")`로 즉시 검증됩니다 — 빈 값이나 `"default"` 같은 fallback은 거부됩니다.

### 의존성

- `EventBus`: 이벤트 구독/발행
- `AccountService`: 계좌 상태 조회/변경 (SUSPENDED 전환)

### 이벤트 구독

- `OrderRequestEvent` (priority=100): 주문 평가 — `event.account_id` 필터링 → **OrderRequestEvent preflight** (아래 소절 참조) → RuleContext 생성 → 계좌/전략별 룰 평가 → 결과 이벤트 발행
- `OrderModifyEvent` (priority=100): 주문 정정 평가 — `event.account_id` 필터링 → symbol/side enrich → **계좌 상태 확인**(정지면 `account_suspended`, 상태를 조회할 수 없으면 `account_status_unavailable`의 `OrderModifyRejectedEvent` + `_consumed` + 운영자 알림 한 건 — 새 주문과 같은 확인과 알림) → **v1 가격 preflight**(finite `price>0` 아니면 `modify_invalid_args` 거부 + `_consumed` 설정; #2391 — 정정은 항상 지정가이므로 `order_type="limit"` 고정) → RuleContext 생성 → 계좌/전략별 룰 평가(`TradeFrequencyRule`은 빼고 평가한다, #3099. 엔진이 방향을 채운 뒤의 방향이 매수면 `UnrealizedLossLimitRule`도 계좌 룰·전략 룰 모두에서 빼고 평가한다, #3117 — v1 게이트웨이가 매수 정정을 수량 불변·원주문 가격 이하로만 받으므로 원주문의 금액을 넘지 않고, 그 주문은 접수 때의 룰 평가를 지났다. 게이트웨이는 정정가를 주문 추적 기록의 원주문 가격과 비교하고 그 값은 정정 뒤에도 바뀌지 않으므로, 가격을 낮춘 주문을 원주문 가격까지 다시 올리는 정정도 미실현 손실 룰 없이 통과한다(원주문이 접수 때 승인받은 금액 안이다). 포지션 크기·총 노출 룰의 정정 입력(보유 0)이 판정을 느슨하게 하는 것도 이 전제에 기댄다. 원주문의 금액을 넘는 정정이 열리면(#2393) 이 제외를 다시 본다). 룰 거부 시 `OrderModifyRejectedEvent` + `_consumed`. **룰 통과 시**: 승인의 표지를 적고(#3911), Gateway(priority=50)가 fail-closed 게이트 후 broker 위임 → `OrderModifyExecutedEvent`(성공) 또는 사유별 `OrderModifyRejectedEvent`. 고급 케이스(수량변경 등)=#2393.
- `ConfigChangedEvent`: 룰 설정 변경 감지. `category="rule"` + `key="accounts.{account_id}.rules"`이면 해당 계좌 엔진만 계좌 룰을 재로드하고, `category="strategy_rule"` + `key="accounts.{account_id}.strategy_rules"`이면 해당 계좌 엔진만 전략별 룰 전체(전략 ID별 리스트의 사전)를 재로드한다. 같은 category의 다른 key는 무시한다. 전략별 룰은 사전 전체를 룰로 만든 뒤에만 바꿔 끼우고, 실패하면 이전 전략별 룰을 유지하며 오류 로그와 운영자 알림(`NotificationEvent(level="error", category="system")`, 저장값 원문 없음)을 낸다(실행 중에는 그것으로 막지 않는다). `rules_unavailable`의 해제는 원인별이다 — 계좌 룰이 원인이면 `category="rule"`·자기 key의 리스트 재로드가 성공할 때만, 전략별 룰이 원인이면 `category="strategy_rule"`·자기 key의 사전 재로드가 성공할 때만 그 원인을 푼다. 재로드가 실패하면 해제하지 않는다.

### 룰 레지스트리

룰 타입 문자열과 클래스의 매핑: `src/ante/rule/engine.py`의 `RULE_REGISTRY`(소스가 정본이다).

### 퍼블릭 메서드

공개 메서드: `src/ante/rule/engine.py`의 `RuleEngine`(시그니처와 설명은 소스의 독스트링이 정본이다).

### 주요 동작

- **이벤트 필터링**: `event.account_id != self._account_id`인 이벤트는 무시
- **평가 흐름**: RuleContext 생성 → 계좌 룰 평가 → 전략별 룰 평가 → 결과 통합 → 이벤트 발행
- **결과 발행**: PASS/WARN → `OrderValidatedEvent` 발행 (WARN 시 `NotificationEvent` 추가), BLOCK/REJECT → `OrderRejectedEvent` 발행 + 조치 실행
- **조치 실행**: `NOTIFY` → NotificationEvent, `STOP_BOT` → BotStopEvent, `HALT_ACCOUNT` → `AccountService.suspend(account_id)` 호출
- **에러 처리**: 판정의 길(입력의 수집과 룰 평가)의 예외는 새 주문과 정정 모두 거부로 끝난다(fail-closed). 새 주문은 `OrderRejectedEvent`(사유 `OrderRequest preflight error (see logs)`. 매도이면 아래 「거부의 알림」이 알리고 매수에는 알림이 없다), 정정은 `OrderModifyRejectedEvent`(사유 `Rule evaluation error`) + `_consumed`다. 룰의 결과가 `RuleResult`의 값이 아니면 이 예외로 다룬다(#3911). 정정의 주문 기록 조회의 실패도 이 거부다. 계좌 상태의 확인을 지난 뒤 계좌를 다시 읽지 못해도 이 거부다(거래 시간과 하루를 기본값으로 채우지 않는다). 계좌가 정지됐거나 그 상태를 읽지 못할 때 이 조회도 실패하면 정정은 이 거부 하나로 끝나고, 계좌 상태의 사유와 운영자 알림은 나가지 않는다(한계). 실패를 다른 사유로 거부하거나 값으로 채우게 따로 정한 조회(아래의 절들과 `RuleContext`의 필드 설명)는 그 정함을 따른다. 태스크의 취소는 거부가 아니라 중단이다 — 판정 중에 취소된 주문과 정정은 다음 단계로 가지 않는다

### Account readiness gate (계층 1, #2396)

> 계약 확정: #2396. 실제 동작은 구현 #2397(축 i readiness 모델, 선행) + #2398(축 ii active-order gate) 머지 후. 구현 #2397만 머지된 중간 상태에서는 registry만 채워질 뿐 gate가 켜지지 않아 기존 주문 동작이 불변이다.

RuleEngine은 `OrderRequestEvent` 처리 시 active-order readiness gate(계층 1)를 적용한다. 이는 [account/02-design-decisions.md — D-ACC-09](../account/02-design-decisions.md#d-acc-09-runtime-readiness-축은-accountstatus와-직교한다)의 3계층 defense-in-depth(단일 EventBus 파이프라인이지만 단일 chokepoint 가정을 금지) 중 가장 상류다.

- **위치**: `account_id` 필터(`event.account_id != self._account_id`) 직후, 기존 preflight 게이트 군(#1297~#1318)과 동형 위치에서 `runtime_readiness.active_trading_ready(account_id)`를 체크한다(아래 OrderRequestEvent preflight 도메인 검증보다 먼저, RuleContext 생성·Treasury 조회 이전).
- **거부**: `not_ready`이거나 **`AccountStatus.SUSPENDED`(user kill-switch)**면 `_build_safe_rejected_event(reason="account_not_ready: <missing_flags>" | "account_suspended")`를 발행하고 return한다(try/catch-all + safe-builder로 audit trail 보장). **SUSPENDED 동반 조회 필수(P1)**: 봇이 멈추기 전에 이미 발행된 `OrderRequestEvent`는 봇 상태(BotManager 중지)를 지나지 않아, readiness가 ready여도 suspended 계좌 주문이 승인되는 kill-switch 우회를 계층1에서 차단한다(`RuleContext.account_status`는 dead field라 `account_service`에서 직접 status 조회).
- **규칙 로드 실패**: 기동 때 계좌 룰 저장값이나 전략별 룰 저장값([09-rule-management.md — 전략별 룰](09-rule-management.md#전략별-룰))을 읽지 못했거나 그 항목으로 룰을 만들지 못한 엔진(`rules_unavailable`)은 같은 위치에서 `_build_safe_rejected_event(reason="account_not_ready: rules_unavailable")`와 `build_not_ready_notification`을 발행하고 return한다. 원인은 계좌 룰과 전략별 룰로 따로 두고 둘 중 하나라도 있으면 막는다(`rules_unavailable_cause`는 계좌 룰의 원인만 보인다). readiness registry의 플래그가 아니라 엔진의 상태이며, 계층 2·3은 이 사유를 보지 않는다(신규 주문 승인은 이 엔진의 `OrderValidatedEvent`를 거쳐야만 한다). **registry의 not_ready와 달리 정정도 막는다** — `OrderModifyEvent`를 같은 사유의 `OrderModifyRejectedEvent` + `_consumed`로 거부한다(룰이 빈 엔진은 정정을 평가 없이 통과시키기 때문이다). 청산 SELL은 아래 청산 SELL 비대칭 정책과 같이 거부한다.
- **룰 목록을 만들지 못함**: 계좌 룰 목록은 broker_type 기본 룰과 합치고, 항목마다 룰을 만들고, `priority`로 정렬하는 것을 끝까지 마친 뒤에만 엔진에 넣는다. 그 도중에 예외가 나면(사전이 아닌 항목, 정수와 비교할 수 없는 `priority`, 해시할 수 없는 `type`, 규칙이 읽지 않는 key, 범위 밖·NaN·Inf 값, 문자열이 아닌 `id`, 없거나 등록된 문자열이 아닌 `type` 등 — 마지막 넷은 `enabled`와 무관하게 검사한다) 기동에서는 그 계좌만 계좌 룰 없이 `rules_unavailable`(원인 `invalid_item`)로 두고, 다른 계좌와 데몬은 뜬다. 실행 중 재로드에서는 이전 목록을 그대로 두고(이미 `rules_unavailable`인 엔진은 막힌 채로) 오류 로그와 운영자 알림(`NotificationEvent(level="error", category="system")`, 제목 「계좌 규칙을 다시 읽지 못함 — 이전 규칙 유지」, 저장값 원문 없음)을 낸다. 해제: 비교할 수 없는 `priority`, 규칙이 읽지 않는 key, 범위 밖 값, 문자열이 아닌 `id`로 막힌 계좌는 그 항목의 type으로 `ante rule update`를 한 번 하면(그런 type이 여럿이면 type마다 한 번) 풀린다. `rule update`는 저장하기 전에 룰로 만들 수 없고 `rule update`로도 고칠 수 없는 항목을 저장값에서 버린다. 사전이 아닌 항목, `type`이 없거나 등록된 문자열이 아닌 항목(해시할 수 없는 `type` 포함, 첫 항목이어도), 등록된 같은 type의 둘째 이후 항목 가운데 룰로 만들다 예외가 나거나 만든 룰의 `priority`가 정수·실수가 아닌 것이다(`enabled`와 무관). 그래서 이 셋으로 막힌 계좌는 어느 type으로든 `rule update`를 한 번 하면 풀린다. 등록된 type마다 첫 항목은 깨져 있어도 버리지 않고(그 type으로 `rule update`를 하면 풀린다), 같은 type의 멀쩡한 둘째 이후 항목도 버리지 않는다. 버린 항목이 있으면 저장이 성공한 뒤에 위치와 타입 이름만 담은(값 없음) 경고 로그를 남기고, 데몬을 거친 `rule update`(IPC)에서는 운영자 알림(`NotificationEvent(level="warning", category="system")`)을 한 건 낸다. 버린 항목의 위치와 유형 이름은 CLI·IPC 응답의 `dropped_items`에도 실린다(모양은 [09-rule-management.md — Static TOML seed](09-rule-management.md#static-toml-seed)). 버린 항목의 원문은 dynamic 저장값에서 읽었으면 `ante config history accounts.<account_id>.rules`의 이전 값에, 정적 config의 seed에서 읽었으면 설정 파일에 남는다.
- **효과**: Treasury `reserve_for_order` 이전 차단이라 reserve 누수가 없다(가장 깨끗한 차단).
- **fail-closed**: registry 미주입 / 조회 예외도 `not_ready`로 취급해 차단한다. 멀티계좌 중 1개만 ready면 그 계좌만 통과한다.
- **평가는 낼 때 한 번 (#3867)**: `stop_limit`은 낼 때의 보유로 한 번 평가하고 발동 때 다시 보지 않는다.

**청산 SELL 비대칭 정책 ([must_fix D], R4 확정, normative)**: 사유에 청산 표지(`liquidation:`)가 붙은 SELL도 계층1을 통과한다(표지를 붙이는 src의 생산자는 없고, 전략의 시그널의 사유로도 닿는다). 표지는 거부의 알림의 문구만 바꾸고 거부의 여부는 같다. broker `not_ready` 시 청산 SELL은 **거부**한다 — 체결 추적이 불가하면 #2395와 동일 위험이므로 SELL을 면제하지 않는다. 단 반드시 다음을 보장한다.

1. terminal update(계층별 `OrderRejectedEvent` 등) 발행.
2. 운영자 alert: `NotificationEvent(level=error, category=system, "청산 차단: account not_ready — 수동 청산 필요")`.

reserve를 사용하지 않는 SELL이므로 release는 불요하나, 거부 가시성은 필수다(BUY 차단은 안전, SELL 차단은 미청산 포지션 잔존 리스크 — 비대칭을 normative로 명시).

### OrderRequestEvent preflight

RuleEngine은 RuleContext 생성과 룰 평가 이전에 `OrderRequestEvent` payload의 도메인 invariant를 검증한다. invalid payload는 Treasury 예약 호출 이전에 `OrderRejectedEvent`로 fail-closed 거부되며, 룰 평가/Treasury 조회는 호출되지 않는다.

검증 항목:
- `side`: `"buy"` | `"sell"`만 허용 (그 외 거부)
- `order_type`: 그 계좌가 받는 유형 외 거부 (아래 「받지 않는 주문 유형」)
- `symbol`: 주문의 거래소가 `KRX`면 6자리 숫자, `US`면 [`US`의 꼴](../core/core.md#krx-symbol-shape) 검증
- `price`: `limit` / `stop_limit`은 finite positive (`None` / `0` / `-x` / `NaN` / `±inf` 거부). `market`은 `None` 허용
- `stop_price`: `stop_limit`은 `None` 거부; 제공된 `stop_price`는 finite positive (`0` / 음수 / `NaN` / `±inf` / non-number 거부)
- `quantity`: finite positive (`0` / `-x` / `NaN` / `±inf` 거부). 주문의 거래소가 `US`면 정수만(정수에 가까운 수를 맞춰 받지 않는다: `1.0000001` 거부)

주문의 거래소는 계좌에 저장된 값이다. `US`가 아닌 거래소로 저장된 옛 `kis-overseas` 행의 주문에는 `US`의 두 검증이 닿지 않는다.

Reject payload 정규화 (`_build_safe_rejected_event`):
- finite numeric `price` / `quantity`는 원본 부호와 값을 보존한다 (audit trail).
- non-finite/non-number `quantity`는 `0.0`으로 정규화 (sqlite `trades.quantity REAL NOT NULL` 호환).
- non-finite/non-number `price`는 `None`으로 정규화 (sqlite `trades.price REAL nullable` 호환).
- reason 문자열은 `_safe_repr`로 안전 조립하며 `0` / `0.0` / `-0.0` 부호와 값을 그대로 보존한다.

### 받지 않는 주문 유형

계좌가 받는 유형은 [broker-adapter/04 「받는 주문 유형」](../broker-adapter/04-broker-adapter-interface.md#받는-주문-유형)이 정본이다. 거부의 사유는 `Order type not accepted by this account: 'stop' (accepted: limit, market)`의 꼴로 받는 유형을 적는다. 유형이 문자열이 아니면 사유는 `Invalid order type`으로 시작한다. 둘 다 거래 행과 전략의 `rejected`가 거부마다 남고, 거부 뒤에 알림 「받지 않는 주문 유형 — 주문을 내지 않음」을 발행한다(매도는 error, 매수는 warning).

계좌가 받는 `stop_limit`이 `price`나 `stop_price`의 값으로 거부되면(위 검증 항목) 알림 「스톱지정가의 가격이 틀려 주문을 내지 않음 — 직접 확인 필요」를 거부 뒤에 발행한다(수준은 위와 같다). 다른 유형의 가격의 거부는 매도이면 아래 「거부의 알림」이 알리고, 매수에는 알림이 없다. 아래는 두 알림에 모두 적용된다.

- 같은 봇, 전략, 종목, 방향, 유형의 알림은 거부의 사유가 달라도 마지막 발행에서 6시간이 지나야 다시 발행한다. 서버를 다시 띄우면 그 안에도 다시 발행한다.
- 알림을 만들거나 발행하는 호출이 실패하면 거부는 그대로 하나이고, 다음 거부에서 다시 발행한다.
- 알려진 한계: 무음 시간대이거나 최소 수준에 걸리거나 텔레그램이 꺼진 때에 발행된 알림과 전송에 실패한 알림은 다음 발행(6시간 뒤의 거부)까지 다시 오지 않는다. 규칙 엔진은 알림이 전달됐는지 알지 못한다. 거부가 드물고 늘 무음 시간대 안에서 나면(예: 하루에 한 번 밤에만 도는 봇) 다시 발행한 알림도 매번 버려질 수 있다.

### 거부의 알림 (#3904)

새 주문을 거부하는 까닭과, 까닭마다 매수와 매도의 거부를 사람에게 알리는 방식은 `src/ante/rule/refusals.py`의 `Refusal`과 `REFUSAL_NOTICES`가 정본이다. 방식의 뜻은 같은 파일의 `Notice`가 적는다. 까닭은 거부를 만드는 자리가 적고, 내장 룰은 `RuleEvaluation.refusal`에 적는다.

- 보유를 줄이려던 주문이 거부되면 까닭이 무엇이든 알린다. 까닭에 따로 정한 알림이 없으면 「매도가 거부됨 — 직접 확인 필요」(error, `trade`)를 발행한다. 방향이 매수도 매도도 아닌 거부는 매도로 세지 않는다. 종목, 가격, 수량, 거래 시간, 판정의 오류로 거부된 매수에는 알림이 없다(스톱지정가의 가격은 위의 알림이 난다).
- 이 알림은 같은 까닭, 봇, 전략, 종목, 방향, 유형마다 마지막 발행에서 6시간이 지나야 다시 발행한다. 까닭이 다르면 따로 발행하므로 앞서 난 다른 까닭의 알림이 가리지 않는다. 서버를 다시 띄우면 그 안에도 다시 발행한다. 「받지 않는 주문 유형」의 알려진 한계는 이 알림에도 그대로다.
- 알림은 거부를 낸 뒤에 만든다. 알림을 만들다 예외가 나면 거부는 그대로 하나이고 오류 로그가 남는다.
- 룰의 조치(`RuleAction`)의 실패는 이렇게 가두지 않는다. 판정의 오류로 드러난다.
- 이 표는 엔진이 새 주문을 거부하는 것만 담는다. 정정의 거부, 자금과 게이트웨이와 증권사의 거부는 담지 않는다.

### 미복구 매수 가드 (#2315)

> 소스: `RuleEngine._check_unrecovered_buy_guard` (`src/ante/rule/engine.py`)
> 배경: #2314 캐스케이드 방어 (defense-in-depth). 부모 #2314의 fill-recovery 근본수정과 **독립**이다.

OrderRequestEvent preflight 도메인 검증(`side`/`order_type`/`symbol`/`price`/`stop_price`/`quantity`)을 모두 통과한 뒤, RuleContext 생성과 룰 평가 **이전에** 미복구 self-order 반복 매수 가드를 평가한다.

매수 주문이 제출됐으나 내부 체결 복구가 지연/실패해 `positions`가 0으로 고정되면(#2314), 전략 컨텍스트가 계속 `quantity=0`을 관측해 동일 매수를 반복 제출할 수 있다. 이는 #1945 인시던트의 핵심 캐스케이드(반복매수 → 예산 소진 → 외부매수 오분류 → 재매도)의 진입 경로다. 본 가드는 미복구 self-order가 잔존하는 동안 동일 매수의 중복 제출을 차단한다. 발동을 기다리는 매수 `stop_limit`도 열린 지정가와 같이 미복구 주문이다(#3867).

**차단룰 (normative)**: 새 `buy` `OrderRequestEvent`를 다음 **4개 조건 모두(AND)** 성립 시 `OrderRejectedEvent`로 거부한다.

1. 같은 `(account_id, bot_id, symbol, side="buy")`에 대해 `OrderTracker`의 **non-terminal**(`open` / `partially_filled`) buy 주문 중 `remaining = ordered_qty - recorded_filled_qty > 0`인 주문이 존재한다. (`OrderTracker.get_open_orders_for(...)` — reconciler self-submitted 판정(#1950)과 동형 기준.)
2. 그 미복구 주문의 `submitted_at` age ≥ `unrecovered_buy_guard_min_age`(기본 `60.0`초 = `max(fill_poll_interval 60s, 60s)` — fill-recovery 폴이 최소 1회 미복구 잔량을 복구할 기회를 보장). `submitted_at`이 `None`/비문자열/파싱 불가/naive(tz 미인지)면 **age 산정 불가**로 보아 조건②를 미충족 처리한다(과대차단 회피 — 음수 age는 0으로 클램프).
3. RuleEngine이 `self._trade_service.get_positions(bot_id, account_id=self._account_id)`로 조회한 **해당 symbol 내부 position 수량 합 == 0** (전략이 보유를 인지하지 못한 #2314 증상).
4. opt-out `allow_unrecovered_buy_overlap`(봇/전략 단위 override → 계좌 기본값) 가 `false`(기본).

아래의 접수 여부를 모르는 매수를 빼면 4조건이 모두 성립할 때에만 차단하며, 그 외에는 통과시킨다. 즉 **합법적 분할매수/피라미딩은 비차단**이다: 내부 position > 0(이미 보유 인지)이거나, 미복구 outstanding의 age < threshold(빠른 연속 주문)이거나, opt-out = true이거나, 다른 키(account/bot/symbol 또는 `side="sell"`)면 통과한다.

복구가 완료되거나(`recorded_filled_qty == ordered_qty` → `remaining = 0`) 주문이 terminal(`cancelled`/`rejected`/`failed`/`expired`/`filled`)로 전이되면 조건①이 깨져 차단이 자동 해제된다.

**접수 여부를 모르는 매수 (#3945)**: 같은 봇의 같은 종목(증권사로 보내는 꼴로 견준다)에 접수 여부를 모르는 매수가 있으면, 그 주문이 끝날 때까지 지난 시간과 보유를 보지 않고 거부한다. opt-out이 `true`면 거부하지 않는다. 가드는 기본으로 켜져 있어 기본 설정에서도 막는다. 정본은 [broker-adapter/18](../broker-adapter/18-fill-recovery.md) §4.8이다.

**활성 조건 / opt-out 배선**:
- `self._order_tracker is None`(또는 `self._trade_service is None`)이면 가드는 **비활성**(허용)이다. reconciler #1950 패턴과 동형으로, tracker 미주입 시 self-check를 생략한다.
- `unrecovered_buy_guard_min_age`(기본 `60.0`)와 `allow_unrecovered_buy_overlap`(계좌 기본, 기본 `false`)은 `RuleEngine` 생성자 인자이며 `RuleEngineManager`를 통해 전파된다. 봇/전략 단위 opt-out은 `RuleEngine.set_unrecovered_buy_overlap(bot_id, allow)`로 등록하며, 미등록 봇은 계좌 기본값을 따른다.

**fail-closed (audit trail 보존, #1302 invariant)**: 가드 활성 중 `OrderTracker.get_open_orders_for` 또는 `get_positions` 조회가 **예외**를 던지면, 가드 게이트는 이를 try/except로 삼켜 허용(silent-pass)하지 **않는다**. 예외는 `_on_order_request`의 catch-all로 전파되어 fail-closed generic `OrderRejectedEvent`로 audit trail이 잠긴다. 정상 DB의 일시적 조회 예외에서도 정상 주문이 보수적으로 reject될 수 있으나(과도 거부 trade-off), #2314 캐스케이드 회피를 외부 검출/통과 완전성보다 우선하는 의도적 안전 선택이다.

### 판정 입력 조회 실패 (#3047)

> 소스: `RuleEngine._on_order_request` (`src/ante/rule/engine.py`)

미복구 매수 가드 뒤, RuleContext를 만들기 전에 엔진은 룰 판정 입력을 조회한다. Treasury에서 `get_summary`·`get_budget(bot_id)`(`bot_id`가 있을 때)·`get_prev_day_snapshot(오늘)`을, TradeService에서 봇 포지션(`get_positions`)과 계좌의 오늘 실현 손익(`get_realized_pnl`)을 읽는다. 오늘은 [계좌의 하루](../core/core.md#계좌의-하루)다. 이 조회는 `buy`·`sell` 모두 수행한다. 최근 체결 주문 수(`count_filled_orders`, [06](06-rule-catalog.md) 「용어 산식」)는 앞의 조회와 시세 조회(#3097)가 모두 실패하지 않은 매수에서, 켜진 `TradeFrequencyRule`이 있는 계층(계좌 룰이면 계좌 범위, 그 전략의 룰이면 전략 범위)만 읽는다.

- **매수 거부**: `side == "buy"`이고 Treasury가 주입되지 않았거나 Treasury 조회 중 하나라도 예외를 던지면 `_build_safe_rejected_event(reason="account_not_ready: treasury_unavailable")`와 `build_not_ready_notification`을 한 건씩 발행하고 룰 평가 없이 return한다. 포지션·실현 손익·최근 체결 주문 수 조회가 예외를 던지면(최근 체결 주문 수는 `bool`이 아닌 0 이상의 `int`가 아니어도) 같은 모양으로 사유가 `account_not_ready: positions_unavailable`이다. 둘 다 실패하면 사유는 `treasury_unavailable`이다.
- **룰 구성과 무관**: 최근 체결 주문 수를 뺀 조회는 계좌·전략에 켜진 룰이 그 값을 읽는지와 상관없이 거부한다. 손실 룰을 하나도 켜지 않은 계좌와 가상 계좌도 조회 장애 동안 매수가 막힌다.
- **사유 토큰은 둘뿐**: 어느 조회가 실패했는지는 사유에 담지 않고 warning 로그로 남긴다. 알림의 중복 묶음 키가 장애 동안 바뀌지 않게 하기 위해서다.
- **매도·정정은 불변**: `side == "sell"`(청산 매도 포함)과 `OrderModifyEvent`는 실패한 값을 `0.0`으로 채워 룰을 평가하고, 최근 체결 주문 수는 조회하지 않는다.
- **실패가 아닌 것**: 조회가 성공했지만 값이 없는 경우(오늘 이전 스냅샷 없음, 봇 예산 없음)와 TradeService 미주입은 지금처럼 `0.0`으로 채우며 거부 사유가 아니다. 오늘 이전 스냅샷이 없거나 그 `total_asset`이 0 이하·비유한이면 일일 손실 판정은 건너뛰고, 계좌에 켜진 `DailyLossLimitRule`이 있을 때만 주문마다 warning 로그(계좌·스냅샷 날짜·값)를 남긴다. 대체 분모는 두지 않는다(한계).

### 시장가 매수 시세 (#3097)

> 소스: `RuleEngine._on_order_request`, `RuleEngine.set_market_price_resolver`, `RuleEngine.aclose` (`src/ante/rule/engine.py`)

`side == "buy"`이고 `order_type == "market"`인 주문은 평가 입력의 현재가를 주입된 시세 조회로 채운다. 운영 조립은 계좌마다 Treasury가 시장가 예약에 쓰는 것과 같은 게이트웨이 현재가 조회(`APIGateway.get_current_price(symbol, account_id=)`)를 `RuleEngineManager.set_market_price_resolver(account_id, resolver)`로 넣는다.

- **조회하지 않는 주문**: 매도(청산·손절 포함), 지정가·`stop_limit`, 정정은 조회하지 않고 [05](05-rule-context.md)의 `current_price`의 뜻대로 채운다.
- **판정 순서**: Treasury 조회가 실패하지 않았을 때만 시세를 조회하고, 그다음 포지션·실현 손익을 조회하고, 그때까지 실패가 없는 매수에서만 최근 체결 주문 수(#3099)를 조회한다. #3047의 실패가 하나라도 있으면 그 거부(`account_not_ready: <토큰>`과 알림)가 이긴다. 그렇지 않고 시세 조회가 실패했으면 룰 평가 없이 `market_buy_quote_unavailable: <상세>`로 거부하고 알림은 내지 않는다.
- **사유**: Treasury가 같은 실패에 쓰는 접두와 같다. 이 사유는 `account_not_ready:` 토큰이 아니다. 거부되면 `OrderValidatedEvent`가 나가지 않아 Treasury는 조회하지 않으므로, 사유는 전략에 한 번만 보인다.

| 실패 | 상세 |
|---|---|
| 시세 조회 미주입 | `resolver not configured` |
| 엔진이 닫힌 뒤 | `engine closed` |
| 시간 초과 | `timeout` |
| 예외 | 예외의 문자열. 비면 예외 타입 이름 |
| 수가 아닌 값·`bool`·0 이하·비유한 값 | `non-finite or non-positive quote <값의 repr>` |

- **시간 제한**: 한 번의 조회를 기다리는 시간은 조회가 시작된 때부터 10초다. 넘으면 그 주문은 `timeout`으로 거부되지만 조회는 취소하지 않는다(취소가 증권사 토큰 발급 요청 도중에 걸리면 재발급 대기로 같은 앱 키의 매도까지 막힐 수 있다). 조회는 뒤에서 끝나 게이트웨이 캐시를 채운다.
- **같은 종목의 진행 중 조회**: 엔진은 종목마다 진행 중인 조회를 하나만 두고, 그동안 같은 종목의 주문은 그 조회에 합류해 남은 시간만 기다린다. 끝난 조회의 결과는 재사용하지 않는다(다음 주문은 새로 조회하고, 보통 캐시에 적중한다). 아무도 기다리지 않는 조회가 예외로 끝나면 warning 로그를 남긴다.
- **종료**: `RuleEngineManager.aclose()`가 모든 엔진의 `aclose()`를 부른다. 엔진은 닫힘 상태가 된 뒤 진행 중인 조회를 취소하고 끝나기를 기다린다. 그 뒤의 시장가 매수는 조회 없이 거부된다. 서버 종료 경로는 봇을 모두 멈춘 뒤, 브로커 연결을 끊기 전에 이를 부른다.

### 보유 종목 시세 (#3102)

> 소스: `RuleEngine._on_order_request` (`src/ante/rule/engine.py`), `Treasury.get_synced_price`·`Treasury.get_last_sync_coverage` (`src/ante/treasury/treasury.py`)

매수의 평가 입력 `unrealized_pnl`([05](05-rule-context.md))은 다음이 모두 맞을 때 봇의 모든 보유 종목을 Treasury의 동기화 시세로 평가한다. 하나라도 아니면 주문 종목의 보유만 `current_price`로 평가하고, 이 판정은 Treasury를 읽지 않는다.

- `side == "buy"`이고, #3047의 실패와 시세 조회(#3097)의 실패가 없다.
- 봇 할당 예산이 0보다 크다.
- 계좌 룰 또는 그 전략의 룰에 켜진 `UnrealizedLossLimitRule`이 있다.

주문 평가 경로는 이 판정을 위해 증권사·게이트웨이를 부르지 않는다. 시장가 매수의 주문 종목만 #3097이 방금 조회한 시세를 쓰고, 그 밖의 종목(지정가 매수의 주문 종목 포함)은 `get_synced_price`의 값을 쓴다. 보유 종목은 종목 코드의 정렬 순서로 판정한다.

| `get_synced_price` | 조건 | 귀결 |
|---|---|---|
| 값 | — | 그 값으로 계산 |
| `SYNCED_PRICE_STALE` | — | 매수 거부 |
| `SYNCED_PRICE_MISSING` | 그 종목이 방금 바뀜(아래) | 평단(그 종목의 미실현 0) |
| `SYNCED_PRICE_MISSING` | 그 밖 | 매수 거부 |

- **방금 바뀜**: `get_last_sync_coverage()`가 `(진입 시각, 다룬 종목)`을 내주고, 그 종목이 다룬 종목에 없고, 포지션의 `updated_at`이 진입 시각보다 뒤(`>`)이고 지금(`clock.now(UTC)`)보다 뒤가 아닐 때만 참이다.
- **시계**: `updated_at`은 SQLite `datetime('now')`가 찍은 UTC 문자열이다. `datetime.fromisoformat`으로 읽고 시간대가 없으면 UTC로 본다. 빈 값·읽지 못하는 값·미래의 값이면 방금 바뀐 것이 아니다. 초 단위로 내려가므로 진입과 같은 초에 바뀐 포지션은 거부 쪽으로 틀린다.
- **실패**: 하나라도 거부 칸이거나, 종목을 정렬 순서로 더하다가 누적 미실현 손익이 유한하지 않게 되면(`+inf`·`-inf`·`NaN`) 룰 평가 없이 `holding_quote_unavailable: <종목>: <상세>`로 거부한다. 종목은 정렬 순서에서 첫 실패이고, 상세는 `SYNCED_PRICE_STALE`·`SYNCED_PRICE_MISSING`·`SYNCED_PRICE_NON_FINITE_VALUATION` 중 하나의 값이다. 값이 유한한 양수가 아니면 그 종목은 `SYNCED_PRICE_MISSING`이다. 누적이 유한하지 않게 되면 그것을 처음 만든 종목에서 `SYNCED_PRICE_NON_FINITE_VALUATION`이다. 알림은 내지 않는다. Treasury의 두 조회가 예외를 내면 그 매수는 preflight 오류의 거부(`OrderRequest preflight error (see logs)`)가 된다.
- **알려진 한계**: 유한하지만 터무니없이 큰 시세(예: 항이 `1e301`)는 거부하지 않는다. 그 항이 다른 종목의 손실을 상쇄할 수 있다(#3140).
- **판정 순서**: 최근 체결 주문 수(#3099) 뒤에 판정한다. #3047의 거부가 이기고, 그다음 `market_buy_quote_unavailable`, 그다음 이 거부다.
- **사유**: `account_not_ready:` 토큰이 아니고 `market_buy_quote_unavailable`과도 다르다. 거부되면 `OrderValidatedEvent`가 나가지 않으므로 사유는 전략에 한 번만 보인다.
- **평단으로 치는 창**: 마지막으로 성공한 동기화가 내부 포지션을 읽은 뒤에 처음 생긴 포지션은 다음 성공한 동기화가 그 종목을 다룰 때까지 평단이다. 동기화가 실패하면 직전 성공의 진입에서 `2 × 동기화 주기`까지다. 보유가 끝까지 오지 않은 동기화([treasury/04](../treasury/04-treasury-interface.md) 「끝까지 오지 않은 보유」)는 실패로 끝나지만 시세와 범위를 고치므로 이 창을 닫는다 — 받은 종목은 그 시세로 평가되고 받지 못한 종목은 거부된다.
- **재시작 직후**: 성공한 동기화가 없으므로, 첫 동기화가 성공할 때까지(보유가 끝까지 오지 않은 동기화가 시세를 준 종목은 그때까지) 이 판정을 타는 매수는 동기화 시세가 필요한 보유 종목(시장가 매수의 주문 종목을 뺀 보유)이 하나라도 있으면 거부된다.

### 총 노출의 입력 (#3955)

> 소스: `RuleEngine._on_order_request` (`src/ante/rule/engine.py`), `Treasury.get_exposure_inputs` (`src/ante/treasury/treasury.py`)

매수의 주문 평가는 `total_exposure`와 `total_asset`을 `get_exposure_inputs`에서만 읽는다. 식과 기한은 [treasury/04](../treasury/04-treasury-interface.md#자산-평가-동기화-계약) 「온전한 짝과 총 노출의 입력」이 정한다.

- **판정할 수 없음**: 까닭이 `RuleContext.exposure_unavailable`에 실리고 `TotalExposureLimitRule`이 총 자산을 보기 전에 거부한다. 조치는 `LOG`라 주문마다의 알림이 없고, Treasury의 기한을 넘긴 동기화의 알림이 까닭을 말한다. 거부가 그 알림보다 먼저일 수 있다. 켜진 `TotalExposureLimitRule`이 없는 매수는 이 까닭으로 막히지 않는다.
- **매도와 정정**: 전처럼 `get_summary`의 값으로 평가하고 기한이 없다.
- **재시작 직후**: 저장된 값의 때를 믿지 않는다. 총 노출 한도를 켠 실전 계좌나 전략의 매수는 첫 온전한 동기화까지 거부된다.
- **예외**: `get_exposure_inputs`가 예외를 내면 preflight 오류의 거부(`OrderRequest preflight error (see logs)`)가 된다.

### 빠진 체결이 있는 동안의 매수 (#4000)

> 소스: `RuleEngine._on_order_request` (`src/ante/rule/engine.py`), `missing_fill` (`src/ante/broker/unfit_fills.py`)

체결에서 셈한 값(보유, 실현 손익, 체결 주문의 수)을 읽는 켜진 규칙이 있으면, 그 계좌의 값에서 빠진 체결이 있음을 알거나 체결 내역을 기한 안에 읽지 못한 동안 그 규칙이 적용되는 매수를 룰 평가 없이 `fills_unsettled: <상세>`로 거부한다. 규칙마다의 범위는 [06](06-rule-catalog.md) 「빠진 체결의 범위」가 정한다. 상태가 겹치면 위의 줄을 적는다.

| 상세 | 상태 | 끝나는 때 |
|---|---|---|
| `held_fill` | 통보가 보류된 주문이 있다([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §5.4) | 온전한 통보의 반영, 체결이 없다는 답, 봇의 삭제 |
| `unseen_day` | 다시 띄우기의 앞 `_LATE_FILL_WINDOW`(`src/ante/trade/order_tracker.py`) 안에 취소되거나 만료된 주문의 이력을 보지 못했거나, 고장이 길어 읽지 못한 채 감시의 창을 지난 주문이 있거나([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §6.3), 이력을 물었으나 아래의 「읽은 폴」이 없다 | 그 날을 본 온전한 폴. 읽은 폴이 없는 것은 첫 읽은 폴 |
| `unowned_fill` | 마지막으로 받은 이력에 번호 없는 체결이 있다(끊긴 목록의 받은 행도 본다) | 그런 행이 없는 온전한 폴, 그 날을 더 묻지 않는 폴 |
| `unanswered_order` | 접수 여부를 모르는 주문이 있다([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §4.8). 보내는 중인 주문은 들지 않는다 | 그 주문이 끝나거나, 추적을 되살린 주문의 행이 보이는 폴(같은 문서 §4.7, §4.8) |
| `history_overdue` | 읽은 폴이 있었고, 마지막 읽은 폴의 시작에서 기한이 지났다 | 다음 읽은 폴의 끝 |
| `reconcile_pending` | 대사가 체결을 다 반영했다고 말할 수 없어 미룬 종목이 있다([trade/03-07](../trade/03-07-position-reconciler.md#대사가-미룬-종목의-표지-4000)). 주인은 그 대사가 맞추던 봇이다 | 까닭이 끝난 뒤 대사가 그 종목을 견줘 같거나, 고치거나, 고치지 않기로 정한 회의 끝 |

- **읽은 폴**: 이력이 끝까지 오고 반영과 모의투자의 메우기와 만료까지 끝난 폴이다. 물을 주문이 없는 폴도 든다.
- **기한**: 동기화 주기(`treasury.sync_interval_seconds`)와 폴 주기 가운데 큰 쪽의 두 배이고 단조 시계로 잰다. 폴러가 없는 계좌와 가상 계좌에는 `history_overdue`가 서지 않는다.
- **보는 때**: 판정 입력을 읽기 전과 룰 평가의 바로 앞이다. 어느 쪽에든 있으면 거부한다.
- **판정 순서**: `account_not_ready`, `market_buy_quote_unavailable`, `holding_quote_unavailable`의 거부가 이기고, 이 거부는 룰 평가보다 앞이다. 그래서 막힐 시장가 매수도 시세를 한 번 묻는다.
- **닿지 않는 것**: 매도, 취소, 정정, 봇과 계좌와 전체의 정지.
- **알림**: 거부 뒤에 「체결을 다 반영하지 못해 매수를 내지 않음」(warning)을 발행한다. 같은 봇은 마지막 발행에서 6시간이 지나야 다시 발행한다. 그 안의 막힘은 사유만 난다.
- **대가**: 계좌의 합을 읽는 규칙이 켜져 있으면 한 봇의 보류가 그 규칙이 적용되는 모든 봇의 매수를 막는다. 전략에 건 거래 빈도도 막는 범위는 계좌다. 스스로 풀리지 않는 보류는 그 봇을 정지하고 지울 때까지 막고, 번호 없는 체결은 우리 것이 아니어도 그 날을 묻는 동안 막는다. 지난 날의 번호 없는 체결은 그 날의 주문의 봇을 지워도 그 날을 묻기를 그치는 때까지 막는다. 다시 띄운 직후 이력이 끝까지 오지 않으면 온전한 폴까지 막힌다. 모의투자의 메우기가 실패하는 동안에는 이력을 읽었어도 `unseen_day`는 이어진다. 접수 여부를 모르는 주문 하나도 그 규칙이 적용되는 매수를, 끝나거나 추적에 붙어 체결이 반영될 때까지 막는다. 규칙을 걸지 않은 기본 설정에서 이 관문이 막는 매수는 없다. 판정이 끝난 뒤에 생긴 상태는 그 매수를 되돌리지 않는다. 한도를 걸지 않은 봇은 막지 않는다. 대사가 고치지 않는 값(실현 손익, 체결 주문의 수)의 규칙도 `reconcile_pending`에 함께 막힌다. 범위의 표를 하나로 두는 대가다. 대사는 적힌 실현 손익을 고치지 않는다. [잠정 보유](../trade/03-07-position-reconciler.md#쉬는-동안의-잠정-보유-3945)가 없는 동안 판 것은 고쳐지지 않은 평단으로 적혀 그 날까지 남는다.
- **기한의 대가**: 마지막 읽은 폴의 시작부터 기한까지(기본 600초)는 지금처럼 판정하므로, 그 사이에 빠진 체결이 있어도 매수가 나갈 수 있다. 그동안 대사가 미룬 종목은 `reconcile_pending`이 막는다. 폴의 실패는 그 앞에 세 번 이어지면 알린다(기본 설정). 동기화 주기를 길게 둔 설정에서는 이 기한도 길다. 총 노출의 입력의 기한과 같은 성질이다. 동기화 주기를 폴 주기 이하로 두면 기한은 폴 주기의 두 배라, 한 번의 실패나 오래 걸리는 폴로도 잠깐 막힐 수 있다. 증권사가 되살아나도 물러난 폴이 돌 때까지 더 막힌다(길면 480초). 이력이 영영 읽히지 않으면 그 규칙들의 매수는 영영 막힌다. 알림이 이어지고, 이 관문은 매도와 취소를 막지 않는다.

폴의 끝마다 이 관문과 [대사](../trade/03-07-position-reconciler.md#체결을-다-반영했다고-말할-수-없는-종목-3958)가 읽은 것으로 치는가. 대사의 것은 「기동 뒤 이력을 물었으나 온전히 읽은 적이 없고」가 풀리는가다. 둘이 다른 줄에서는 관문만 더 막는다. 한 번 읽은 뒤의 대사는 이 기한을 기다리지 않고 마지막 이력으로 쉬며, 그때는 번호 없는 체결만 있는 목록도 읽은 것으로 친다. 따로 묻는 조회의 실패는 본 조회가 읽은 폴을 무르지 않는다. 물을 주문이 없는 폴도 읽은 폴이지만, 고장이 길어 읽지 못한 채 감시의 창을 지난 주문은 그 앞에서 보류되므로 그 주문의 범위는 `unseen_day`가 막는다.

| 폴의 끝 | 관문 | 대사 |
|---|---|---|
| 온전함 | 읽음 | 읽음 |
| 물을 주문이 없음 | 읽음 | 읽음 |
| 온전하나 지난 날을 따로 묻는 조회가 실패함 | 읽음 | 읽음 |
| 온전하나 접수 여부를 모르는 주문의 날을 따로 묻는 조회가 실패함([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §4.7) | 읽음 | 읽음 |
| 모의투자의 메우기의 실패 | 아님 | 읽음 |
| 만료의 저장의 실패 | 아님 | 읽음 |
| 반영의 예외 | 아님 | 아님 |
| 번호 없는 체결만 있는 목록 | 아님 | 아님 |
| 끊긴 목록, 요청의 실패, 해석 오류 | 아님 | 아님 |

알려진 한계. 아래의 체결은 빠져 있어도 막지 않는다.

| 한계 | 드러내는 것 |
|---|---|
| 무시한 다른 날의 행 | 대사. 봇이 없는 계좌에서는 대사가 돌지 않아 드러나지 않는다 |
| 보류한 채 봇을 지운 뒤, 보류한 행이 사라진 채 다시 띄운 뒤 | 대사 |
| 모의투자의 메우기가 건너뛰는 초과분 | 다음 날의 이력, 대사 |
| 증권사의 이력에 아직 오지 않은 당일의 체결 | 뒤의 폴 |
| 다시 띄우기의 `_LATE_FILL_WINDOW`보다 앞에 취소되거나 만료된 주문의 못 본 체결 | 대사 |
| 겹친 것인지 모르는 정정의 작은 쪽([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §5.3) | 「정정한 주문의 체결이 겹쳐 보임」의 알림 |
| 번호를 끝내 모르고 원주문번호도 빈 정정의 체결(같은 문서 §6.5) | 「정정한 주문의 번호를 모름」의 알림 |
| 증권사의 앱에서 정정한 지정가 아닌 주문의 체결(같은 문서 §6.5) | 스톱지정가는 「스톱지정가와 맞아떨어지는 모르는 체결」의 알림, 시장가는 대사 |
| 그 날을 더 묻지 않게 된 번호 없는 체결 | 묻는 동안의 목록 조회의 알림, 대사 |
| 읽은 폴의 뒤 이력의 실패나 끊김이 이어지는 동안의 체결. 기한의 앞에서만이다 | 되살아난 폴. 세 번 이어지면 「체결 내역을 읽지 못함」의 알림, 끊긴 목록이면 목록 조회의 알림 |
