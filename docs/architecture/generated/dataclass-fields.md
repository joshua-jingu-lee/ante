# Ante Dataclass Fields

대상 dataclass의 필드를 소스에서 읽어 정리한 문서입니다.

> 이 문서는 `scripts/generate_dataclass_fields.py`로 자동 생성됩니다. 직접 편집하지 말고 dataclass의 필드나 필드 바로 다음 줄의 속성 독스트링을 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_dataclass_fields.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_dataclass_fields.py --check`

필드는 소스의 순서다. 타입과 기본값은 소스의 표기 그대로다. 기본값이 —인 필드는 만들 때 넘겨야 한다. `default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 적고, 어느 쪽이든 만들 때마다 새로 계산된다. 설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.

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
