# API Gateway 모듈 세부 설계

> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/gateway/` 를 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) API 관리, [broker-adapter/README.md](../broker-adapter/README.md) BrokerAdapter 인터페이스, [account/README.md](../account/README.md) Account 모델

## 개요

API Gateway는 **증권사 API 호출을 중앙에서 관리하는 요청 중개 계층**이다.
복수 봇이 같은 증권사 API를 호출할 때, rate limit 준수·요청 캐싱·큐잉을 통해
API 호출을 최적화하고 안정적인 거래 실행을 보장한다.

Account 모델 도입에 따라, 단일 BrokerAdapter가 아닌 **AccountService를 통해 계좌별 BrokerAdapter를 라우팅**한다. 모든 주문·조회 요청은 `account_id`를 기반으로 올바른 브로커 인스턴스를 선택한다.

**주요 기능**:
- **Rate Limiter**: 계좌마다 하나의 공통 상한(기본 1초 창에 3회, 증권사·실전·모의를 가리지 않는다). 증권사별 한도는 브로커 어댑터가 따로 지킨다([07](../broker-adapter/07-kis-base-adapter.md))
- **Response Cache**: 계좌별 네임스페이스로 동일 데이터 요청 중복 호출 방지 (시세 데이터 등)
- 주문과 조회는 계좌의 한도 앞에서 같은 줄을 서고, 차례는 [07](../broker-adapter/07-kis-base-adapter.md#요청의-줄-4010) 「요청의 줄」이 정한다

## 설계 결정

### Rate Limiter

> 소스: [`src/ante/gateway/rate_limiter.py`](../../../src/ante/gateway/rate_limiter.py)

슬라이딩 윈도우 방식. 복수 봇의 동시 요청은 `src/ante/core/request_line.py`의 `RequestLine`으로 줄을 선다. 계좌마다 독립 인스턴스를 두되 설정은 모든 계좌에 같다(`rate_config`, 서버는 기본값을 쓴다). 캐시에 맞은 조회는 한도를 쓰지 않는다. 게이트웨이를 거치지 않는 호출(자금 동기화·체결 폴링·대사·자동 복구·종목 동기화·IPC `broker.*`·데몬 없이 도는 CLI의 직접 연결 등)은 어댑터의 한도만 지난다.

필드: `src/ante/gateway/rate_limiter.py`의 `RateLimitConfig`(소스가 정본이다).

공개 메서드: `src/ante/gateway/rate_limiter.py`의 `RateLimiter`(시그니처와 설명은 소스의 독스트링이 정본이다).

**계좌별 Rate Limiter 조회**:

```python
def _get_rate_limiter(self, account_id: str) -> RateLimiter:
    if account_id not in self._rate_limiters:
        self._rate_limiters[account_id] = RateLimiter(self._default_rate_config)
    return self._rate_limiters[account_id]
