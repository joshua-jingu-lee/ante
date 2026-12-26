# Bot 모듈 세부 설계 - 이벤트 버스 연동 (EventBus Integration)

> 인덱스: [README.md](README.md)

# 이벤트 버스 연동 (EventBus Integration)

**발행하는 이벤트**:

이벤트: [이벤트 카탈로그](../../architecture/generated/event-catalog.md) (코드에서 생성된다).

운영의 경로에서 봇 수명주기의 알림(시작, 중지, 에러, 재시작 한도 소진, 정리 미완)은 `NotificationEvent`(category `bot`)다([알림 이벤트](05-notification-events.md)). 계좌 정지 때의 주문 정리의 결과와 정리 실패의 알림은 category `system`이다.

### BotStepCompletedEvent

실행 루프의 매 실행 사이클(on_step) 완료 시 발행한다. 주문이 닫힌 스텝은 성공, 시간 초과, 시그널 수 초과의 이 이벤트를 내지 않는다(bot 03 「정지 뒤의 주문」). EventHistoryStore가 `event_log` 테이블에 자동 영속화하므로, 봇 실행 로그의 데이터 소스로 활용된다. 보존 기간이 지나 정리된 기록은 `bot logs`에 나오지 않는다.

정의: `ante.eventbus.events.BotStepCompletedEvent` (코드가 정본이다).

- `result`: "success" | "timeout" | "signal_overflow" | "error"
- `message`: 실행 내역 설명
- `signal_count`: 발생한 시그널 수
- `duration_ms`: on_step() 실행 시간 (밀리초)

**발행 시나리오**:

| 시나리오 | result | message 예시 | signal_count |
|----------|--------|-------------|-------------|
| 정상 완료, 시그널 있음 | `success` | `시그널 분석 완료 — 매수 시그널 2건 감지` | 2 |
| 정상 완료, 시그널 없음 | `success` | `실행 사이클 완료 — 시그널 없음` | 0 |
| on_step 타임아웃 | `timeout` | `on_step 타임아웃 ({step_timeout_seconds}초 초과)` | 0 |
| 시그널 수 초과 | `signal_overflow` | `Signal 수 초과: {actual} > {max}` | actual |
| 예외 발생 | `error` | `예외: {error_message}` | 0 |

**구독하는 이벤트**:

| 이벤트 | 처리 | 전략 콜백 |
|--------|------|-----------|
| `OrderFilledEvent` | 체결 통보 수신 | `on_fill()` → 후속 Signal(손절/익절) 발행 |
| `OrderSubmittedEvent` | 주문 접수 통보 | `on_order_update()` (status="submitted") |
| `OrderRejectedEvent` | 주문 거부 통보 | `on_order_update()` (status="rejected") |
| `OrderCancelledEvent` | 주문 취소 통보 | `on_order_update()` (status="cancelled") |
| `OrderFailedEvent` | 주문 실패 통보 | `on_order_update()` (status="failed") |
| `OrderCancelFailedEvent` | 주문 취소 실패 통보 | `on_order_update()` (status="cancel_failed") |
| `OrderModifyExecutedEvent` | 주문 정정 완료 통보 (v1=price-only, #2391) | `on_order_update()` (status="modified") |
| `OrderModifyRejectedEvent` | 주문 정정 거부 통보 | `on_order_update()` (status="modify_rejected") |
| `StopOrderRegisteredEvent` | 스탑 주문 등록 통보 (지금 나지 않음, #3867) | `on_order_update()` (status="stop_registered") |
| `StopOrderTriggeredEvent` | 스탑 주문 발동 통보 (지금 나지 않음, #3867) | `on_order_update()` (status="stop_triggered") |
| `StopOrderExpiredEvent` | 스탑 주문 만료 통보 (지금 나지 않음, #3867) | `on_order_update()` (status="stop_expired") |
| `ExternalSignalEvent` | 외부 AI Agent 시그널 | `on_data()` → Signal 발행 |
| `BotStopEvent` | RuleEngine 등에서 발행한 봇 중지 요청 | — (BotManager가 그 봇의 감독자에 정지의 의도(사유 `rule_engine`)를 넣는다) |
| `AccountSuspendedEvent` | 계좌 정지 시 해당 계좌의 봇만 중지 | — (BotManager가 그 계좌의 감독자마다 계좌 정지를 넣는다) |
| `AccountActivatedEvent` | 계좌 재활성화 시 계좌 상태 변화 인지 | — (BotManager가 그 계좌의 감독자마다 계좌 재개를 넣는다; 자동 재시작은 수행하지 않음) |

### 데몬-side SignalChannel 구독 (`signal.connect`, #2334)

`ante signal connect`(데몬-위임 스트리밍, #2334)가 활성화되면, 위 `OrderFilledEvent` 및 10종 `order_update` 이벤트(`OrderSubmittedEvent`/`OrderRejectedEvent`/`OrderCancelledEvent`/`OrderFailedEvent`/`OrderCancelFailedEvent`/`OrderModifyExecutedEvent`/`OrderModifyRejectedEvent`/`StopOrderRegisteredEvent`/`StopOrderTriggeredEvent`/`StopOrderExpiredEvent`)는 **데몬-resident `SignalChannel`이 동일한 `svc.eventbus` 인스턴스에서 추가로 구독**하여 connect된 외부 AI Agent에게 outbound 프레임(`fill`/`order_update`)으로 중계한다. 봇 본체의 전략 콜백(`on_fill()`/`on_order_update()`) 구독과 **같은 단일 데몬 EventBus** 위에서 병렬로 동작하며, 구독 위치만 데몬-side로 명시될 뿐 **이벤트 vocab·`order_update` 10종 status·`ExternalSignalEvent` flow는 동일 패턴 유지**(SSOT 재확인).

- 구독 대상(불변): `OrderFilledEvent → fill`, 10종 `order_update`(status vocab `submitted｜rejected｜cancelled｜failed｜cancel_failed｜modified｜modify_rejected｜stop_registered｜stop_triggered｜stop_expired`). `event.bot_id`가 connect된 봇과 일치하는 프레임만 중계.
- 인바운드 `ExternalSignalEvent`(위 표 참조)는 데몬 `svc.eventbus`에 publish되어 `bot.on_external_signal` → `strategy.on_data` 경로로 동일하게 처리된다.
- outbound 프레임 shape·delivery·backpressure 계약의 SSOT는 [`docs/specs/ipc/ipc.md`](../ipc/ipc.md)의 스트리밍 절이다.
