# Ante Dataclass Fields

대상 dataclass의 필드를 소스에서 읽어 정리한 문서입니다.

> 이 문서는 `scripts/generate_dataclass_fields.py`로 자동 생성됩니다. 직접 편집하지 말고 dataclass의 필드나 필드 바로 다음 줄의 속성 독스트링을 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_dataclass_fields.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_dataclass_fields.py --check`

필드는 소스의 순서다. 타입과 기본값은 소스의 표기 그대로다. 기본값이 —인 필드는 만들 때 넘겨야 한다. `default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 적고, 어느 쪽이든 만들 때마다 새로 계산된다. 설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.

## Account

> 소스: `src/ante/account/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `account_id` | `str` | — | 계좌의 고유 ID(영문·숫자·하이픈, 3자 이상 30자 이하). 형식과 정책은 `ante.core.account_id`가 정한다. |
| `name` | `str` | — |  |
| `exchange` | `str` | — | 대상 거래소 코드. 새로 만들 때 `CANONICAL_EXCHANGES`의 값(`KRX`·`NYSE`·`NASDAQ`·`AMEX`·`TEST`)만 받는다. |
| `currency` | `str` | — | 거래 통화의 ISO 4217 코드(예: `KRW`). |
| `timezone` | `str` | `"Asia/Seoul"` | 거래소 현지 시간대의 IANA 이름. 새로 만들 때와 고칠 때 검사한다. |
| `timezone_invalid` | `bool` | `False` | DB에서 읽을 때 저장된 시간대가 IANA 이름이 아니면 켜진다. 시간대를 유효한 값으로 고치면(`ante account repair-timezone`) 꺼진다. |
| `trading_hours_start` | `str` | `"09:00"` | 거래 시작 시각(현지 시간, `HH:MM`). |
| `trading_hours_end` | `str` | `"15:30"` | 거래 종료 시각(현지 시간, `HH:MM`). |
| `trading_mode` | `TradingMode` | `TradingMode.VIRTUAL` |  |
| `broker_type` | `str` | `"test"` | 브로커 어댑터의 종류. 새로 만들 때 `BROKER_PRESETS`의 키만 받는다. 기본값 `"test"`는 이 값을 넘기지 않고 직접 만들 때만 쓰인다. |
| `credentials` | `dict[str, str]` | `dict()` | 브로커 인증 정보. DB에는 암호화해 저장한다. |
| `broker_config` | `dict[str, Any]` | `dict()` | 브로커 동작 설정(예: KIS의 `is_paper`). |
| `buy_commission_rate` | `Decimal` | `Decimal("0")` |  |
| `sell_commission_rate` | `Decimal` | `Decimal("0")` | 매도 수수료율. 세금을 포함한 율이다. |
| `market_order_reserve_buffer_rate` | `Decimal` | `Decimal("0")` | 시장가 매수의 예약 금액에 더하는 여유율. Treasury가 예약의 기준을 `quantity * quote * (1 + 이 값)`으로 잡는다. 계좌를 만드는 명령은 이 값을 생략하면 증권사 프리셋의 값을 넣는다. |
| `status` | `AccountStatus` | `AccountStatus.ACTIVE` |  |
| `created_at` | `datetime \| None` | `None` |  |
| `updated_at` | `datetime \| None` | `None` |  |

## BacktestConfig

> 소스: `src/ante/backtest/config.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `strategy_path` | `str` | `""` |  |
| `symbols` | `list[str]` | `list()` |  |
| `timeframe` | `str` | `"1d"` |  |
| `exchange` | `str` | `"KRX"` | 데이터 조회와 가상 체결의 거래소. `BacktestService._validate_config`가 정규 거래소 코드가 아니면 거부한다(dataclass 자체는 검증하지 않는다). |
| `start_date` | `str` | `""` |  |
| `end_date` | `str` | `""` |  |
| `initial_balance` | `float` | `10_000_000.0` |  |
| `buy_commission_rate` | `float` | `0.00015` | `kis-domestic` 프리셋(`account/presets.py`)의 값과 같은 리터럴이다. 계좌를 읽지 않는다. |
| `sell_commission_rate` | `float` | `0.00195` | `kis-domestic` 프리셋(`account/presets.py`)의 값과 같은 리터럴이다. 계좌를 읽지 않는다. |
| `slippage_rate` | `float` | `0.001` |  |
| `data_paths` | `list[str]` | `["data/"]` | 첫 항목만 데이터 읽기와 결과 저장에 쓴다. 서비스의 경로에서는 설정에 `data_paths`가 없으면 `data_path`나 서비스의 데이터 경로 하나로 채운다. |

