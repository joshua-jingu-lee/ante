# Strategy 모듈 세부 설계 - 설계 결정 - 전략 인터페이스 (Strategy ABC)

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# 전략 인터페이스 (Strategy ABC)

구현: `src/ante/strategy/base.py` 참조

#### StrategyMeta 핵심 필드

> canonical symbol/timeframe 계약 SSOT: [core.md `## Canonical Symbol/Timeframe Vocabulary`](../core/core.md#canonical-symboltimeframe-vocabulary).
> 아래 `timeframe` 필드의 OHLCV bar vocabulary(`1m, 5m, 15m, 1h, 1d`) 계약 본문은 core.md
> 절이 SSOT이며(축 A), 코드 상수 단일화·표면별 enforcement는 #1613 및 후속 이슈에 위임된다.

| 필드 | 타입 | 기본값 | 설명 |
|------|------|--------|------|
| `name` | `str` | (필수) | 전략 고유 이름 (예: `"momentum_breakout"`). 형식: 영문 대소문자·숫자·`_`·`-` 1~30자(`^[A-Za-z0-9_-]{1,30}$`) — 새 제출에서 검사한다([03-09](03-09-strategy-validator.md) 항목 10) |
| `version` | `str` | (필수) | 버전 (예: `"1.0.0"`). 형식: 점으로 나눈 숫자 1~3마디, 마디당 1~6자리(`^[0-9]{1,6}(\.[0-9]{1,6}){0,2}$`) — 새 제출에서 검사하며, 꼬리표(`-rc` 등)가 붙은 버전은 새 제출에서 거부된다([03-09](03-09-strategy-validator.md) 항목 10) |
| `description` | `str` | (필수) | 전략 설명 (한 줄) |
| `author_name` | `str` | `"agent"` | 작성자 표시 이름 (예: `"전략 리서치 1호"`) |
| `author_id` | `str` | `"agent"` | 작성자 ID (예: `"strategy-dev-01"`) |
| `symbols` | `list[str] \| None` | `None` | 대상 종목 (`None`이면 봇 설정에서 지정) |
| `timeframe` | `str` | `"1d"` | 기본 타임프레임 (canonical: `1m`, `5m`, `15m`, `1h`, `1d` — core.md `## Canonical Symbol/Timeframe Vocabulary`. exact-literal 5종, alias·추가 timeframe 없음) |
| `exchange` | `str` | `"KRX"` | 대상 거래소. 유효 값: `"KRX"`, `"NYSE"`, `"NASDAQ"`, `"AMEX"`, `"TEST"`, `"*"`. `"*"`는 시장 무관(범용) 전략 |
| `accepts_external_signals` | `bool` | `False` | 외부 시그널 수신 가능 여부. `True`인 전략만 시그널 채널 연결 허용 |

#### exchange 필드 의미

| exchange 값 | 의미 | 배정 가능 계좌 |
|------------|------|--------------|
| `"KRX"` | 한국 주식 전용 | exchange=KRX인 계좌만 |
| `"NYSE"` | NYSE 전용 | exchange=NYSE인 계좌만 |
| `"NASDAQ"` | NASDAQ 전용 | exchange=NASDAQ인 계좌만 |
| `"AMEX"` | AMEX 전용 | exchange=AMEX인 계좌만 |
| `"TEST"` | 테스트 전용 | exchange=TEST인 계좌만 |
| `"*"` | 시장 무관 | 모든 계좌 |

`exchange="*"`는 OHLCV 데이터만 있으면 어떤 시장에서든 동작하는 범용 전략에 사용한다. 예: 이동평균 크로스 전략, RSI 기반 전략 등.

> canonical exchange 계약 SSOT: [core.md `## Canonical Exchange Vocabulary`](../core/core.md#canonical-exchange-vocabulary).
> `StrategyMeta.exchange`는 `*`가 허용되는 **유일한** 표면이다. 표면별 enforcement 정렬은 #1578에서 다룬다.

봇 배정 시 전략의 `exchange`와 계좌의 `exchange` 호환성을 검증한다. 호환되지 않으면 `IncompatibleExchangeError`를 발생시킨다.

**호환성 검증 매트릭스**:

| 전략 exchange | 계좌 exchange | 결과 |
|--------------|--------------|------|
| `"KRX"` | `KRX` | 허용 |
| `"KRX"` | `NYSE` | **거부** — IncompatibleExchangeError |
| `"NYSE"` | `NYSE` | 허용 |
| `"NYSE"` | `KRX` | **거부** |
| `"*"` | `KRX` | 허용 |
| `"*"` | `NYSE` | 허용 |
| `"*"` | `TEST` | 허용 |

#### Strategy ABC 메서드 시그니처

공개 메서드: `src/ante/strategy/base.py`의 `Strategy`(시그니처와 설명은 소스의 독스트링이 정본이다).

**설계 근거**:

1. **`on_step()` 단일 진입점 (NautilusTrader의 on_bar 패턴 단순화)**
   - NautilusTrader는 on_bar, on_tick, on_quote_tick 등 데이터 타입별 콜백이 분리됨
   - Ante는 봇이 주기적으로 `on_step()`을 호출하는 단일 진입점 방식 채택
   - 전략은 `ctx`를 통해 필요한 데이터를 직접 조회 → 더 유연함
   - 타임프레임(분봉, 일봉 등)에 따른 호출 주기는 봇이 관리

2. **Signal 반환 방식 (FreqTrade의 DataFrame 컬럼 방식 대신)**
   - FreqTrade는 DataFrame 전체를 반환하고 enter/exit 컬럼을 확인
   - Ante는 명시적 Signal 객체를 반환 → 의도가 명확하고 다양한 주문 유형 표현 가능
   - 빈 리스트 반환 = 아무 행동 안 함 (명시적)

3. **`on_fill()`, `on_order_update()`, `on_position_corrected()`, `on_data()` 선택적 이벤트 핸들러**
   - `on_fill()`: 체결 통보로 포지션 추적 + **후속 주문 발행** (매수 체결 → 손절/익절 즉시 등록)
   - `on_order_update()`: 주문 접수 시 order_id 획득, 거부/취소 시 대응
   - `on_position_corrected()`: 대사(Reconciliation)에 의한 포지션 보정 통보 — 전략 내부 상태 갱신
   - `on_data()`: 외부 시그널 채널을 통해 수신된 데이터/주문 지시로 **즉시 주문 발행**. 아웃소싱 전략의 핵심 진입점
   - `on_fill()`과 `on_data()`는 `list[Signal]`을 반환 — 빈 리스트면 후속 주문 없음
   - 구현은 선택 사항 — 필요한 전략만 오버라이드

4. **`get_rules()` 전략별 룰 선언**
   - Rule Engine이 전역 룰과 함께 검증할 수 있도록 전략이 자체 룰을 선언
   - architecture.md의 2중 룰 구조(전역 + 전략별) 구현

#### on_order_update 알림 명세

`Bot.on_order_update`가 변환하여 전략에 전달하는 `update: dict[str, Any]`의
`status` 값과 dict 키 명세는 다음과 같다. `stop_limit`도
같은 콜백으로 전달되며, 별도 콜백은 두지 않는다.

##### 일반 주문 상태값

| `status` | 발생 시점 | 변환 원본 이벤트 | 필수 키 |
|---|---|---|---|
| `submitted` | 브로커가 주문 접수 | `OrderSubmittedEvent` | `order_id`, `status`, `symbol`, `side` |
| `rejected` | 신규 주문 거부 (룰 / 브로커) | `OrderRejectedEvent` | `order_id`, `status`, `symbol`, `side`, `reason` |
| `cancelled` | 주문 취소 완료 | `OrderCancelledEvent` | `order_id`, `status`, `symbol`, `side`, `reason` |
| `failed` | 주문 발행 실패 (네트워크/시스템 오류) | `OrderFailedEvent` | `order_id`, `status`, `symbol`, `side`, `reason` |
| `cancel_failed` | 취소 실패 | `OrderCancelFailedEvent` | `order_id`, `status`, `symbol`, `side`, `reason` |
| `modified` | 정정 완료 (v1=price-only, broker 위임 성공, #2391) | `OrderModifyExecutedEvent` | `order_id`, `status`, `symbol`, `side`, `quantity`(원주문 수량 유지), `reason` |
| `modify_rejected` | 정정 거부 (룰 거부 / 룰 예외 / 계좌 상태 / v1 fail-closed 사유) | `OrderModifyRejectedEvent` | `order_id`, `status`, `symbol`, `side`, `reason` |

##### 스톱지정가 (#3867)

`stop_limit`은 증권사의 주문이고, 전략에는 위의 일반 주문의 상태만 온다.

- 발동과 만료는 알리지 않는다. 전략은 `ctx.get_open_orders()`의 `order_type`, `stop_price`, `submitted_date`로 안다([03-04](03-04-provider-and-views.md)).
- 발동했지만 체결되지 않은 주문은 같은 주문이 지정가로 남아 열려 있다. 부분 체결도 같은 주문의 체결이고, 남은 수량은 장이 끝나면 사라진다(발동 앞뒤의 주문번호가 같다는 것은 해석이다 — [#3844](https://github.com/joshua-jingu-lee/ante/issues/3844)).
- 취소는 듣는다. 정정은 `modify_unsupported_order_type`으로 거부된다 — 취소하고 다시 낸다.
- 전략의 취소는 스텝이 시그널을 낸 뒤에 나가고(체결의 콜백, 주문 갱신의 콜백, 외부 시그널에서 낸 것은 그 스텝이나 다음 스텝에서) 증권사의 답을 기다린다. 그동안 같은 스텝의 뒤 액션과 다음 스텝이 밀린다.
- 걸린 매도는 매도 가능 수량을 묶어 같은 보유의 다른 매도가 증권사에서 거부될 수 있다(추론 — 증권사의 문장으로 확인하지 못했다). 전략은 취소하고 `cancelled`를 본 뒤 판다.

##### 스탑 주문 상태값 (#1336)

아래 상태 셋은 지금 나지 않는다(#3867). `StopOrderManager`에 등록하는 자리가 없고, [#3844](https://github.com/joshua-jingu-lee/ante/issues/3844)의 뒤 단계가 지운다.

| `status` | 발생 시점 | 변환 원본 이벤트 | 필수 키 |
|---|---|---|---|
| `stop_registered` | 등록 직후 (가격 조건이 시스템에 잡힘) | `StopOrderRegisteredEvent` | `order_id` (= `stop_order_id`), `stop_order_id`, `status`, `symbol`, `side`, `quantity`, `stop_price`, `limit_price` |
| `stop_triggered` | 가격 조건 충족 → 일반 주문으로 변환 | `StopOrderTriggeredEvent` | `order_id` (= `stop_order_id`), `stop_order_id`, `status`, `symbol`, `side`, `quantity`, `trigger_price`, `converted_order_type` |
| `stop_expired` | 자동 해제 (세션 종료, 매니저 중지 또는 봇 정지) | `StopOrderExpiredEvent` | `order_id` (= `stop_order_id`), `stop_order_id`, `status`, `symbol`, `reason` |

스탑 알림에서:

- `order_id`에는 `stop_order_id`를 그대로 채워 일반 주문 알림과 dict shape를
  맞춘다 (전략이 후속 `cancel`에 그대로 사용 가능). `stop_order_id`
  키도 명시 식별자로 함께 노출한다. 식별자 자체는 `modify`에도 그대로 쓸 수
  있으나, **stop 주문 자체의 `modify`(정정)는 미지원**(아직 broker에 접수되지
  않아 OrderTracker record가 없음)이라 Gateway가 `modify_rejected`로 거부하므로,
  stop 정정이 필요하면 `cancel` 후 재등록으로 대체한다. (이미 접수된 `open`
  일반 주문의 가격 정정은 broker-level v1=price-only로 지원 — #2391, 고급=#2393.)
- 발동(`stop_triggered`) 알림은 변환된 일반 주문이 자체 라이프사이클 이벤트
  (`OrderSubmittedEvent` 등)를 별도로 발행하므로, 스탑 식별 단위로 받고 싶은
  경우 본 알림으로 분기한다.
- 만료(`stop_expired`) 알림의 `reason` 허용 값: `"session_ended"`,
  `"manager_stopped"`, `"bot_stopped"`, `"account_suspended"` (현재 코드 기준). 추후 `manual_cancel` 등
  도입은 별도 이슈로 분리한다.
