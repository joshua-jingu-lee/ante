# Ante Event Catalog

`src/ante/eventbus/events.py`의 이벤트를 소스에서 읽어 정리한 문서입니다.

> 이 문서는 `scripts/generate_event_catalog.py`로 자동 생성됩니다. 직접 편집하지 말고 이벤트의 클래스 독스트링이나 필드 바로 다음 줄의 속성 독스트링을 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_event_catalog.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_event_catalog.py --check`

대상은 `events.py`의 최상위 클래스 가운데 기반이 `Event` 하나인 것 전부이고, 소스의 순서로 둔다. 뜻은 클래스 독스트링의 첫 단락이다. 만드는 곳은 `src/ante`에서 그 이벤트를 호출해 만드는 모듈이고(`events.py` 제외), 만든다고 발행하는 것은 아니다. 필드의 표는 `ClassVar`를 빼고 소스의 순서로 적으며, 타입과 기본값은 소스의 표기 그대로다. `default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 적고, 어느 쪽이든 만들 때마다 새로 계산된다. 설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.

## 모든 이벤트의 공통 필드

기반 `Event`의 필드이고, 아래 이벤트마다 되풀이하지 않는다.

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `event_id` | `UUID` | `uuid4()` |  |
| `timestamp` | `datetime` | `clock.now(UTC)` |  |

## OrderRequestEvent

신규 주문 요청.

- 만드는 곳: `ante.bot.bot`, `ante.bot.manager`, `ante.gateway.stop_order`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `order_type` | `str` | `""` |  |
| `price` | `float \| None` | `None` |  |
| `stop_price` | `float \| None` | `None` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` | 봇은 계좌의 거래소로, 봇 삭제의 청산 주문은 포지션의 거래소로, 스탑 주문이 바꾼 주문은 스탑 주문의 거래소로 채운다. |

## OrderCancelEvent

주문 취소 요청.

- 만드는 곳: `ante.bot.bot`, `ante.bot.manager`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `reason` | `str` | `""` |  |

## OrderModifyEvent

주문 정정 요청.

- 만드는 곳: `ante.bot.bot`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float \| None` | `None` |  |
| `reason` | `str` | `""` |  |

## OrderModifyRejectedEvent

주문 정정 룰 위반으로 거부.

- 만드는 곳: `ante.gateway.gateway`, `ante.rule.engine`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float \| None` | `None` |  |
| `reason` | `str` | `""` |  |

## OrderValidatedEvent

룰 검증 통과.

- 만드는 곳: `ante.rule.engine`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float \| None` | `None` |  |
| `order_type` | `str` | `""` |  |
| `stop_price` | `float \| None` | `None` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderRejectedEvent

주문 거부.

- 만드는 곳: `ante.rule.engine`, `ante.treasury.treasury`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float \| None` | `None` |  |
| `order_type` | `str` | `""` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderApprovedEvent

자금 확보 완료, 주문 실행 허가.

- 만드는 곳: `ante.treasury.treasury`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float \| None` | `None` |  |
| `order_type` | `str` | `""` |  |
| `stop_price` | `float \| None` | `None` |  |
| `reserved_amount` | `float` | `0.0` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderSubmittedEvent

증권사에 주문 전송됨.

- 만드는 곳: `ante.gateway.gateway`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `broker_order_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `order_type` | `str` | `""` |  |
| `price` | `float \| None` | `None` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderFilledEvent

체결 완료.

- 만드는 곳: `ante.bot.providers.virtual`, `ante.trade.fill_applier`, `ante.trade.fill_outbox`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `broker_order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float` | `0.0` |  |
| `requested_quantity` | `float` | `0.0` |  |
| `remaining_quantity` | `float` | `0.0` |  |
| `commission` | `float` | `0.0` |  |
| `order_type` | `str` | `""` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |
| `fill_dedup_key` | `str` | `""` |  |

## OrderCancelledEvent

취소 완료.

- 만드는 곳: `ante.gateway.gateway`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `broker_order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float` | `0.0` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderModifyExecutedEvent

주문 정정 완료 (v1=price-only).

- 만드는 곳: `ante.gateway.gateway`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float \| None` | `None` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderFailedEvent

주문 실패.

- 만드는 곳: `ante.bot.providers.virtual`, `ante.gateway.gateway`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `price` | `float` | `0.0` |  |
| `order_type` | `str` | `""` |  |
| `error_message` | `str` | `""` |  |
| `error_code` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |

## OrderUpdateEvent

주문 상태 변경을 하나로 묶는 꼴이며, EventBus로 발행하지 않는다.

- 만드는 곳: 없음

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `status` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `order_type` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `reason` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |

## BotStartedEvent

봇 시작.