## DatasetInfo

> 소스: `src/ante/backtest/config.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `symbol` | `str` | `""` |  |
| `timeframe` | `str` | `""` |  |
| `row_count` | `int` | `0` |  |
| `start_date` | `str` | `""` | 적재한 첫 행의 `timestamp`의 문자열. 빈 데이터면 `""`. |
| `end_date` | `str` | `""` | 적재한 끝 행의 `timestamp`의 문자열. 빈 데이터면 `""`. |
| `data_dir` | `str` | `""` | 종목의 데이터 디렉터리의 경로(`ohlcv/<타임프레임>/<거래소>/<종목>`). |
| `file_count` | `int` | `0` | `data_dir`의 `*.parquet` 파일 수(적재한 기간과 무관하다). |

## BacktestTrade

> 소스: `src/ante/backtest/result.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `timestamp` | `datetime` | — |  |
| `symbol` | `str` | — |  |
| `side` | `str` | — | `"buy"` 또는 `"sell"`. 실행기가 다른 값의 시그널을 버린다. |
| `quantity` | `float` | — |  |
| `price` | `float` | — | 봉의 가격에 매수는 `1 + slippage_rate`를, 매도는 `1 - slippage_rate`를 곱한 체결가. 지정가로 체결되는 주문은 지정가보다 불리하지 않게 자른다. |
| `commission` | `float` | — |  |
| `slippage` | `float` | — | `abs(체결가 - 봉의 가격) * 수량`. |
| `reason` | `str` | `""` | 시그널의 `reason`. |
| `exchange` | `str` | `"KRX"` |  |
| `order_type` | `str` | `"market"` | 체결된 주문의 유형 `"market"` / `"limit"` — 스톱은 라이브의 스톱 변환과 같은 규칙(`stop` → `"market"`, `stop_limit` → `"limit"`). |

## BacktestResult

> 소스: `src/ante/backtest/result.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `strategy_name` | `str` | — |  |
| `strategy_version` | `str` | — |  |
| `start_date` | `str` | — |  |
| `end_date` | `str` | — |  |
| `initial_balance` | `float` | — |  |
| `final_balance` | `float` | — | 마지막 자산 곡선의 `equity`(현금과 평가액의 합). 곡선이 비면 현금. |
| `total_return` | `float` | — | 백분율: (`final_balance` - `initial_balance`) / `initial_balance` * 100. 초기 자금이 0 이하면 0.0(`executor.run`). |
| `trades` | `list[BacktestTrade]` | `list()` |  |
| `equity_curve` | `list[dict[str, Any]]` | `list()` | 스텝마다 `timestamp`(문자열)·`equity`·`balance`(현금)를 담는 한 점. |
| `metrics` | `dict[str, Any]` | `dict()` | `calculate_metrics`의 결과에 매수·매도 건수와 슬리피지의 합(`buy_trades`·`sell_trades`·`total_slippage`)을 더한 것. |
| `config` | `BacktestConfig` | `BacktestConfig()` |  |
| `datasets` | `list[DatasetInfo]` | `list()` |  |
| `result_path` | `str` | `""` | 결과 JSON의 경로. `BacktestService.run`이 저장한 뒤 채우고, 저장하지 못하면 빈 문자열. |

## BotConfig

> 소스: `src/ante/bot/config.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `bot_id` | `str` | — | 봇의 고유 ID. 새로 만들 때만 `BOT_ID_PATTERN`(영문·숫자·밑줄·하이픈, 3자 이상 30자 이하)으로 검사한다. |
| `strategy_id` | `str` | — | 전략 레지스트리에 등록된 전략의 ID. 봇을 되살리거나 전략을 바꿀 때 레지스트리에서 찾아 로드하고, 없으면 거부한다. |
| `name` | `str` | `""` |  |
| `account_id` | `str` | `""` | 소속 계좌 ID. `""`·`"default"`·형식 위반은 만들 때 거부되므로 사실상 필수다. 생성 후 바꿀 수 없다(`update_bot`이 거부한다). |
| `interval_seconds` | `int` | `60` | `on_step()` 호출 주기(초). 스텝이 끝난 뒤 이만큼 쉬고 다음 스텝을 부른다. |
| `auto_restart` | `bool` | `True` | 봇 에러(`BotErrorEvent`) 뒤 자동으로 다시 시작하는가. 다시 시작은 `restart_cooldown_seconds`초 뒤에, `max_restart_attempts`회까지 한다. |
| `max_restart_attempts` | `int` | `3` |  |
| `restart_cooldown_seconds` | `int` | `60` | 자동 재시작 전에 기다리는 시간(초). |
| `step_timeout_seconds` | `int` | `30` | `on_step()` 한 번의 시간 제한(초). 넘으면 경고 로그를 남기고 연속 실패로 세며, 연속 실패가 한도에 이르면 봇이 ERROR가 된다. |
| `max_signals_per_step` | `int` | `50` | 한 스텝에서 허용하는 최대 시그널 수. 초과하면 그 스텝의 시그널을 모두 거부한다. |

