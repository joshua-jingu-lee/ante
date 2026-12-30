# Treasury 모듈 세부 설계 - Treasury 인터페이스

> 인덱스: [README.md](README.md)

# Treasury 인터페이스

### 생성자

정의: `ante.treasury.treasury.Treasury` (코드가 정본이다).

기본값: `currency` = `"KRW"`, `buy_commission_rate` = `0.00015`, `sell_commission_rate` = `0.00195`. 두 요율은 생성자의 기본값이고, 새 계좌의 요율은 [0이다](../broker-adapter/06-broker-presets.md).

- `account_id`: 이 Treasury가 관리하는 계좌의 ID. 이벤트 필터링 및 DB 데이터 격리에 사용된다.
- `currency`: 계좌의 시장의 통화([금액의 표시](../core/core.md#금액의-표시)).
- `buy_commission_rate`, `sell_commission_rate`: 매수와 매도의 수수료율. `filled_value`에 곱한다.
- `bot_status_checker`: 봇의 현재 상태를 조회하는 콜백. 주입 시 `allocate()`·`deallocate()` 호출 전 봇이 정지 상태인지 검증하여, 실행 중인 봇의 예산을 바꾸는 실수를 방지한다. 삭제 중이거나 삭제가 멈춘 봇도 `TREASURY_BOT_NOT_STOPPED`로 거부하고, 그 문구는 다시 삭제하라고 안내한다. 서버가 주입하는 콜백은 계좌마다 하나이고, 봇이 없으면 `BOT_NOT_FOUND`, 그 계좌의 봇이 아니면 `VALIDATION_ERROR`의 예외를 올린다 — Treasury는 그 예외를 그대로 전하며 차이가 0인 `update_budget()`도 같다. IPC `treasury.allocate`·`treasury.deallocate`와 결재 `budget_change`는 Treasury를 부르기 전에 같은 확인(`ante.bot.manager.require_budget_target`)을 거친다. 별도로 `set_bot_status_checker()` 메서드로도 주입 가능.

### 퍼블릭 메서드

공개 메서드: `src/ante/treasury/treasury.py`의 `Treasury`(시그니처와 설명은 소스의 독스트링이 정본이다).

`set_account_balance(balance)` 입력 invariant: balance는 finite이며 `>=0`. CLI `ante treasury set-balance`도 같은 invariant를 검증한다.

### Reserve 정책 (`_on_order_validated`)

`OrderValidatedEvent` 수신 시 Treasury가 자금을 잠그는지 여부는 주문 종류에 따라 다르다.

| `side` | `order_type` / `price` | 낼 때의 동작 | 비고 |
|--------|------------------------|---------------|------|
| `buy` | `limit`, `stop_limit` (price 명시) | `reserve_for_order(...)` 호출 후 `OrderApprovedEvent(reserved_amount>0)` 발행 | `quantity * price * (1 + buy_commission_rate)` 만큼 잠금 (기존 산식). |
| `buy` | `market` + `price=None` | account-scoped quote resolver 호출 → reserve 산정 후 `OrderApprovedEvent(price=None, reserved_amount>0)` 발행 | resolver 가 반환한 현재가에 `market_order_reserve_buffer_rate` 와 `buy_commission_rate` 를 함께 반영해 보수적으로 잠근다. resolved quote 는 `OrderApprovedEvent.price` 에 넣지 않고 reserve estimate 로만 사용한다. resolver 미주입/예외 시 terminal `OrderRejectedEvent(reason="market_buy_quote_unavailable: ...")` 로 종료. |
| `buy` | `market` (price 명시) | `reserve_for_order(...)` 호출 후 `OrderApprovedEvent(reserved_amount>0)` 발행 | 기존 산식 (`quantity * price * (1 + buy_commission_rate)`). |
| `sell` | 모든 타입 | 자금 잠금 없이 즉시 `OrderApprovedEvent(reserved_amount=0.0)` | 매도는 보유 포지션 기반이므로 reserve 대상이 아님. |

**같은 `order_id`의 재예약 (#2775)**: `reserve_for_order`는 그 `order_id`의 예약 항목이 남아 있으면 예산·예약 표·DB를 바꾸지 않고 `DuplicateReservationError`(`ValueError`의 하위 클래스)로 거부한다. `_on_order_validated`는 그런 이벤트를 오류 로그만 남기고 승인·거부 이벤트 없이 버린다 — 거부를 내면 같은 id의 살아 있는 첫 주문이 종결되고, 승인을 다시 내면 중복 제출된다. 이미 예약 항목이 있는 id면 계좌 준비성 게이트보다 먼저 버리므로 준비되지 않은 계좌의 거부도 나가지 않는다. 시장가 매수의 기준가 조회를 기다리는 사이 같은 id가 먼저 예약한 경우도 예약 메서드의 거부로 같게 버린다. 유계 한계: 주문이 종결돼 예약 항목이 빠진 뒤 같은 id가 다시 오면 감지하지 못한다.

**매수 `stop_limit`의 예약 (#3867)**: 낼 때 지정가로 잡는다. 조건 가격은 산식에 들지 않고, 모자라면 지정가처럼 거부한다. 푸는 길도 지정가의 것 그대로다. `stop`은 규칙 엔진이 앞에서 거부해 여기에 닿지 않는다.

| 때 | 예약 |
|---|---|
| 접수의 분명한 실패 | 푼다 |
| 접수 여부 미상 | 그대로 묶인다. 봇의 정지와 재기동도 풀지 않는다. 그 주문을 끝낸 뒤([18 §4.7](../broker-adapter/18-fill-recovery.md)) 만료 회수가 풀고, 봇의 삭제는 바로 푼다. 실패의 통보 없이 모르게 된 주문은 [03](03-treasury-model.md)의 「취소/실패」의 대가다 |
| 취소 | 푼다. 정산을 기다리는 체결분만 남고, 그 정산이 지출로 옮긴다. 보류는 [18 §5.4](../broker-adapter/18-fill-recovery.md) |
| 취소가 접수된 뒤에 관측된 체결 | 이미 풀렸으므로 가용에서 바로 뺀다 |
| 발동과 체결 | 체결분을 지출로 옮긴다. 전량이면 남은 것을 푼다 |
| 장이 끝남, 접수 뒤의 거부, 밖에서의 취소 | 그대로 묶인다. 다음 날 추적기가 만료로 적은 뒤([18 §8](../broker-adapter/18-fill-recovery.md)) 만료 회수가 푼다 |
| 제출 앞의 대기에서 정지가 끊음 | 푼다 |
| 보내기 전에 적지 못한 매수([18 §4.5](../broker-adapter/18-fill-recovery.md#45-제출-기록-2998)) | 푼다. 증권사에 나가지 않았다 |
| 추적 기록의 저장 실패 | 그 주문을 끝낸 뒤에도 묶인다. 끝낸 뒤의 봇의 정지나 봇의 삭제가 푼다. 제출의 처리가 끝난 뒤, 그 주문을 끝내기 앞에 정지했으면 끝낸 뒤 만료 회수가 푼다 |
| 재기동 | 그대로다. 추적기의 열린 주문과 짝이 맞는다 |
| 정지에서 취소가 실패 | 열린 주문이므로 남는다 |
| 봇의 삭제 | 열린 주문이 남았으면 환수하지 않고 멈춘다. |

**시장가 매수 quote resolver invariant (#1333)**:

- 시장가 매수 (`order_type="market"`, `price=None`) 는 즉시 실행 주문이므로
  제출 전 자금을 잠가야 한다.
- Treasury 는 account-scoped resolver
  (`Callable[[str], Awaitable[float]]`) 를 통해 현재가를 조회한다. 기본 경로는
  `APIGateway.get_current_price(symbol, account_id=...)` 이며 `_init_gateway()`
  끝에서 `TreasuryManager.set_order_reserve_price_resolver` 로 후속 주입된다.
  자산 평가 sync 용 `start_sync(price_resolver=...)` 와는 **별도 객체** 다.
- reserve 산식 (Decimal 정밀도):

  ```text
  reserve_basis = quantity * quote * (1 + market_order_reserve_buffer_rate)
  commission_estimate = reserve_basis * buy_commission_rate
  total_reserve = reserve_basis + commission_estimate
  ```

  Decimal 연산 결과는 `OrderApprovedEvent.reserved_amount` / Treasury budget 의
  float 경계에서만 `float` 로 변환한다 (기존 commission/budget float 계약과 일관).
- resolved quote 는 reserve estimate 일 뿐 주문 가격이 아니다. Treasury 는
  `OrderApprovedEvent.price` 를 `None` 그대로 유지하며, BrokerAdapter 는 시장가
  주문 계약을 그대로 사용한다 (본문은 [broker-adapter/08 「order-cash 주문 바디 계약」](../broker-adapter/08-kis-domestic-adapter.md#order-cash-주문-바디-계약-2344)).
- resolver 미주입 또는 resolver 호출이 예외를 raise 하면 Treasury 는 broker
  호출 전 terminal `OrderRejectedEvent(reason="market_buy_quote_unavailable: ...")`
  를 발행한다. EventBus handler 예외로 삼키면 안 된다.
- `market_order_reserve_buffer_rate` 는 Account-level 정책 (`Account` 필드,
  cold-path) 이며 broker_config 에 들어가지 않는다. 기본값은 BrokerPreset 이
  제공한다 ([`BROKER_PRESETS`](../account/03-data-model.md#broker_presets)의 표).

**시장가 매수 shortfall 정산 invariant (#1333)**:

- `OrderFilledEvent` 수신 시 Treasury 는 실제 체결 비용
  (`event.price * event.quantity + event.commission`) 으로 정산한다.
- `actual_cost <= reserved_amount` 면 잔여 reserve 를 `available` 로 환수한다.
  정산을 기다리는 같은 주문의 다른 체결의 비용은 남긴다.
- `actual_cost > reserved_amount` 면 초과분을 `available` 에서 추가 차감한다 —
  결과적으로 `available` 이 음수가 될 수 있다. 음수는 정상 운영 상태가 아니지만
  시장가 매수의 가격 변동을 정확히 정산하기 위해 허용한다. 다음 매수 reserve 가
  거부되는 것은 자연스러운 결과 (insufficient funds) 다.
- shortfall이 허용 오차([03 「BotBudget 필드」](03-treasury-model.md#botbudget-필드))를 넘으면 `logger.warning("market_order_reserve_shortfall: ...")` 가
  남고, 별도 EventBus 이벤트는 신설하지 않는다 (Stop Condition 명시).

### 자산 평가 동기화 계약

`start_sync`는 `Account.trading_mode`에 따라 자산 평가 소스를 분기한다.
`trading_mode`는 계좌 생성 후 불변인 Account 속성이며, Treasury는 이 값을 변경하지 않는다.

| 모드 | `broker` | 평가 소스 | 외부 보유종목 | 설명 |
|------|----------|-----------|--------------|------|
| `live` | 필수 | `BrokerAdapter.get_account_balance()` + `BrokerAdapter.get_positions()` | 브로커 포지션과 Trade 포지션 대조로 산정 | 실계좌/모의투자 브로커 상태를 신뢰한다 |
| `virtual` | `None` 허용 | `PositionHistory` + `price_resolver` | 항상 0 | Ante 주문만 존재하므로 Trade DB가 포지션 SSOT다 |

Virtual 모드에서 Treasury는 포지션을 소유하지 않는다. `PositionHistory`에서
`Treasury.account_id`에 속한 미청산 포지션을 조회하여 다음 값만 계산한다.

```text
purchase_amount = SUM(avg_entry_price * quantity)
eval_amount     = SUM(current_price * quantity)
external_*      = 0
```

`current_price`는 `price_resolver(symbol)`로 조회한다. 조회 실패 또는
`price_resolver` 미주입 시 `avg_entry_price`를 fallback으로 사용할 수 있다.
이 fallback은 평가액을 0으로 만들지 않기 위한 보수적 동작이며, 정확한 평가를 위해
서버 초기화 시 Gateway/DataProvider 기반 `price_resolver`를 주입하는 것을 기본 경로로 둔다.

초기화 순서는 다음을 따른다.

1. AccountService가 계좌를 로드한다.
2. Trade 모듈(주문 추적기 포함)이 준비된다.
3. TreasuryManager가 주문 추적기를 주입받아 계좌별 Treasury를 생성하고 초기화한다.
4. Broker/Gateway가 준비된다.
5. 각 계좌의 `trading_mode`에 따라 `start_sync`를 호출한다. Virtual 계좌에는 Gateway 기반 `price_resolver`를 넘긴다.

전체 기동 순서는 [core.md 「시스템 초기화 순서」](../core/core.md#시스템-초기화-순서)를 따른다.

상세 배경은 [09-virtual-asset-sync.md](09-virtual-asset-sync.md)를 참조한다.

**동기화 시세 (#3103)**: Treasury는 잔고 동기화가 받은 종목별 현재가를 받은 시각(`clock.monotonic()`)과 함께 메모리에만 두고 `get_synced_price`로 내준다. DB에는 저장하지 않으며, 이 표에 값을 쓰는 것은 동기화뿐이다(체결 이벤트의 체결가는 쓰지 않는다).

- 값의 검사: `int`·`float`이고 `bool`이 아니며 유한하고 0보다 큰 값만 기록한다. 검사는 예외를 내지 않는다. Virtual에서 받은 시세가 유한한 실수가 아니면 그 종목만 `avg_entry_price`로 평가하고 동기화는 계속하며, 평가액·매입 금액의 합계가 유한하지 않으면 그 동기화는 실패한다([09](09-virtual-asset-sync.md#채택된-해결-방향)).
- Live: `get_positions()`가 성공한 직후 응답의 전 종목(외부 보유 포함)의 `current_price`를 기록한다.
- Virtual: 미청산 포지션의 종목마다 `price_resolver` 조회가 성공해 검사를 지난 값만 기록한다. `avg_entry_price`로 대신한 평가액의 값은 시세로 기록하지 않는다.
- 동기화가 값을 준 종목은 기존 값과 시각을 덮는다. 다뤘지만 값을 주지 못한 종목의 옛 값은 시각과 함께 남는다.
- 동기화가 끝까지 성공하면 그 동기화가 다루지 않은 종목의 값을 지운다. 동기화가 실패하면 아무것도 지우지 않는다. 다만 보유가 끝까지 오지 않은 동기화는 받지 못한 종목의 값을 지운다(아래).
- 낡음: 받은 뒤 동기화의 기한(`2 × interval_seconds`)을 넘은 값은 `SYNCED_PRICE_STALE`이다. 기한의 정의는 이것 하나이고, 아래의 동기화의 범위와 총 노출의 입력과 기한을 넘긴 동기화의 알림이 같은 것을 쓴다. 동기화 루프는 동기화가 끝난 뒤에 자므로, 성공이 이어져도 간격은 주기보다 길다.
- `start_sync`가 불린 적이 없거나 보관한 주기가 위 값의 검사를 지나지 못하면 늘 `SYNCED_PRICE_MISSING`이다.
- 평가액·요약·`BalanceSyncedEvent`의 계산은 이 표와 무관하다.

**끝까지 오지 않은 보유 (#3933)**: 끝까지 오지 않은 보유의 목록으로는 지우거나 끝내는 판정을 하지 않고, 평가의 입력은 받은 행으로 고친다. 해외에서는 잔고의 조회가 먼저 실패하면 고치지 않는다([broker-adapter/09](../broker-adapter/09-kis-overseas-adapter.md#잔고와-보유)의 한계).

- 평가의 입력: 받은 종목의 시세, 동기화가 다룬 종목의 범위(아래), 외부 보유의 평가액과 매입 금액. 받은 행이 보유의 전부인 것처럼 고친다. 그래서 받지 못한 종목은 시세가 없고(미실현 손실 한도를 켠 봇의 매수는 거부된다), 받지 못한 외부 보유는 빠져 총 노출이 크게 셈된다.
- 하지 않는 것: 이 동기화는 포지션, 주문, 예약을 고치지 않는다. 대사가 하는 일은 [broker-adapter/15](../broker-adapter/15-reconciliation.md)가 정한다. 마지막으로 성공한 동기화의 시각을 바꾸지 않고 `BalanceSyncedEvent`를 내지 않으며, 그 회는 `IncompleteListError`로 끝난다.
- 다음 쪽이 있다고 밝힌(`tr_cont`가 `F`나 `M`) 응답의 연속 키가 문자열이 아니어서 이어 받지 못하면 받은 행을 평가에도 쓰지 않는다. 요청이 실패한 동기화와 같다. 끝을 밝히지 않은 응답은 뒤의 키가 문자열이 아니어도 받은 행으로 평가를 고친다.
- 한 종목이 두 번 나온 목록은 끝까지 왔든 아니든 종목, 수량, 평단이 모두 같은 행을 되풀이로 보고 하나로 센다. 하나라도 다르면 그 행들을 더해 평가하고 동기화를 쉬지 않는다(대사는 쉰다, [broker-adapter/15](../broker-adapter/15-reconciliation.md)). 매수의 총 노출에서는 그 외부 종목을 빼지 않는다(아래의 셈). 수량 0의 행은 버린 뒤에 견준다.

**성공한 동기화의 범위 (#3102)**: 동기화는 진입할 때 단조 시각(`clock.monotonic()`)과 벽시계 시각(`clock.now(UTC)`)을 잡고, 위 정리 바로 뒤에 그 둘과 다룬 종목의 집합을 메모리에 보관한다. `get_last_sync_coverage`가 이것을 내주고, 규칙 엔진이 방금 바뀐 보유 종목을 가르는 데 쓴다([rule-engine/07](../rule-engine/07-rule-engine-core.md) 「보유 종목 시세 (#3102)」).

- 다룬 종목: Live는 `get_positions()` 응답의 전 종목과 그 동기화가 읽은 계좌 내부 포지션의 종목의 합집합, Virtual은 내부 포지션의 종목이다. 내부에는 있고 응답에는 없는 종목도 다룬 종목이다.
- 낡음: 진입 단조 시각에서 동기화의 기한이 지나면 `None`이다. 벽시계 시각은 포지션의 `updated_at`과 비교하는 데만 쓴다.
- 정리 전에 실패한 동기화는 시세를 기록했어도 범위를 바꾸지 않는다. 옛 범위가 낡음으로 닫히므로 막는 쪽으로 틀린다. 동기화의 소요 시간이 주기에 가까워지면 범위가 갱신되기 전에 낡아 같은 쪽으로 틀린다.
- `start_sync`(루프를 새로 띄울 때)와 `stop_sync`는 범위를 지운다. 범위는 DB에 저장하지 않으며, 복원되는 `last_synced_at`과 무관하다.

알려진 한계는 [09-virtual-asset-sync.md](09-virtual-asset-sync.md#동기화-시세의-알려진-한계-3103)에 둔다.

**온전한 짝과 총 노출의 입력 (#3955)**: 계좌의 합계(총 자산, 보유 평가액, 매입액)는 잔고의 요청에서, 외부 평가액은 보유의 요청에서 온다. 실전의 동기화가 잔고와 매수 가능 금액과 보유의 요청, 내부 포지션의 조회를 모두 끝내 외부 평가액을 적을 때, 그 동기화가 받은 합계를 진입 단조 시각과 함께 짝으로 둔다. 짝은 메모리에만 있고 `start_sync`와 `stop_sync`가 지우지 않는다. 보유가 끝까지 오지 않아 받은 행으로 외부 평가액을 고친 동기화도 짝을 둔다. 짝을 둔 뒤의 저장이나 발행이 실패해도 짝은 남는다. 해외는 잔고의 조회가 보유까지 읽으므로, 거기서 보유가 끝까지 오지 않으면 짝을 새로 두지 않고, 이어지면 앞의 짝의 기한이 지난 뒤 총 노출 한도를 켠 매수가 거부된다(막는 쪽).

`get_exposure_inputs`가 매수의 총 노출의 입력을 내준다.

| 계좌와 때 | 총 노출 | 총 자산 |
|---|---|---|
| 실전, 짝의 진입에서 동기화의 기한 안 | 지금의 보유 평가액과 짝의 보유 평가액 가운데 큰 쪽에서 외부 평가액(아래의 셈)을 뺀 값 | 지금의 총 자산과 짝의 총 자산 가운데 작은 양수. 둘 다 양수가 아니면 지금의 값 |
| 실전, 짝이 없거나 기한이 지났거나 주기가 유한한 양수가 아니거나 값이 유한하지 않음 | 판정할 수 없는 까닭을 준다 | 왼쪽과 같다 |
| 가상 | 지금의 값. 기한이 없다 | 지금의 값 |

- 마지막 동기화가 온전하면 지금의 합계와 짝의 합계가 같다.
- 외부 평가액의 셈 (#4000): 동기화가 외부로 본 종목마다의 평가액을 메모리에 두고, 매수의 입력을 줄 때 지금 계좌의 포지션(`PositionHistory`의 메모리)에 있는 종목의 외부 평가액(양수인 것)을 외부 평가액의 합에서 뺀다. 보류가 풀린 종목이 다음 동기화까지 매수의 판정에서 외부로 남지 않는다. 값이 다르게 두 번 온 종목(#3958)도 같이 뺀다. 얼마가 외부인지 모르므로, 그 목록이 이어지는 동안 총 노출이 그 종목의 평가액까지 크게 셈될 수 있다. 총 노출은 이 셈으로 커지기만 하고, 요약과 스냅샷의 외부 평가액은 그대로다.
- 알려진 한계: 마지막 온전한 동기화 뒤에 외부 보유와 봇의 보유가 함께 바뀌었고 그 뒤의 동기화가 합계만 받았으면 총 노출이 실제보다 작게 셈될 수 있다. 동기화의 기한에서 끝난다.
- 알려진 한계: 동기화 한 번이 주기의 절반에 가깝게 걸리면 성공이 이어져도 기한이 잠깐 지날 수 있다. 막는 쪽이다. 요청 하나의 일시적인 실패도 다음 동기화가 끝날 때까지 총 노출 한도를 켠 매수를 막을 수 있다.

**기한을 넘긴 동기화의 알림 (#3955)**: 실전의 동기화 루프는 동기화 한 번이 끝날 때와 다음 동기화를 시작하기 앞에, 그 동기화 앞의 짝의 진입과 루프의 시작 가운데 늦은 쪽에서 동기화의 기한이 지났는지 본다. 지났으면 「잔고 동기화가 기한을 넘김 — 직접 확인 필요」를 낸다. 동기화가 이어서 실패한 때도, 성공했지만 오래 걸린 때도 같다. 기한 안의 실패는 로그만 남긴다. 이 알림은 계좌마다 6시간에 한 번이고, 넘긴 채 이어지면 6시간마다 다시 낸다. 알린 뒤 지금의 짝이 기한 안이면 「잔고 동기화 회복」을 한 번 낸다. 발행의 실패는 루프를 끝내지 않는다.

- 알려진 한계: 회복을 알린 뒤 다시 기한을 넘기면, 앞의 알림에서 6시간이 지날 때까지 매수가 거부돼도 알리지 않는다.
- 알려진 한계: 서버를 띄운 뒤 첫 온전한 동기화가 오기 전의 거부는 루프의 시작에서 기한이 지나야 알린다.

**매수가능액 동기화 규약 / write-path (#2384)**: Live 모드 잔고 동기화(`_do_sync`)는 `purchasable_amount`를 다음 단일 write-path로 갱신한다.

1. `get_account_balance()`를 호출하고 그 결과를 `sync_balance()`로 반영한다. `get_account_balance()` 반환 dict에는 `purchasable_amount` 키가 더 이상 없으므로(#2384, broker-adapter 참조), `sync_balance()`는 `purchasable_amount`를 **읽지 않는다**.
2. 이어서 계좌 대표 매수가능액 산출을 위해 `BrokerAdapter.get_buyable(대표 종목, 시장가)`(대표 종목은 어댑터의 `purchasable_probe_symbol`)를 **cycle당 1회만** 호출하고, 그 `order_buyable_amount`를 `self._purchasable_amount`에 **단일 주입**한다(`BalanceSyncedEvent` 발행 전). 종목별 N회 조회·종목별 수량 소비는 하지 않는다(모의 rate-limit 안전; 시장가 probe의 수량 필드는 계좌수준 의미 없음).
3. `get_positions()` 등 나머지 동기화 단계는 기존과 동일하다.

Virtual 모드(`_do_sync_virtual`)는 브로커 호출이 없으므로 `purchasable_amount`는 직전 동기화 값/0을 유지한다(get_buyable 미호출).

### 프로퍼티

프로퍼티: `src/ante/treasury/treasury.py`의 `Treasury`(타입은 소스가 정본이다). `account_balance`(계좌 잔고)와 `unallocated`(미할당)의 뜻은 [03-treasury-model.md 「미할당의 산식」](03-treasury-model.md#미할당의-산식-3092)이 정한다.

### get_summary() 반환값

키: `src/ante/treasury/treasury.py`의 `Treasury.get_summary`(설명은 소스의 독스트링이 정본이다). `purchasable_amount`가 결제일을 반영하지 않는다는 것은 [08-kis-domestic-adapter.md](../broker-adapter/08-kis-domestic-adapter.md#inquire-psbl-order-tr-id바디응답-계약-2384)의 「결제일(T+2) 비반영」이 소유한다.