```

**근거**:
- 한 계좌의 호출 폭주가 다른 계좌를 막지 않는다
- 증권사별 한도는 어댑터가 소유한다(게이트웨이의 한도는 증권사·거래 모드를 보지 않는다)

### Request Queue — 우선순위 기반 요청 스케줄링

> 소스: [`src/ante/gateway/queue.py`](../../../src/ante/gateway/queue.py)

`APIGateway`는 이 큐를 쓰지 않는다(내보내기만 한다).

`asyncio.PriorityQueue` 기반. 동일 우선순위 시 FIFO 보장.

**요청 우선순위**: `src/ante/gateway/queue.py`의 `RequestPriority`(소스가 정본이다).

필드: [`APIRequest`](../../architecture/generated/dataclass-fields.md#apirequest) (코드에서 생성된다).

공개 메서드: `src/ante/gateway/queue.py`의 `RequestQueue`(시그니처와 설명은 소스의 독스트링이 정본이다).

### Response Cache — 동일 요청 중복 호출 방지

> 소스: [`src/ante/gateway/cache.py`](../../../src/ante/gateway/cache.py)

TTL 기반 응답 캐시. 동일 시세 조회 등 중복 API 호출을 방지한다. **캐시 키에 `account_id`를 네임스페이스로 포함**하여 계좌별로 캐시를 분리한다. 봉은 예외다. 키가 계좌 대신 거래소로 나뉘고(`ohlcv:{exchange}:{symbol}:{timeframe}:{limit}`), 같은 거래소의 봉을 읽는 계좌끼리 나눠 쓴다.

**캐시 키 형식**: `{account_id}:{endpoint}:{symbol}` (예: `acc-001:price:005930`)

**엔드포인트별 TTL**: `src/ante/gateway/gateway.py`의 `APIGateway`의 `get_current_price`·`get_ohlcv`·`get_account_balance`·`get_positions`가 `ResponseCache.set`에 넘기는 `ttl`(소스가 정본이다).

공개 메서드: `src/ante/gateway/cache.py`의 `ResponseCache`(시그니처와 설명은 소스의 독스트링이 정본이다).

**근거 — 복수 봇 동일 종목 모니터링 시나리오**:
- 봇A와 봇B가 같은 종목 시세를 요청 → 캐시 TTL 안에서는 한 번만 API 호출
- 주문/체결은 캐싱하지 않음 (항상 최신 상태 필요)
- 잔고/포지션도 TTL 동안 캐싱 — 체결 이벤트 수신 시 해당 account_id 범위 내 `invalidate()` 호출

### APIGateway — 통합 게이트웨이 클래스

> 소스: [`src/ante/gateway/gateway.py`](../../../src/ante/gateway/gateway.py)

증권사 API 호출 중앙 관리. `AccountService`, `EventBus`, `RateLimiter`, `ResponseCache`를 조합한다.

**생성자 파라미터**:
- `account_service: AccountService` — 계좌 서비스 (계좌별 BrokerAdapter 조회)
- `eventbus: EventBus` — 이벤트 버스
- `rate_config: RateLimitConfig | None` — rate limit 설정 (기본: max_requests=3, window_seconds=1). 모든 계좌에 같이 쓴다

**브로커 라우팅**:

정의: `ante.gateway.gateway.APIGateway._get_broker` (코드가 정본이다).

공개 메서드: `src/ante/gateway/gateway.py`의 `APIGateway`(시그니처와 설명은 소스의 독스트링이 정본이다).

**주문 처리 라우팅**: `OrderApprovedEvent`를 받으면 가상 실행기가 끝낸 표지(`_virtual_handled`)가 있거나 조회한 계좌의 `trading_mode`가 `TradingMode`의 값이고 LIVE가 아니면 제출하지 않으며(아래 "Virtual 주문 라우팅"), 남은 주문은 `event.account_id`의 BrokerAdapter에 제출한다. `stop_limit`이면 조건 가격도 함께 넘긴다(아래 「스톱지정가의 제출」). 제출 직전에 봇의 관문(삭제로 가거나 목록에 없는 봇이면 거부 — [bot/03-design-decisions.md](../bot/03-design-decisions.md) 「나가는 것의 판정」)을 지난다 — 발행하는 이벤트는 아래 "이벤트 연동"의 표를 따른다.

정의: `ante.gateway.gateway.APIGateway._on_order_approved` (코드가 정본이다).

### Virtual 주문 라우팅 — broker 미경유 (#2396 R1, normative)

> 계약 확정: #2396. 라우팅 정합 구현은 #2398(축 ii). 본 절은 스펙 계약만 정의한다.

가상(`trading_mode=VIRTUAL`) 계좌 주문은 **`VirtualExecutor`**(`src/ante/bot/providers/virtual.py`)가 `OrderApprovedEvent`를 priority=60으로 구독해(APIGateway의 50보다 먼저 돈다) **즉시 가상 체결**한다(`broker.place_order` 미경유). APIGateway는 **LIVE 계좌만** broker.place_order를 호출하고, virtual은 `VirtualExecutor` 경로로 처리되어야 한다.

- **`_on_order_approved`는 `trading_mode != LIVE`이면 직접 `broker.place_order` 실행만 deterministic하게 skip한다**(account_service에서 trading_mode 조회). EventBus 동일 priority(=50) 구독순서에 의존하는 'VirtualExecutor consume' 방식은 **금지**(APIGateway가 먼저 등록되면 consume marker 전에 `place_order` 호출되는 race로 가상 계좌의 주문이 증권사로 나간다). 가상 실행기가 끝낸 표지(`_virtual_handled`)가 있는 주문은 계좌의 모드와 무관하게, 유형을 가리지 않고 내지 않는다(#3867). 표지가 없으면 아래의 표대로 끝낸다. 표지를 세우는 쪽이 먼저 도는 것은 구독의 우선순위(60과 50)가 정한다. 가상 계좌의 `stop`과 `stop_limit`은 규칙 엔진이 앞에서 거부하므로 승인되지 않는다([broker-adapter/04 「받는 주문 유형」](../broker-adapter/04-broker-adapter-interface.md#받는-주문-유형)).
- **`VirtualExecutor`의 처리 기준**: 봇 ID가 `register_bot`으로 등록된 주문만 본다 — 그 밖의 주문은 계좌를 조회하지 않고 돌아간다. 본 주문은 `account_service`가 주입돼 있으면 그 계좌를 한 번 조회해, `trading_mode`가 LIVE로 확인되면 처리하지 않는다: 경고 로그(계좌·봇·주문 ID)만 남기고 `_virtual_handled`를 세우지 않으므로 그 주문은 APIGateway의 제출 경로로 간다(계층3 gateway 재확인을 지나면 제출 — 등록이 잘못 남은 봇 ID여도 실전 주문이 가상으로 체결되지 않는다). 그 밖(가상 계좌, 조회 예외, `trading_mode` 미상, `broker_type` 미상, `account_service` 미주입)은 `_virtual_handled`를 세우고 처리한다. 가상 계좌로 확인하지 못했으면(`broker_type` 미상도 같다) 유형을 보기 전에 계좌 관문으로 끝낸다: `OrderFailedEvent` 하나와 계좌 관문의 알림 하나이고 가상 체결하지 않는다(#3867). 받는 유형을 답할 수 없을 때(정의의 예외, 집합이 아닌 답)도 같은 끝이고 매수의 예약이 풀린다(#3925). 이 조회는 아래 SUSPENDED backstop이 쓰는 같은 한 번이다. 가상 계좌로 확인된 주문의 유형을 그 계좌가 받지 않으면(규칙 엔진과 같은 `account_order_types`의 답) `OrderFailedEvent(error_message="virtual_order_type_not_accepted")`로, 두 수수료율 가운데 하나라도 0 이상 1 미만의 수가 아니면 `OrderFailedEvent(error_message="virtual_commission_rate_invalid")`로 끝낸다.
- 새 주문은 먼저 맡은 처리기 하나만 끝내고, 제 것이 아님을 확인한 처리기는 돌려줘 다음 처리기가 맡는다. 두 처리기가 도는 차례가 뒤집혀도 끝은 하나다. 가상 실행기는 계좌를 조회해 실전으로 확인되지 않은 때부터 그 주문을 제 것으로 맡는다. 그 앞에서 예외가 나면 오류 로그를 남기고 돌려줘, 실전의 주문은 게이트웨이가 제출하고 가상 계좌의 주문은 게이트웨이가 실패로 끝낸다. 그 앞에서 처리가 취소되면 발행이 끊겨 다음 처리기가 없으므로 실행기가 실패로 끝낸다. 가상 계좌의 주문의 끝(#3905):

  | 계좌와 봇 | 끝내는 처리기 | 끝 |
  |---|---|---|
  | 가상, 등록된 봇 | `VirtualExecutor` | 체결이나 `OrderFailedEvent`. 맡은 뒤 체결을 기록하기 전에 예외가 나면 사유가 `virtual_execution_failed`, 처리가 취소되면 `virtual_execution_interrupted`다. 기록이 실패하는 것과 취소가 겹치면 그 실패의 사유다 |
  | 가상, 등록되지 않은 봇 | APIGateway | `OrderFailedEvent(error_message="virtual_order_not_handled")` |

- 이 라우팅 덕분에 runtime readiness 면제 매트릭스([account/02-design-decisions.md — D-ACC-09](../account/02-design-decisions.md#d-acc-09-runtime-readiness-축은-accountstatus와-직교한다))에서 virtual의 broker / fill / reconcile 면제가 정합적이다 — 가상 체결은 broker backstop이 불요하다.
- **virtual 시장가 가격 안전(#2398)**: `VirtualExecutor`의 시장가 체결가는 `APIGateway.get_current_price()`(broker 의존)로 조회하며 `OrderApprovedEvent.price`는 시장가 매수에서 `None`이다. broker 장애 중 가격 조회 실패가 `event.price or 0.0` 폴백으로 **0원 체결**되지 않도록, 가격 조회 실패 시 **`OrderFailedEvent`(bot_id/order_id/account_id 보존)로 종결한다(0원 체결 금지)** — 이 지점은 `OrderApprovedEvent` 이후라 시장가 매수 reserve가 잡혀 있을 수 있고 Treasury는 reserve를 **`OrderFailedEvent`로만** 해제하므로, `OrderRejectedEvent`/예외로 끝내면 reserve가 고착된다(계층3 정합과 동일). virtual broker_ready 면제는 이 가격 안전 요구와 짝을 이룬다.
- **virtual 보유 초과 매도(#3068)**: 가상 계좌에서 그 봇의 포지션(`(account_id, bot_id, symbol)`)의 보유 수량보다 많은 매도(보유 없는 매도 포함)는 체결 없이 `OrderFailedEvent(error_message="virtual_insufficient_holdings", error_code="")`로 주문 전체가 끝난다 — `trades`의 체결 행·포지션·봇 예산은 바뀌지 않는다. 판정은 `FillApplier.apply_direct_fill`이 한다([trade/03-08-fill-recovery.md](../trade/03-08-fill-recovery.md) 「가상 체결 direct 진입점」). LIVE 경로는 이 판정을 하지 않고 브로커가 판정한다.
- **virtual SUSPENDED in-flight 최종 backstop(#2398 attempt5 P2)**: APIGateway가 virtual 주문을 제출하지 않으므로, 계층3 gateway의 `account_suspended` in-flight 재확인은 **virtual 주문에 도달하지 않는다**. 따라서 virtual 경로의 SUSPENDED in-flight 차단 **최종 backstop은 `VirtualExecutor`**다(LIVE 경로는 계층3 gateway — 경로별 비대칭, [account/02-design-decisions.md — D-ACC-09 §8](../account/02-design-decisions.md#8-accountstatussuspended와-직교-normative) "final backstop은 경로별로 비대칭" 참조). `VirtualExecutor`는 `FillApplier.apply_direct_fill`/`OrderFilledEvent` **직전**, 기존 G9 readiness 차단과 **동일 지점·동일 단일 fetch**에서 **status(SUSPENDED)도 함께** 재확인한다 — verified SUSPENDED → `account_suspended`, `STATUS_UNAVAILABLE`(소스 present + 조회 예외/미상) → `account_status_unavailable` fail-closed, `None`(account_service 미구성)/verified non-SUSPENDED → status 축 통과. 차단 시 `OrderFailedEvent`(reserve 정확 해제, G3) + G6 운영자 알림 1회로 종결하며 0원 체결은 발생하지 않는다(G8). status 3-state 도출은 계층1·계층3와 **동일 공유 헬퍼**(`ante.account.gate.derive_account_status`)를 쓴다(SSOT).

**취소/정정 설계 근거**: 취소는 리스크를 줄이는 행위이므로 RuleEngine 경유 불필요 — `OrderCancelEvent` 수신 시 `event.account_id`로 브로커를 선택하여 직접 전달한다. 끝 이벤트에 표시할 종목과 방향과 거래소의 조회가 실패해도 취소를 이어 간다(#3905). 추적 기록의 유형이 `stop_limit`이면 지정가와 조건 가격을 함께 넘긴다 — 값이 비어도 넘겨, 그 취소가 차단기를 보지 않게 한다([broker-adapter/04](../broker-adapter/04-broker-adapter-interface.md#받는-주문-유형), #3856). 취소는 증권사에 아직 살아 있을 수 있는 주문에만 보낸다: 추적 기록의 제출일이 계좌의 오늘보다 앞선 주문의 취소는 증권사에 보내지 않고 `OrderCancelFailedEvent`로 끝내며 경고 로그를 남긴다. 그 주문은 추적에 열린 채 남고 체결이나 만료([broker-adapter/18 §8](../broker-adapter/18-fill-recovery.md#8-eod-만료))로 끝난다. 제출일이나 계좌의 하루를 읽지 못하면 보낸다. 한계: 계좌의 하루를 넘겨 증권사에 살아 있는 주문도 지난 날의 주문으로 읽혀 취소가 나가지 않는다. 지금 내는 주문은 모두 당일 주문이라 닿지 않는다 — 하루를 넘겨 사는 주문을 들일 때 이 판정을 함께 고친다(#3933). **`OrderModifyEvent`(주문 정정)는 v1=price-only로 지원한다(#2391).** `OrderModifyEvent`는 EventBus 우선순위상 RuleEngine(priority=100)이 먼저 판정한다([07](../rule-engine/07-rule-engine-core.md#이벤트-구독)). 거부하면 RuleEngine이 사유 `OrderModifyRejectedEvent`를 발행하고 `_consumed` 마커를 설정한다. 승인의 표지가 없으면 Gateway가 사유 `modify_not_approved`로 거부한다(#3911). 승인이 있으면 Gateway(priority=50)가 OrderTracker로 `order_id → broker_order_id`를 변환하고 **broker 호출 전 fail-closed 게이트**를 적용한다: (a) finite `price>0` 아니면 `modify_invalid_args`; (b0) `record.bot_id != event.bot_id`(같은 계좌 내 타 봇 주문)=`modify_not_owner`(봇 격리); (b) `event.quantity==0.0`=price-only(허용), `>0 && != ordered_qty`=`modify_qty_change_unsupported`(#2393), `<0`=`modify_invalid_args`; (c) record status≠`open`(부분체결/터미널/미발견, 추적을 되살렸으나 행이 아직 보이지 않은 주문([18 §4.8](../broker-adapter/18-fill-recovery.md)))=`modify_partial_or_terminal_unsupported`; (c') `record.order_type != "limit"`(비지정가/시장가 주문)=`modify_unsupported_order_type`(#2393); (d) buy면 신규가 `≤ order_price` 아니면(예산 증가) `modify_budget_increase_unsupported`(`order_price` 부재 시 buy fail-closed), sell 통과; (d') broker 호출 직전 계좌 상태 재확인([broker-adapter/11-order-flow.md](../broker-adapter/11-order-flow.md) 「정정의 재확인」), 이어 봇의 관문이 막으면 `bot_deleted`; (e) broker `ModifyOrgnoUnavailableError`=`modify_orgno_unavailable`. 게이트 통과 시 `broker.modify_order(order_id, quantity=ordered_qty, price=new_price, order_type="limit")`(수량 불변) 위임 → 성공(주문번호의 글) 시 `OrderModifyExecutedEvent`(quantity=원주문 수량, price=신규), broker `None`=`modify_failed`, 나가지 않은 정정의 예외=`str(e)`, 정정이 들어갔는지 모르면 `modify_outcome_unknown`(아래 「정정의 차례」). OrderTracker `ordered_qty`는 변경하지 않는다(price-only). 수량 변경·예산증가 buy·부분체결·동시성 등 고급 케이스는 후속(#2393). 정정의 실전 확인 상태는 [broker-adapter/08 「정정 바디 계약」](../broker-adapter/08-kis-domestic-adapter.md#order-rvsecncl-정정-바디-계약-2391-v1price-only)이 적는다.

**취소와 정정의 계좌 모드 (#3965)**: 게이트웨이의 취소와 정정에도 새 주문과 같은 계좌 모드의 관문을 세운다. 실전이 아닌 것으로 확인된 계좌의 취소와 정정은 어댑터에 닿지 않고 끝나고, 계좌를 읽지 못하면 막지 않는다. 자리는 추적 기록의 소유를 확인한 뒤, 정정의 적기와 번호의 물음과 한도와 어댑터의 앞이다. 막힌 취소는 추적 기록이 없는 주문과 같은 실패로, 막힌 정정은 추적 기록이 없는 주문과 같은 사유(`modify_partial_or_terminal_unsupported`)로 끝난다.

**정정의 차례 (#3946)**: 위의 게이트를 지난 정정은 적기, 관문, 보내기, 채우기의 차례를 지난다. 번호의 뜻은 [broker-adapter/18 §4.1](../broker-adapter/18-fill-recovery.md#41-identity-구조적-종결)이 정본이다.

1. 살아 있는 번호를 모르면 먼저 증권사에 묻고, 그래도 모르면 `modify_outcome_unknown`으로 거부한다.
2. 추적기에 번호를 모르는 정정의 행을 적는다. 저장이 실패하면 정정을 내지 않고 거부로 끝낸다.
3. 한도의 대기, 계좌 상태의 확인, 봇의 관문, 증권사의 호출이다. 관문의 물음과 호출 사이에 기다림이 없다.
4. 비지 않은 글이 오면 그 번호를 살아 있는 번호로 채운다. 채우지 못해도 정정은 성공으로 끝나고, 번호는 모르는 채로 남아 뒤의 물음이 찾는다.
5. 호출에 들어가지 않았거나, 답이 `None`이거나, `ModifyNotAppliedError`면 적은 행을 지운다. 그 밖의 예외와 답과 처리의 취소는 모두 모름으로 두고 다시 보내지 않는다. 뒤에 번호를 찾아도 정정의 끝 이벤트는 다시 나지 않는다.

**취소가 쓰는 번호 (#3946)**: 살아 있는 번호로 보낸다. 지난 날의 주문의 판정이 번호의 물음보다 먼저다. 번호를 모르면 증권사에 물어 찾은 번호로 보내고, 찾지 못했으면 마지막으로 아는 번호로 보낸다. 그 물음이 보낼 번호를 살아 있다고 답했으면 취소의 성공은 취소다: 옛 번호가 살아 있었고 이제 끝났으므로 뒤늦은 정정도 들어가지 않는다. 그 답 없이 번호를 모르는 채로 보낸 취소는 성공이어도 `OrderCancelFailedEvent`로 끝난다. 번호를 아는 주문의 취소는 묻지 않는다. 적기만 하고 아직 증권사에 넘기지 않은 정정의 주문도 번호를 아는 것이다. 대가: 전략이 번호를 모르는 주문을 취소하면 같은 묶음의 뒤 액션이 그 물음을 5초까지 기다린다.

**스톱지정가의 제출 (#3867)**: 실전 모드의 계좌가 받는 `stop_limit`은 지정가와 조건 가격을 실어 증권사의 주문으로 낸다([broker-adapter/11](../broker-adapter/11-order-flow.md)). 다른 유형에는 조건 가격을 넘기지 않는다. 제출은 증권사의 답을 기다리고, 그동안 같은 스텝의 뒤 시그널이 밀린다. 사라진 주문을 시스템이 다시 내지 않는다.

**보낼 준비 (#3963)**: 새 주문은 적기의 앞에서 어댑터의 `prepare_order()`를 부른다([broker-adapter/04](../broker-adapter/04-broker-adapter-interface.md)). 준비가 `BrokerError`로 끝나면 적지도 내지도 않고 `error_code="order_not_prepared"`의 `OrderFailedEvent`로 끝낸다. 준비가 기다렸으면 계좌 관문은 그 뒤에 묻고, 매수는 봇의 때가 그대로인지도 묻는다([bot/03](../bot/03-design-decisions.md) 「나가는 것의 판정」).

**보내기 전의 적기 (#2998)**: 새 주문은 계좌 관문의 앞에서 제출 기록에 적은 뒤 낸다. 행의 뜻과 지우는 때는 [broker-adapter/18 §4.5](../broker-adapter/18-fill-recovery.md#45-제출-기록-2998)가 정본이다. 적지 못한 매수는 내지 않고 `error_code="submission_not_recorded"`의 `OrderFailedEvent`로 끝낸다. 적지 못한 매도는 낸다. 증권사를 부른 뒤에 알린다. 추적기가 없는 게이트웨이는 적지 못한 것으로 본다.

**추적 기록의 확인 (#3867, #2998)**: 유형을 가리지 않고 제출 이벤트를 낸 뒤 추적기에서 그 주문을 한 번 읽는다. 없거나 읽지 못하면 `NotificationEvent`(ERROR, category `trade`, 「주문의 추적 기록이 없음 — 직접 확인 필요」) 하나를 낸다. 제출을 실패로 바꾸지 않고 예약도 풀지 않는다. 제출 이벤트의 처리 도중에 취소되어 기록을 직접 마치는 길에서도 확인한다. 기록이 없는 주문은 폴이 추적을 되살릴 때까지([18 §4.7](../broker-adapter/18-fill-recovery.md)) 정지의 취소와 스톱지정가의 감시([18 §6.4](../broker-adapter/18-fill-recovery.md#64-스톱지정가의-감시-3858))가 찾지 못한다. 알려진 한계: 읽는 도중에 처리가 취소되면 알림이 빠질 수 있고, 알림의 발행이 실패하면 로그만 남는다.

### 이벤트 연동

**요청의 끝 (#3905)**: 게이트웨이와 가상 실행기의 처리기가 받은 주문과 취소와 정정의 요청은 아래의 끝 이벤트 가운데 정확히 하나로 끝난다. 처리기의 어느 자리에서 예외가 나거나 처리가 취소돼도 같고, 취소는 끝을 낸 뒤 다시 올린다. 처리기는 끝을 남에게 맡길 수 있고, 맡은 쪽이 한 번 낸다. 맡기는 것은 아래의 「취소의 확인」 하나다.

| 요청 | 끝 이벤트 | 끝 없이 놓는 요청 |
|------|-----------|-------------------|
| `OrderApprovedEvent` | `OrderSubmittedEvent`, `OrderFilledEvent`, `OrderFailedEvent` | 게이트웨이: 가상 실행기의 표지(`_virtual_handled`)가 선 주문. 가상 실행기: 등록되지 않은 봇의 주문, 실전으로 확인된 계좌의 주문, 맡기 전에 예외가 난 주문 |
| `OrderCancelEvent` | `OrderCancelledEvent`, `OrderCancelFailedEvent` | 없다 |
| `OrderModifyEvent` | `OrderModifyExecutedEvent`, `OrderModifyRejectedEvent` | 규칙 엔진이 거부한 표지(`_consumed`)가 선 정정 |

새 주문의 `OrderFilledEvent`는 가상 체결의 끝이다. 증권사가 답한 뒤 끝을 내기 전에 난 예외와, 주문번호가 글이 아니거나 빈 답은 접수 여부 미상의 실패로 끝난다. 취소는 어댑터의 답이 참(`True`)이 아니면 실패로(아래 「취소의 확인」만 다르다), 정정은 비지 않은 글이 아니면 거부로 끝난다. 알려진 한계: 승인 이벤트가 처리기에 닿기 전에 버스에서 끊긴 주문은 끝이 없고, 매수의 예약은 봇 정지의 회수가 푼다. 실패나 거부의 끝을 만드는 자리까지 예외를 내면 끝이 없고 오류 로그가 남는다. 끝의 발행이 버스에 닿기 전에 실패하면 그 요청은 끝 없이 오류 로그로 남는다. 증권사가 받아들인 새 주문이면 접수 여부를 모르는 주문처럼 추적 기록이 없고, 그 주문을 찾는 일은 보내기 전에 제출을 적는 것(#2998)과 그 대조(#3945)가 맡는다. 이벤트 루프가 닫히며 가상 체결의 기록의 태스크까지, 그 체결이 저장되기 전에 취소되면 그 주문은 끝도 로그도 없다. 매수의 예약은 다시 기동한 뒤에도 남고 봇 정지의 회수가 푼다. 저장된 뒤면 체결 이벤트의 발행자나 다음 기동이 체결로 낸다. 가상 체결을 저장하는 커밋이 디스크에 닿고도 그 호출이 예외로 답하면, 저장이 끝났음을 알지 못해 실패와 체결이 함께 난다. 커밋이 답한 뒤의 예외는 기록이 끝난 것을 알므로 체결 하나로 끝난다.

**취소의 확인 (#3965)**: 어댑터가 취소를 보냈으나 취소됐는지는 모른다고 답하면(`CancelUnconfirmedError`) 처리기는 그 요청의 끝을 계좌의 확인에 맡기고 돌아오며, 줄은 다음 취소로 간다. 그렇게 답하는 것은 해외 어댑터 하나다([09](../broker-adapter/09-kis-overseas-adapter.md#취소)). 맡긴 요청의 끝도 하나이고 확인이 낸다. 그 응답이 준 취소의 번호는 주문마다 모두 메모리에 적는다. 번호를 받은 취소가 있는 주문의 취소를 증권사가 분명하게 거부하면 그 요청도 맡긴다. 없으면 실패다. 분명한 거부인지는 어댑터가 답하고, 그 정의는 [해외의 신규 주문의 표](../broker-adapter/10-commission-info.md#에러-처리-및-재시도)의 거부와, 남은 수량이 0이라 보내지 않은 취소다. 거부가 아닌 실패는 맡기지 않는다. 살아 있는 번호를 모르는 주문의 취소는 맡기지 않고 `OrderCancelFailedEvent`로 끝낸다. 번호의 물음이 보낸 번호를 살아 있다고 답했어도 같다. 표시할 기록을 읽지 못했거나 서버가 멈추는 중이어도 맡기지 않고 그렇게 끝낸다.

1. 확인은 계좌마다 태스크 하나다. [여는 조건](../broker-adapter/09-kis-overseas-adapter.md#취소로-끝났다)이 모두 선 어댑터에서만 묻는다. 아니면 묻지 않고 확인하지 못함으로 끝낸다. 지금은 모두 선 어댑터가 없다. 그 계좌에 나가 있는 취소가 없고 1초가 지나면 증권사의 목록을 한 번 묻는다([`cancel_ends()`](../broker-adapter/04-broker-adapter-interface.md)). 그 사이에 취소가 오면 다시 센다. 증권사에 닿지 않고 실패한 취소도 센다. 60초까지 조용해지지 않으면 묻지 않고 확인하지 못함으로 끝낸다. 취소가 이어지는 동안 묻지 않으므로 이 조회는 주문이 답을 기다리는 조회가 아니라 보통의 조회다.
2. 한 번의 답으로 맡은 요청을 모두 가른다. [「취소로 끝났다」와 거기에 더하는 넷](../broker-adapter/09-kis-overseas-adapter.md#취소로-끝났다)을 모두 채우면 `OrderCancelledEvent`다.
3. 행이 없거나, 전량 체결이 아닌데 「취소로 끝났다」가 아니거나 보낸 취소가 근거에 없으면(거부된 주문이나 정정된 주문도 여기에 든다) 2초 뒤 조용한지 다시 보고 한 번 더 묻는다. 나머지와 두 번째에도 남은 것, 물음이 실패했거나 5초 안에 답하지 않은 것은 확인하지 못함이다. 나간 조회와 토큰의 발급은 끊지 않는다. 앞의 물음이 아직 답하지 않았으면 겹쳐 묻지 않고 확인하지 못함으로 끝낸다. 확인하지 못함은 `OrderCancelFailedEvent`와 경고 로그다.
4. 끝은 저마다 제 태스크로 낸다. 한 묶음의 끝의 발행이 5초 안에 끝나지 않으면 끊지 않고 둔 채 다음 확인으로 간다. 취소를 낸 차례와 끝의 차례는 같다고 약속하지 않는다.

확인을 기다리는 주문은 열린 주문이고 예약도 그대로다. 그 주문의 정정은 받지 않는다(`modify_partial_or_terminal_unsupported`). 그 사이에 그 주문이 끝났으면 그 끝을 따라 답한다. 서버의 종료는 맡은 확인을 끊고 실패로 끝낸 뒤 DB를 닫는다. 받아들이는 대가:

- 취소됐는데 확인하지 못하면 실패로 알리고 예약이 남는다. 여는 조건이 선 어댑터에서 멈춘 봇의 다시 취소를 증권사가 접수하거나, 번호를 받은 취소가 있는데 분명하게 거부하면 그 확인이, 아니면 하루가 바뀐 뒤의 만료가 끝낸다. 다시 띄우면 적은 번호가 사라진다. 제출한 날의 체결 내역에 맞지 않는 주문이 있는 동안에는 확인하지 못한 주문이 만료로도 끝나지 않을 수 있다.
- 아직 반영하지 않은 체결이 있는 주문은 취소됐어도 실패로 끝난다.
- 확인이 나간 뒤에 온 취소는 그 조회가 쓰는 요청의 수까지 늦는다.
- 서버가 멈추면 맡은 확인이 실패로 끝나거나 사라진다. 나간 물음이 답하지 않거나 끝의 발행이 멈춰 있으면 종료가 5초까지 늘어난다(확인을 닫는 자리가 둘이어도 합해서다).

**구독하는 이벤트**:

| 이벤트 | 설명 |
|--------|------|
| `OrderApprovedEvent` | Treasury 자금 확보 후 주문 실행. `event.account_id`로 브로커 라우팅 |
| `OrderCancelEvent` | 주문 취소 요청 — 위 「취소/정정 설계 근거」. `retry`가 참이면(멈춘 봇의 남은 주문을 다시 낸 취소) 어댑터에 한 번만 보내게 하고, 끝의 이벤트에 같은 값을 싣는다 |
| `OrderModifyEvent` | 주문 정정 요청 — 위 「취소/정정 설계 근거」 |
| `OrderFilledEvent` | 체결 시 해당 `account_id` 범위 내 캐시 무효화 (`{account_id}:balance`, `{account_id}:positions`, `{account_id}:price:{symbol}`) |
| `OrderSubmittedEvent` | priority=1. 추적 기록 뒤, 봇에 알리기 앞에 자기가 낸 제출을 제출 중에서 뺀다 |
| `OrderFailedEvent` | priority=1. 자금, 거래 기록, 추적기 뒤, 봇에 알리기 앞에 같은 일을 한다 |

**발행하는 이벤트**:

| 이벤트 | 설명 |
|--------|------|
| `OrderSubmittedEvent` | 증권사에 주문 전송 완료 (원주문 지정가 단가 `price?` 포함 — OrderTracker `order_price` seed, #2391. 주문 유형이 `stop_limit`이면 조건 가격 `stop_price`도 포함한다 — OrderTracker `stop_price` seed, #3856). 이 발행 도중에 처리가 취소되면 같은 이벤트로 OrderTracker 기록을 직접 마친 뒤(이미 있으면 그대로 둔다) 취소를 다시 올린다 — 뒤의 구독자는 부르지 않는다(#3406, [10-commission-info.md](../broker-adapter/10-commission-info.md) 「신규 주문의 재송신 금지」) |
| `OrderFailedEvent` | 주문 제출 실패. 증권사로 보내기 전에 처리가 취소된 주문도 이 이벤트로 끝나며, 접수 여부 미상이 아니다. 봇의 관문이 막으면 `error_code="bot_deleted"`이고 `NotificationEvent`(WARNING, category `trade`)도 한 번 발행한다. 게이트웨이가 받은 뒤 보내기 앞에서 기다리는 사이에 봇이 멈춘 매수면 `error_code="bot_stopped"`이고, 스톱지정가가 아니면 알림이 없다. 보낼 준비가 실패했으면 `error_code="order_not_prepared"`이다. 보내기 전에 적지 못한 매수면 `error_code="submission_not_recorded"`이고 `NotificationEvent`(WARNING, category `trade`, 「보내기 전에 주문을 적지 못함 — 직접 확인 필요」)도 한 번 발행한다. 적지 못한 채 낸 매도는 끝과 별개로 같은 제목의 알림(ERROR)을 낸다. 계좌의 정지나 확인 실패나 준비 안 됨이 막으면 계좌 관문의 알림을 낸다. 그 밖의 까닭(값의 검사, 증권사의 거부, 연결 없음)으로 `stop_limit`의 제출이 실패하면 `NotificationEvent`(매도 ERROR, 매수 WARNING, category `trade`, 「스톱지정가를 내지 못함 — 직접 확인 필요」)를 낸다. 같은 봇, 전략, 종목, 방향, 오류 코드는 마지막 발행에서 6시간이 지나야 다시 내고, 발행이 실패하면 다음 실패에서 다시 낸다. 보내기 전에 끊긴 주문과 처리의 뜻밖의 예외로 끝난 주문의 6시간은 따로 재므로, 뒤의 다른 실패의 알림을 막지 않는다(#3905). 알려진 한계: 무음 시간대 등으로 전달되지 않은 알림은 다음 발행(6시간 뒤의 실패)까지 다시 오지 않는다 — 게이트웨이는 알림이 전달됐는지 알지 못한다. 브로커가 `error_code="order_outcome_unknown"`(접수 여부 미상)으로 끝낸 제출과, 증권사 제출 호출이 `BrokerError`가 아닌 예외를 내 게이트웨이가 같은 `error_code`로 끝낸 제출(#3945)은 `NotificationEvent`(ERROR, category `trade`, 「주문 접수 여부 미상」)도 한 번 발행한다. `stop_limit`이면 본문에 「접수됐으면 장이 끝날 때까지 발동할 수 있습니다」를 더한다. 증권사 제출 호출(`broker.place_order`) 도중에 처리가 취소된 제출도 같은 `error_code`로 이 이벤트와 알림을 낸 뒤 취소를 다시 올린다(#2598, [10-commission-info.md](../broker-adapter/10-commission-info.md) 「신규 주문의 재송신 금지」) |
| `OrderCancelledEvent` | 주문 취소 완료. `retry`는 요청의 값이다 |
| `OrderCancelFailedEvent` | 주문 취소 실패. 사유가 「취소를 보냈으나 확인하지 못함」으로 시작하면 취소됐을 수도 있다. 처리가 도중에 끊긴 취소도 이 이벤트로 끝나며, 그 주문은 취소됐을 수도 있다. `retry`는 요청의 값이다 |
| `OrderModifyExecutedEvent` | 주문 정정 완료 (v1=price-only, broker 위임 성공, #2391) |
| `OrderModifyRejectedEvent` | 주문 정정 거부 (v1 fail-closed 사유별, #2391). 사유 `modify_interrupted`는 처리가 도중에 끊긴 것이고, 그 주문은 정정됐을 수도 있다. `modify_outcome_unknown`은 정정이 들어갔는지 모르는 것이다(#3946) |

## DataProvider — 전략에 노출되는 데이터 접근 계층

> 소스: [`src/ante/gateway/data_provider.py`](../../../src/ante/gateway/data_provider.py)

StrategyContext에 주입되어 전략이 데이터를 조회할 때 사용.
내부적으로 APIGateway의 캐시를 활용하여 중복 API 호출 방지. `account_id`를 기반으로 올바른 브로커를 통해 데이터를 조회한다.

공개 메서드: `src/ante/gateway/data_provider.py`의 `LiveDataProvider`(시그니처와 설명은 소스의 독스트링이 정본이다). `get_ohlcv`는 ParquetStore의 읽기가 비었을 때뿐 아니라 실패했을 때도 APIGateway로 내려간다. 어댑터에 봉 조회가 없으면 빈 목록이고, 있는 것은 [해외 어댑터](../broker-adapter/09-kis-overseas-adapter.md#조회)다. 두 곳에 넘기는 거래소는 [D-ACC-04](../account/02-design-decisions.md#d-acc-04-data-store와-backtest는-왜-account-밖인가)가 정한다.

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조

## 타 모듈 설계 시 참고

- **Bot 스펙**: `StrategyContextFactory`가 LiveDataProvider 생성
- **Backtest 스펙**: BacktestDataProvider는 APIGateway를 거치지 않고 Parquet 직접 읽기
- **Data Pipeline 스펙**: 수집된 데이터를 Parquet에 적재하는 별도 경로