## APIRequest

> 소스: `src/ante/gateway/queue.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `priority` | `RequestPriority` | — |  |
| `method` | `str` | — |  |
| `endpoint` | `str` | — |  |
| `params` | `dict[str, Any] \| None` | `None` |  |
| `data` | `dict[str, Any] \| None` | `None` |  |
| `requester_id` | `str` | `""` |  |
| `future` | `asyncio.Future[Any] \| None` | `None` |  |

## StopOrder

> 소스: `src/ante/gateway/stop_order.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `stop_order_id` | `str` | — | `stop-` 뒤에 uuid4의 16진 12자를 붙인 ID. `register`가 만든다. |
| `order_id` | `str` | — | 이 스탑을 등록시킨 승인 주문의 ID(`_on_order_approved`). |
| `bot_id` | `str` | — |  |
| `strategy_id` | `str` | — |  |
| `symbol` | `str` | — |  |
| `side` | `str` | — | `"buy"` 또는 `"sell"`. 발동의 판정은 `"buy"`가 아니면 매도로 본다. |
| `quantity` | `float` | — |  |
| `order_type` | `str` | — | `"stop_limit"`이면 발동 때 `limit_price`의 지정가로, 그 밖이면 시장가로 바뀐다(`_trigger_order`). |
| `stop_price` | `float` | — | 매수는 현재가가 이 값 이상, 매도는 이하일 때 발동한다. |
| `limit_price` | `float \| None` | — | `stop_limit`이 발동할 때의 지정가. 다른 유형의 발동에서는 쓰지 않는다. |
| `trading_session` | `str` | — | `"regular"`(KST 09:00–15:30) 또는 `"extended"`(KST 08:30–18:00). |
| `account_id` | `str` | — |  |
| `registered_at` | `datetime` | `clock.now(UTC)` | 등록 시각(UTC). `register`가 그 처리의 시각으로 채운다. |
| `triggered` | `bool` | `False` | 발동하면 참. `triggered`나 `expired`가 참이면 활성 목록에서 빠지고 다시 종결하지 않는다. |
| `expired` | `bool` | `False` | 만료되거나 취소되면 참(`cancel`·`_do_expire_order`·`expire_for_bot`). |
| `exchange` | `str` | `"KRX"` |  |
| `entered_session` | `bool` | `False` | 등록된 뒤 자기 세션의 시간에 실 거래소의 틱(종목과 계좌를 가리지 않는다)이 오거나, 자기 세션의 시간 안에 그날(KST) 그 세션이 실 틱으로 확인된 뒤 등록되면 참. 참인 주문만 세션을 벗어난 sweep에서 `session_ended`로 만료된다. |

## StrategyReport