- 만드는 곳: `ante.bot.bot`, `ante.bot.executor`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |

## BotStopEvent

봇 중지 요청.

- 만드는 곳: `ante.rule.engine`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `reason` | `str` | `""` |  |

## BotStoppedEvent

봇 중지 완료.

- 만드는 곳: `ante.bot.bot`, `ante.bot.executor`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |

## BotErrorEvent

봇 에러 발생.

- 만드는 곳: `ante.bot.bot`, `ante.bot.executor`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `error_message` | `str` | `""` |  |

## BotStepCompletedEvent

봇 실행 사이클 완료.

- 만드는 곳: `ante.bot.bot`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `bot_id` | `str` | `""` |  |
| `account_id` | `str` | `""` |  |
| `result` | `str` | `""` |  |
| `message` | `str` | `""` |  |
| `signal_count` | `int` | `0` |  |
| `duration_ms` | `int` | `0` |  |

## BotRestartExhaustedEvent

봇 재시작 한도 소진.

- 만드는 곳: `ante.bot.executor`, `ante.bot.manager`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `bot_id` | `str` | `""` |  |
| `account_id` | `str` | `""` |  |
| `restart_attempts` | `int` | `0` |  |
| `last_error` | `str` | `""` |  |

## SystemStartedEvent

시스템 초기화 완료.

- 만드는 곳: `ante.main`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `auto_started_bots` | `int` | `0` | 늘 0이다(만드는 곳이 값을 넘기지 않는다). |

## SystemShutdownEvent

시스템 종료 시작.

- 만드는 곳: 없음

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `reason` | `str` | `""` |  |

## NotificationEvent

알림 발송 트리거.

- 만드는 곳: `ante.account.gate`, `ante.account.service`, `ante.approval.handlers`, `ante.approval.service`, `ante.bot.executor`, `ante.bot.manager`, `ante.broker.circuit_breaker`, `ante.broker.fill_scheduler`, `ante.gateway.gateway`, `ante.gateway.stream_integration`, `ante.main`, `ante.member.auth_service`, `ante.member.recovery_key_manager`, `ante.member.service`, `ante.report.draft`, `ante.rule.config_update`, `ante.rule.engine`, `ante.trade.daily_report`, `ante.trade.fill_outbox`, `ante.trade.reconciler`, `ante.trade.recorder`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `level` | `str` | `"info"` | ``NotificationLevel``의 값(``critical``, ``error``, ``warning``, ``info``). |
| `title` | `str` | `""` |  |
| `message` | `str` | `""` |  |
| `category` | `str` | `""` |  |
| `buttons` | `list[Any] \| None` | `None` |  |

## BacktestCompleteEvent

백테스트 완료.

- 만드는 곳: `ante.backtest.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `backtest_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `status` | `str` | `""` | 늘 ``completed``이다(백테스트가 성공으로 끝났을 때만 만든다). |
| `result_path` | `str` | `""` |  |
| `error_message` | `str` | `""` |  |

## PositionMismatchEvent

포지션 불일치 감지.

- 만드는 곳: `ante.broker.fill_scheduler`, `ante.trade.reconciler`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `internal_qty` | `float` | `0.0` |  |
| `broker_qty` | `float` | `0.0` |  |
| `reason` | `str` | `""` |  |

## ReconcileEvent

대사 보정 완료.

- 만드는 곳: `ante.trade.reconciler`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `discrepancy_count` | `int` | `0` |  |
| `corrections` | `list[Any]` | `list()` |  |

## ExternalSignalEvent

외부 AI Agent 시그널.

- 만드는 곳: `ante.bot.signal_channel`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `signal_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `action` | `str` | `""` | 시그널 채널의 메시지의 ``side``(없으면 ``action``)의 값 그대로다. |
| `reason` | `str` | `""` |  |
| `confidence` | `float` | `0.0` |  |
| `metadata` | `dict[str, Any]` | `dict()` |  |
| `exchange` | `str` | `"KRX"` |  |

## ConfigChangedEvent

동적 설정 변경 알림.

- 만드는 곳: `ante.config.dynamic`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `category` | `str` | `""` |  |
| `key` | `str` | `""` |  |
| `old_value` | `str` | `""` |  |
| `new_value` | `str` | `""` |  |
| `changed_by` | `str` | `""` |  |

## ApprovalCreatedEvent

결재 요청 생성.

- 만드는 곳: `ante.approval.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `approval_id` | `str` | `""` |  |
| `approval_type` | `str` | `""` |  |
| `requester` | `str` | `""` |  |
| `title` | `str` | `""` |  |
| `auto_approved` | `bool` | `False` |  |

## ApprovalResolvedEvent