> 소스: `src/ante/report/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `report_id` | `str` | — |  |
| `strategy_name` | `str` | — |  |
| `strategy_version` | `str` | — |  |
| `strategy_path` | `str` | — |  |
| `status` | `ReportStatus` | — |  |
| `submitted_at` | `datetime` | — |  |
| `submitted_by` | `str` | `"agent"` |  |
| `backtest_period` | `str` | `""` | 사람이 읽는 기간(예: "2024-01 ~ 2026-03"). 형식은 검사하지 않는다. |
| `backtest_run_id` | `str` | `""` | 참조한 백테스트의 run_id. 빈 문자열은 참조 없음. CLI `--run` 또는 제출 payload의 `backtest_run_id`로 지정하고(비어 있지 않은 `--run`이 이긴다), 비어 있지 않으면 백테스트의 실행 기록에서 존재를 검증한 뒤 저장한다. |
| `total_return_pct` | `float` | `0.0` | 백분율. |
| `total_trades` | `int` | `0` |  |
| `sharpe_ratio` | `float \| None` | `None` |  |
| `max_drawdown_pct` | `float \| None` | `None` | 백분율. |
| `win_rate` | `float \| None` | `None` | 백분율 0.0~100.0. 제출과 저장이 범위 밖의 값을 거부한다. |
| `summary` | `str` | `""` |  |
| `rationale` | `str` | `""` |  |
| `risks` | `str` | `""` |  |
| `recommendations` | `str` | `""` |  |
| `detail_json` | `str` | `"{}"` | JSON 문자열. 키의 구조는 리포트 저장소 스펙의 「detail_json 내부 구조」. |
| `user_notes` | `str` | `""` |  |
| `reviewed_at` | `datetime \| None` | `None` | 검토 시각. UTC로 저장한다. 이 규칙 이전의 옛 값은 시간대 없이 저장돼 있어 KST로 읽는데, 기록한 호스트의 로컬 시각이라 호스트가 KST가 아니던 설치에서는 실제 시각과 다르다(이 값은 출력되지 않는다). |

## RuleEvaluation

> 소스: `src/ante/rule/base.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `rule_id` | `str` | — |  |
| `rule_name` | `str` | — |  |
| `result` | `RuleResult` | — |  |
| `action` | `RuleAction` | — |  |
| `message` | `str` | — |  |
| `metadata` | `dict[str, Any]` | `dict()` |  |

## RuleContext

> 소스: `src/ante/rule/base.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `bot_id` | `str` | `""` | 엔진은 주문과 정정의 평가마다 채운다(기본값은 직접 만들 때만 남는다). |
| `account_id` | `str` | `""` | 엔진은 자기 계좌의 ID를 채운다. `""`은 `__post_init__`이 거부하므로 사실상 필수다. |
| `strategy_id` | `str` | `""` | 엔진은 주문과 정정의 평가마다 채운다(기본값은 직접 만들 때만 남는다). |
| `symbol` | `str` | `""` | 종목 코드. 엔진은 주문과 정정의 평가마다 이벤트의 값을 넘긴다. 정정 평가에서는 이벤트에 종목과 방향이 둘 다 비었을 때만 엔진이 같은 계좌의 주문 기록으로 채운다. |
| `side` | `str` | `""` | 주문 방향(주문 평가에서는 매수 `"buy"`, 매도 `"sell"`). 엔진은 이벤트의 값을 넘긴다. 정정 평가에서는 이벤트에 종목과 방향이 둘 다 비었을 때만 엔진이 같은 계좌의 주문 기록으로 채운다. |
| `quantity` | `float` | `0.0` | 주문 수량. 엔진은 주문과 정정의 평가마다 채운다. 주문 평가에서는 엔진의 사전 검사를 거친 유한한 양수다. |
| `order_type` | `str` | `"market"` | 주문 유형. 엔진은 주문 평가에서 주문의 유형을, 정정 평가에서 `"limit"`을 채운다(기본값은 직접 만들 때만 남는다). |
| `price` | `float \| None` | `None` | 주문 가격. 엔진이 넘기는 값은 있으면 엔진의 검사를 거친 유한한 양수다. 주문 평가에서 지정가와 `stop_limit`은 값이 있고, 시장가는 `None`일 수 있다. |
| `exchange` | `str` | `"KRX"` | 엔진은 이 필드를 넘기지 않는다(직접 만들 때의 기본값만 남는다). |
| `currency` | `str` | `"KRW"` | 계좌의 통화 코드. 계좌 서비스가 없거나 조회가 실패하면 기본값이 남는다. |
| `current_price` | `float` | `0.0` |  |
| `current_position` | `float` | `0.0` |  |
| `available_balance` | `float` | `0.0` | 엔진은 이 필드를 넘기지 않는다(직접 만들 때의 기본값만 남는다). |
| `bot_allocated_budget` | `float` | `0.0` | Treasury가 봇에 할당한 예산. |
| `unrealized_pnl` | `float` | `0.0` |  |
| `account_status` | `str` | `"active"` | 계좌 상태(`Account.status`의 값). 계좌 서비스가 없거나 조회가 실패하면 기본값이 남는다. |
| `daily_pnl` | `float` | `0.0` | 계좌의 당일(KST) 실현 손익의 합. |
| `total_pnl` | `float` | `0.0` | Treasury 요약의 총 손익(`total_profit_loss`). |
| `prev_day_total_asset` | `float` | `0.0` | KST 오늘보다 앞선 가장 최근 일별 스냅샷의 `total_asset`. |
| `total_asset` | `float` | `0.0` | Treasury 요약의 총 평가 자산(`total_evaluation`). |
| `total_exposure` | `float` | `0.0` | Treasury 요약의 Ante 평가 금액(`ante_eval_amount`). |
| `trading_hours_start` | `str` | `"09:00"` | 계좌의 거래 시작 시각(현지 시간, `HH:MM`). 계좌 서비스가 없거나 조회가 실패하면 기본값이 남는다. |
| `trading_hours_end` | `str` | `"15:30"` | 계좌의 거래 종료 시각(현지 시간, `HH:MM`). 계좌 서비스가 없거나 조회가 실패하면 기본값이 남는다. |
| `timezone` | `str` | `"Asia/Seoul"` | 계좌의 거래소 시간대(IANA 이름). 계좌 서비스가 없거나 조회가 실패하면 기본값이 남는다. |
| `metadata` | `dict[str, Any]` | `dict()` |  |

## EvaluationResult

> 소스: `src/ante/rule/base.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `overall_result` | `RuleResult` | — |  |
| `evaluations` | `list[RuleEvaluation]` | `list()` |  |
| `rejection_reason` | `str` | `""` |  |
| `actions` | `list[RuleAction]` | `list()` |  |

## Signal

> 소스: `src/ante/strategy/base.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `symbol` | `str` | — |  |
| `side` | `str` | — | `"buy"` 또는 `"sell"`. 그 밖의 값은 주문이 되지 않는다. |
| `quantity` | `float` | — |  |
| `order_type` | `str` | `"market"` | `"market"`·`"limit"`·`"stop"`·`"stop_limit"` 가운데 하나. 그 밖의 값은 체결되지 않는다. |
| `price` | `float \| None` | `None` | `limit`·`stop_limit`의 지정가. 없으면 그 주문은 체결되지 않는다. |
| `stop_price` | `float \| None` | `None` | `stop`·`stop_limit`의 트리거 가격. 없으면 그 주문은 체결되지 않는다. |
| `reason` | `str` | `""` |  |
| `trading_session` | `str` | `"regular"` | 봇은 이 값을 주문 요청에 옮기지 않는다. |

## OrderAction

> 소스: `src/ante/strategy/base.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `action` | `str` | — | `"cancel"` 또는 `"modify"`. 실전에서 정정은 가격만 바꾼다. |
| `order_id` | `str` | — |  |
| `quantity` | `float \| None` | `None` | 실전에서 `None`·`0`·원주문의 수량이 아니면 정정이 거부된다. |
| `price` | `float \| None` | `None` | 실전에서 정정의 새 가격. 유한한 양수가 아니거나 매수에서 원주문가보다 높으면 정정이 거부된다. |
| `reason` | `str` | `""` |  |

## StrategyRecord