결재 처리 완료 (승인/거절/철회/만료).

- 만드는 곳: `ante.approval.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `approval_id` | `str` | `""` |  |
| `approval_type` | `str` | `""` |  |
| `resolution` | `str` | `""` |  |
| `resolved_by` | `str` | `""` |  |

## MemberRegisteredEvent

멤버 등록 완료.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `member_type` | `str` | `""` |  |
| `role` | `str` | `""` |  |
| `registered_by` | `str` | `""` |  |

## MemberSuspendedEvent

멤버 정지.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `suspended_by` | `str` | `""` |  |

## MemberReactivatedEvent

멤버 재활성화.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `reactivated_by` | `str` | `""` |  |

## MemberRevokedEvent

멤버 폐기.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `revoked_by` | `str` | `""` |  |

## MemberAuthFailedEvent

인증 실패.

- 만드는 곳: `ante.member.auth_service`, `ante.member.recovery_key_manager`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `reason` | `str` | `""` |  |

## MemberTokenRotatedEvent

토큰 재발급.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `rotated_by` | `str` | `""` |  |

## MemberPasswordChangedEvent

패스워드 변경/리셋.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `changed_by` | `str` | `""` |  |
| `reason` | `str` | `""` |  |

## MemberRecoveryKeyRegeneratedEvent

recovery key 재발급.

- 만드는 곳: `ante.member.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `member_id` | `str` | `""` |  |
| `regenerated_by` | `str` | `""` |  |

## DailyReportEvent

일일 성과 리포트 발행.

- 만드는 곳: `ante.trade.daily_report`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `report_date` | `str` | `""` | 대상 날짜(``YYYY-MM-DD``, KST). |
| `trade_count` | `int` | `0` |  |
| `has_trades` | `bool` | `False` | ``trade_count > 0``. |
| `daily_pnl` | `float` | `0.0` |  |
| `daily_return` | `float` | `0.0` |  |
| `net_trade_amount` | `float` | `0.0` |  |
| `unrealized_pnl` | `float` | `0.0` |  |

## BalanceSyncedEvent

계좌 잔고 동기화 완료.

- 만드는 곳: `ante.treasury.treasury`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `account_balance` | `float` | `0.0` |  |
| `purchasable_amount` | `float` | `0.0` |  |
| `total_evaluation` | `float` | `0.0` |  |
| `external_purchase_amount` | `float` | `0.0` |  |
| `external_eval_amount` | `float` | `0.0` |  |

## CircuitBreakerEvent

KIS API circuit breaker 상태 변경.

- 만드는 곳: `ante.broker.circuit_breaker`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `broker` | `str` | `""` |  |
| `old_state` | `str` | `""` |  |
| `new_state` | `str` | `""` |  |
| `failure_count` | `int` | `0` |  |
| `reason` | `str` | `""` |  |

## OrderCancelFailedEvent

주문 취소 실패.

- 만드는 곳: `ante.gateway.gateway`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `error_message` | `str` | `""` |  |

## StopOrderRegisteredEvent

스탑 주문 등록.

- 만드는 곳: `ante.gateway.stop_order`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `stop_order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `order_type` | `str` | `""` |  |
| `stop_price` | `float` | `0.0` |  |
| `limit_price` | `float \| None` | `None` |  |

## StopOrderTriggeredEvent

스탑 주문 트리거.

- 만드는 곳: `ante.gateway.stop_order`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `stop_order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `side` | `str` | `""` |  |
| `quantity` | `float` | `0.0` |  |
| `trigger_price` | `float` | `0.0` |  |
| `converted_order_type` | `str` | `""` |  |

## StopOrderExpiredEvent

스탑 주문 만료.

- 만드는 곳: `ante.gateway.stop_order`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `stop_order_id` | `str` | `""` |  |
| `bot_id` | `str` | `""` |  |
| `strategy_id` | `str` | `""` |  |
| `symbol` | `str` | `""` |  |
| `reason` | `str` | `""` |  |

## StreamConnectedEvent

WebSocket 연결 성공.

- 만드는 곳: `ante.broker.kis_stream`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `broker` | `str` | `""` |  |
| `url` | `str` | `""` |  |

## StreamDisconnectedEvent

WebSocket 연결 해제.

- 만드는 곳: `ante.broker.kis_stream`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `broker` | `str` | `""` |  |
| `reason` | `str` | `""` |  |

## AccountSuspendedEvent

계좌 정지.

- 만드는 곳: `ante.account.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `reason` | `str` | `""` |  |
| `suspended_by` | `str` | `""` |  |

## AccountActivatedEvent

계좌 활성화.

- 만드는 곳: `ante.account.service`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | `""` |  |
| `activated_by` | `str` | `""` |  |