> 소스: `src/ante/strategy/registry.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `strategy_id` | `str` | — | `{name}_v{version}` 꼴의 고유 ID. 등록 때 메타데이터의 이름과 버전으로 만든다. |
| `name` | `str` | — |  |
| `version` | `str` | — |  |
| `filepath` | `str` | — | 로드하는 전략 파일의 경로. 등록 때 만든 관리 사본의 경로이고, 이행 전의 행은 원본 경로다. |
| `status` | `StrategyStatus` | — |  |
| `registered_at` | `datetime` | — |  |
| `description` | `str` | `""` |  |
| `author_name` | `str` | `"agent"` |  |
| `author_id` | `str` | `"agent"` |  |
| `validation_warnings` | `list[str]` | `list()` |  |
| `rationale` | `str` | `""` | 투자 논거. 전략을 등록할 때 받는다. |
| `risks` | `list[str]` | `list()` | 주요 리스크의 목록. 전략을 등록할 때 받고, DB에는 JSON 배열의 문자열로 저장한다. |
| `source_filepath` | `str` | `""` | 제출 때 받은 원본 경로. 이행 전의 행은 `""`. |

## ValidationResult

> 소스: `src/ante/strategy/validator.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `valid` | `bool` | — |  |
| `errors` | `list[str]` | `list()` |  |
| `warnings` | `list[str]` | `list()` |  |

## TradeRecord

> 소스: `src/ante/trade/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `trade_id` | `UUID \| str` | — | 행의 고유 ID. 증권사 체결과 대사 보정의 행은 새 UUID4, 가상 체결의 행은 내부 주문 ID에서 만든 UUID5, 거부·실패·취소·정정의 행은 그 이벤트의 `event_id`. DB에서 UUID로 파싱하지 못하면 저장된 문자열 그대로. |
| `bot_id` | `str` | — |  |
| `strategy_id` | `str` | — |  |
| `symbol` | `str` | — |  |
| `side` | `str` | — | `"buy"` 또는 `"sell"`. 대사 보정의 행은 `"adjustment"`. |
| `quantity` | `float` | — | 체결의 행은 그 체결의 수량(증권사 체결은 누적 체결 수량의 증분), 거부·실패의 행은 요청 수량, 취소의 행은 0.0, 정정의 행은 원주문 수량, 대사 보정의 행은 보정 전후 수량의 차의 절댓값. |
| `price` | `float` | — | 체결의 행은 체결 평균가, 거부의 행은 요청 가격(없으면 0.0), 정정의 행은 정정한 새 가격, 실패·취소·대사 보정의 행은 0.0. |
| `status` | `TradeStatus` | — |  |
| `order_type` | `str` | `""` | 거부·실패의 행은 요청의 종류(`stop`·`stop_limit` 포함), 체결의 행은 실제로 제출된 종류(스탑이 트리거된 뒤에는 `market`/`limit`), 취소·정정·대사 보정의 행은 `""`. |
| `reason` | `str` | `""` | 거부·실패·취소·정정의 행에는 그 사건의 사유, 대사 보정의 행에는 그 표지, 체결의 행에는 비어 있다. 시그널의 사유의 원문은 이벤트 로그의 주문 요청 이벤트에 있다. |
| `commission` | `float` | `0.0` | 체결의 수수료. 기록하는 길은 가상 체결의 행뿐이다. |
| `timestamp` | `datetime \| None` | `None` | 증권사 체결의 행은 체결을 적용한 시각, 가상 체결의 행은 가상 체결의 시각, 거부·실패·취소·정정의 행은 그 이벤트를 만든 시각, 대사 보정의 행은 보정을 기록한 시각. |
| `order_id` | `str \| None` | `None` | 내부 주문 ID. 증권사 주문 번호는 저장되지 않는다. v0.13.0까지 저장된 거부·실패의 행은 None이고, 대사 보정의 행은 None일 수 있다. |
| `exchange` | `str` | `"KRX"` |  |
| `account_id` | `str` | `""` |  |
| `currency` | `str` | `"KRW"` |  |

## PositionSnapshot

> 소스: `src/ante/trade/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `bot_id` | `str` | — |  |
| `symbol` | `str` | — |  |
| `quantity` | `float` | — | `0`이면 청산된 포지션이고, 기본 조회에서 빠진다. |
| `avg_entry_price` | `float` | — |  |
| `realized_pnl` | `float` | `0.0` |  |
| `updated_at` | `str` | `""` |  |
| `exchange` | `str` | `"KRX"` |  |
| `account_id` | `str` | `""` | `""`·`"default"`·형식에 맞지 않는 값은 `__post_init__`이 거부한다. |

## DailySummary

> 소스: `src/ante/trade/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `date` | `str` | — | KST의 날짜(`YYYY-MM-DD`). |
| `realized_pnl` | `float` | — |  |
| `trade_count` | `int` | — | 체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다. |
| `win_rate` | `float` | — | `trade_count` 가운데 손익이 0보다 큰 매도의 비율(0~1). |

## WeeklySummary

> 소스: `src/ante/trade/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `week_start` | `str` | — | 그 주의 월요일의 KST 날짜(`YYYY-MM-DD`). |
| `week_end` | `str` | — | 그 주의 일요일의 KST 날짜(`YYYY-MM-DD`). |
| `realized_pnl` | `float` | — |  |
| `trade_count` | `int` | — | 체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다. |
| `win_rate` | `float` | — | `trade_count` 가운데 손익이 0보다 큰 매도의 비율(0~1). |

## MonthlySummary

> 소스: `src/ante/trade/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `year` | `int` | — | KST 기준의 연도. |
| `month` | `int` | — | KST 기준의 월(1~12). |
| `realized_pnl` | `float` | — |  |
| `trade_count` | `int` | — | 체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다. |
| `win_rate` | `float` | — | `trade_count` 가운데 손익이 0보다 큰 매도의 비율(0~1). |

## PerformanceMetrics

> 소스: `src/ante/trade/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `total_trades` | `int` | `0` | 체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다. |
| `winning_trades` | `int` | `0` |  |
| `losing_trades` | `int` | `0` |  |
| `win_rate` | `float` | `0.0` | `winning_trades / total_trades`(0.0에서 1.0의 비율). 매도가 없으면 0.0. |
| `total_pnl` | `float` | `0.0` | 실현 손익(포지션 이력 행의 `pnl`)의 합. |
| `total_commission` | `float` | `0.0` |  |
| `net_pnl` | `float` | `0.0` | 수수료를 거래마다 한 번 뺀 값(`total_pnl - (total_commission - 이력 행이 있는 매도의 수수료의 합)`). 이력 행이 있는 매도의 수수료는 그 `pnl`에 이미 빠져 있으므로 다시 빼지 않는다. |
| `avg_profit` | `float` | `0.0` | 수익 매도만의 평균 수익. 수익 매도가 없으면 0.0. |
| `avg_loss` | `float` | `0.0` | 손실 매도만의 평균 손실(양수). 손실 매도가 없으면 0.0. |
| `profit_factor` | `float` | `0.0` | 총 수익 / 총 손실. 손실이 0이면 `inf`이고, 체결 거래가 없으면 기본값 0.0. |
| `max_drawdown` | `float \| None` | `0.0` | 실현 손익 곡선의 고점 대비 최대 하락의 비율(1.0이 100%, 시작 자본보다 크게 잃으면 1을 넘는다). 매도가 없으면 0.0이고, 그 밖에 시작 자본을 알 수 없으면 `None`. |
| `max_drawdown_amount` | `float` | `0.0` |  |
| `sharpe_ratio` | `float \| None` | `None` | 샤프 비율 — 백테스트와 같은 정의(일간 수익률, `√252` 연환산, 무위험 이자율 0). 값을 내지 않는 경우는 성과 추적 스펙의 「샤프 비율」. |
| `first_trade_at` | `datetime \| None` | `None` |  |
| `last_trade_at` | `datetime \| None` | `None` |  |
| `active_days` | `int` | `0` | 체결 거래(매수 포함)가 있는 KST 날짜의 수. |

## BotBudget

> 소스: `src/ante/treasury/models.py`

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `bot_id` | `str` | — |  |
| `account_id` | `str` | — |  |
| `allocated` | `float` | `0.0` |  |
| `available` | `float` | `0.0` |  |
| `reserved` | `float` | `0.0` | 체결되지 않은 매수 주문에 잡아 둔 금액. |
| `spent` | `float` | `0.0` | 매수 체결의 비용(수수료 포함)의 누적. |
| `returned` | `float` | `0.0` | 매도 체결의 수령액(수수료를 뺀 값)의 누적. |
| `last_updated` | `datetime` | `clock.now(UTC)` |  |
