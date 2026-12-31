# Broker Adapter 모듈 세부 설계 - BrokerAdapter 인터페이스 (ABC)

> 인덱스: [README.md](README.md)

# BrokerAdapter 인터페이스 (ABC)

구현: `src/ante/broker/base.py` 참조

BrokerAdapter는 증권사 API 어댑터의 추상 기본 클래스다. 생성 시 `config: dict[str, Any]`를 받으며, `is_connected: bool`, `exchange: str`, `currency: str` 상태를 관리한다.

클래스 변수와 인스턴스 속성: `src/ante/broker/base.py`의 `BrokerAdapter`(타입과 기본값은 소스가 정본이다).

### 메서드 시그니처

공개 메서드: `src/ante/broker/base.py`의 `BrokerAdapter`(시그니처와 설명은 소스의 독스트링이 정본이다).

**`get_account_balance()`의 국내 KIS 반환 키**: `cash`(예수금총금액), `cash_d2`(값이 있을 때만), `total_assets`, `purchase_amount`, `eval_amount`, `total_profit_loss`, `substitute_amount`. 해외 어댑터는 `substitute_amount`가 없고 금액의 통화 `currency`를 더한다([09](09-kis-overseas-adapter.md#잔고와-보유)). `purchasable_amount`는 들어 있지 않다(`get_buyable()` 참조).

#### 받는 주문 유형

어댑터는 증권사가 받는 주문 유형만 받는다([D-025](../../decisions/D-025-order-types-follow-the-broker.md)). 어댑터의 답은 클래스 메서드 `accepted_order_types(broker_config)`이고, 정의가 없으면 빈 집합이다. 계좌의 답은 `src/ante/broker/order_types.py`의 `account_order_types`이며 증권사에 연결하지 않는다. 가상 계좌는 같은 타입의 실전 계좌가 받는 유형 가운데 시장가와 지정가만 받는다. 알려진 한계: 모의 여부(`is_paper`)가 인증정보에만 저장된 계좌는 모의투자로 읽는다. 지금의 명령은 그 키를 인증정보에 쓰지 않는다. 받지 않는 유형은 규칙 엔진이 예산을 잡기 전에 거부한다([rule-engine/07](../rule-engine/07-rule-engine-core.md#받지-않는-주문-유형)).

체결 내역이 늦을 때 보유로 체결을 메우는지([18](18-fill-recovery.md) §11)는 어댑터의 답 `backfills_from_holdings()` 하나다(#3968). 기본은 「아니다」이고 국내 KIS 어댑터만 모의투자이면 「그렇다」다.

| 계좌 | 받는 유형 |
|---|---|
| 가상 계좌(`kis-domestic`, `mock`, `test`) | `market`, `limit` |
| `kis-domestic`, 실전투자 | `market`, `limit`, `stop_limit` |
| `kis-domestic`, 모의투자 | `market`, `limit` |
| `mock` | `market`, `limit`, `stop_limit` |
| `test` | `market`, `limit` |
| `kis-overseas`(실전과 가상 모두) | `limit` |
| 정의가 없는 어댑터의 계좌(실전과 가상) | 없음 — 모든 주문을 거부한다 |

`mock`과 `test` 어댑터의 `place_order()`는 받지 않는 유형을 `BrokerError`로 거부한다. 실전투자의 국내 어댑터와 `mock`의 `place_order()`는 `stop_limit`을 받는다([08](08-kis-domestic-adapter.md#스톱지정가의-요청과-취소-3856), [12](12-test-broker-adapter.md#스톱지정가의-대기-주문-3856)). 게이트웨이는 `stop_limit`일 때만 조건 가격을 `stop_price`로 함께 넘긴다([11](11-order-flow.md), #3867).

**`cancel_order()`의 `stop_limit` 인자 (#3856)**: 원주문이 스톱지정가이면 그 지정가와 조건 가격(`StopLimitTerms`)을 키워드 `stop_limit`으로 넘긴다. 기본은 없음이다. 국내 어댑터만 그 값을 쓰고, `mock`과 `test`는 받고 쓰지 않는다.

**`cancel_order()`의 `once` 인자 (#3957)**: 참이면 한 번만 보내고 실패를 차단기에 적지 않는다([10](10-commission-info.md#에러-처리-및-재시도)). 기본은 거짓이고, 게이트웨이는 멈춘 봇의 남은 주문을 다시 취소할 때만 넘긴다. 국내 어댑터만 그 값을 쓰고, `mock`과 `test`는 받고 쓰지 않는다.

**`modify_order()`의 답 (#3946)**: 살아 있는 주문번호의 글이다. 앞의 번호와 같을 수 있다. 고치지 않았으면 `None`이다. 보내지 않았거나 증권사가 분명히 거부했으면 `ModifyNotAppliedError`(`ModifyOrgnoUnavailableError`는 그 하위)다. 성공의 답에서 번호를 읽지 못했거나 답을 받지 못했으면 다른 예외이고, 게이트웨이는 정정이 들어갔는지 모르는 것으로 다룬다. `mock`과 `test`는 없는 주문을, `mock`은 스톱지정가도 `ModifyNotAppliedError`로 거부한다.

**`living_orders()` (#3946)**: 증권사에 살아 있는 주문의 행(번호, 원주문번호, 남은 가능 수량)이다. 가능 수량이 0보다 큰 행만 담는다. 답할 수 없으면 `None`(모름)이고 기반 클래스의 기본도 `None`이다. 부르는 쪽은 답을 나눠 쓰는 `ask_living_orders()`를 쓴다([10](10-commission-info.md#에러-처리-및-재시도)).

**`prepare_order()` (#3963)**: 새 주문을 적고 보내기 전에 할 일을 하고 기다렸는지를 답한다. 기반 클래스의 기본은 기다리지 않고 거짓을 답한다. 해외 어댑터만 일한다([09](09-kis-overseas-adapter.md#거래소와-종목)).

**`cancel_ends()` (#3965)**: 제출일(`YYYYMMDD`)부터 계좌의 오늘까지의 주문마다 「취소로 끝났다」의 근거가 된 취소의 번호들을 준다. 해외 어댑터의 답과 정의는 [09](09-kis-overseas-adapter.md#취소로-끝났다)에 있다. 기반 클래스의 기본은 `None`이다.

**`refuses_cancel()` (#3965)**: 취소가 올린 오류가 증권사의 분명한 거부인지 답한다. 기반 클래스의 기본은 거짓이다. 해외 어댑터의 정의는 [해외의 신규 주문의 표](10-commission-info.md#에러-처리-및-재시도)의 거부와, 남은 수량이 0이라 보내지 않은 [취소](09-kis-overseas-adapter.md#취소)다.

**`place_order()`의 `side` 거부 (#3056)**: `side`가 `"buy"`·`"sell"`이 아니면 어댑터는 체결 시뮬레이션·증권사 요청 전에 `BrokerError`로 거부한다. 대소문자를 바꿔 받지 않는다. 게이트웨이는 다른 `place_order` 실패와 같이 `OrderFailedEvent`로 끝낸다. 정상 경로에서는 규칙 엔진 preflight가 먼저 거부한다(방어 보강).

**시장가 주문과 reserve estimate 의 분리 (#1333)**: `place_order(order_type="market", price=None)` 은 가격을 지정하지 않는 시장가 주문을 의미하며, BrokerAdapter 는 broker 의 시장가 주문 계약을 그대로 사용한다. Treasury 가 시장가 매수 reserve estimate 를 위해 별도로 `get_current_price` 를 호출해 잠금 금액을 산정하지만, 그 quote 는 reserve 산정 입력이지 주문 가격이 아니다. BrokerAdapter 에 새 quote-estimate API 는 추가하지 않는다 — 기본 resolver 경로는 APIGateway / `BrokerAdapter.get_current_price` 다.

**`get_account_positions()` 참고사항**: `get_positions()`와 동일한 API를 호출하되, 대사 전용으로 명시적으로 분리하여 용도를 명확히 한다. 반환 형식: `[{"symbol": "005930", "quantity": 900, "avg_price": 1000.0}, ...]`. 목록이 끝까지 오지 않은 오류(`IncompleteListError`)가 나르는 행에서 국내 어댑터는 되풀이된 행을 그대로 싣고(하나로 세는 것은 [읽는 쪽](15-reconciliation.md)이다), 증권사가 수량을 0이라고 밝힌 행도 싣는다. 해외 어댑터는 종목마다 합친 한 행을 싣고 수량 0의 행은 싣지 않는다

**`get_order_history()` 반환 형식**: `[{"order_id": "...", "symbol": "005930", "side": "buy", "quantity": 100, "filled_quantity": 100, "price": 1000.0, "status": "filled", "timestamp": "..."}, ...]`

**`get_order_history()`의 읽지 못한 칸 (#3903)**: 한국투자증권의 두 어댑터의 행에는 안쪽의 칸 둘이 더 있다. `unread`는 읽지 못한 칸의 이름이고 `order_price`는 행의 주문가다(모르면 `None`). `mock`의 행에는 `order_price`만 더 있고 시장가면 `None`이다. 체결이 있는데 체결가를 모르면 `price`는 0이다. 체결 스케줄러만 읽고 CLI와 IPC의 출력에는 나오지 않는다.

**`get_order_history()`의 스톱지정가의 칸 (#3858)**: 국내 어댑터와 `mock`의 행에는 네 칸이 더 있다. 감시([18 §6.4](18-fill-recovery.md#64-스톱지정가의-감시-3858))가 읽고, CLI와 IPC의 출력에는 나오지 않는다([14](14-cli.md)). 국내 어댑터에서 네 칸을 읽지 못한 것은 해석 오류가 아니다. 해외 어댑터의 행에는 넷 가운데 `original_order_id`만 있다.

| 칸 | 국내 어댑터의 원천(`inquire-daily-ccld`의 `output1`) | 값 |
|---|---|---|
| `original_order_id` | `orgn_odno` | 원주문번호의 문자열. 없거나 문자열이 아니면 `""` |
| `stop_price` | `stpm_cndt_pric` | 조건 가격. 없거나 읽지 못하거나 0보다 크지 않으면 `None` |
| `rejected_quantity` | `rjct_qty` | 거부 수량. 없거나 읽지 못하면 `None`(모름) |
| `cancelled` | `cncl_yn`, `cncl_cfrm_qty`, `cnc_cfrm_qty` | `cncl_yn`이 `Y`이거나 두 수량 가운데 하나라도 0보다 크면 `True`. 그렇지 않고 셋 모두 없거나 비었거나 읽지 못하면 `None`(모름). 나머지는 `False` |

증권사의 자료의 확인 수준(2026-12-26):

| 수준 | 내용 |
|---|---|
| 원문(개발자 포털의 명세) | 표의 칸이 응답에 있다. 칸의 뜻의 설명은 없다 |
| 원문끼리 다르다 | 취소확인수량의 이름이 포털의 명세와 응답 예시에서는 `cncl_cfrm_qty`이고 공식 샘플에서는 `cnc_cfrm_qty`다. 그래서 둘 다 읽는다 |
| 원문(2026-12-28) | 국내의 이력의 응답에는 정정과 취소를 가르는 칸이 없다. `ord_dvsn_name`은 설명이 없고 예시의 값은 `Limit`이다. 해외의 이력에는 `rvse_cncl_dvsn`(`01` 정정, `02` 취소)이 있다 |
| 확인하지 못했다 | 두 이름 가운데 실제로 오는 것, `cncl_yn`이 취소가 아닐 때의 값, 발동한 주문과 자동으로 취소된 주문이 이력에 보이는 꼴, 실전의 당일 이력이 얼마나 늦게 보이는지 |

**`get_order_history()` 날짜 인자 어휘 (#2412)**: `from_date`/`to_date`는 **압축 `YYYYMMDD`**(예: `"20260701"`) 문자열이며, 이것이 어댑터 계약의 단일 어휘다 — 어댑터는 ISO `YYYY-MM-DD`를 해석하지 않는다(새 어댑터도 자체 ISO 파싱을 추가하지 않는다). 이 두 날짜와, 이력의 행이 여덟 자리로 준 날짜는 [계좌의 하루](../core/core.md#계좌의-하루)의 날짜다. 시각으로 준 행은 체결 스케줄러가 그 날짜로 옮긴다. 공개 표면(CLI `ante broker order-history --from/--to`, IPC `broker.order_history` args)의 어휘는 ISO `YYYY-MM-DD`이고, 압축형으로의 변환은 **어댑터 호출 직전 모든 경로**(IPC 핸들러 / CLI 직접 연결 폴백)가 공유 헬퍼 하나 `ante.core.time.iso_to_kis_date`(`src/ante/core/time.py`)를 통과해 수행한다. `None`은 "미지정"이며 어댑터가 기본 구간을 산출한다. KIS 어댑터의 기본 구간(오늘−7일 ~ 오늘)은 오늘의 날짜를 받는 순수 함수 `ante.core.time.default_order_history_range` 하나로 정하고, IPC 핸들러와 CLI는 같은 함수로 빈 쪽을 채운 실효 구간의 역전을 브로커 호출 전에 `INVALID_DATE_RANGE`로 거부한다(#3057). 국내 어댑터는 한국 시각의 오늘을, 해외 어댑터와 검사는 계좌의 하루의 오늘을 넘긴다. 이때도 어댑터에는 받은 값(`None` 포함)을 그대로 넘긴다. 어댑터가 ISO를 받을 수 있다고 가정하면 KIS 구현의 3개월 경계 판정 같은 **문자열 사전순 비교**가 예외도 경고도 없이 조용히 어긋난다(`08-kis-domestic-adapter.md` · `14-cli.md` · `docs/specs/cli/03-commands.md` `broker order-history` 절 참조).

**`get_account_balance()` vs `get_buyable()` 분리 (#2384)**: `purchasable_amount`(주문가능액)의 SSOT는 `get_buyable()`이 반환하는 `order_buyable_amount`(KIS `inquire-psbl-order`의 `nrcvb_buy_amt` — 미수 미사용 매수가능금액, 보수값)다. 무인자 `get_account_balance()`(`inquire-balance`)는 종목 컨텍스트가 없어 주문가능액을 산출할 수 없고, `inquire-balance`의 `psbl_sbst_amt`(예수금 대용가능금액=대용증권 평가 기반)는 현금-only 계좌에서 정상적으로 0이므로 주문가능액과 의미가 다르다(#2384 근본원인). 따라서 `psbl_sbst_amt`는 `get_account_balance()`의 `substitute_amount` 키로 보존하고 `purchasable_amount`로 덮어쓰지 않으며, `get_account_balance()` 반환 dict에서 `purchasable_amount` 키는 **제거**한다(무인자 메서드가 못 구하므로 '없는 게 진실'; CLI/Treasury는 `.get()`/별도 주입으로 처리). 주문가능액은 종목/단가/주문구분을 입력으로 받는 별도 `@abstractmethod` `get_buyable()`로 조회한다. 모의 rate-limit을 위해 두 호출은 분리되어 호출처가 빈도를 독립 제어한다. **결제일(T+2) 반영 매수가능금액은 본 계약 범위 밖이다**(`account/11-scope-out.md:11` 연기 유지 — 결제일 미반영 단순 주문가능액만).

**`cash_d2` 키 (#3092)**: `get_account_balance()`는 체결이 곧바로 반영되는 현금을 `cash_d2` 키로 더 낸다. 기존 `cash`의 뜻·타입은 그대로다. 실전 Treasury의 잔고 동기화는 계좌 잔고를 이 키로 읽는다([treasury/03 「미할당의 산식」](../treasury/03-treasury-model.md#미할당의-산식-3092)).
- **국내 KIS 어댑터**: output2의 `prvs_rcdl_excc_amt`(D+2 예수금)를 넣는다. 필드가 없거나 빈 값·숫자가 아님·유한하지 않음이면 키를 뺀다(예외를 내지 않는다 — 판단 불가는 Treasury가 다룬다). 숫자면 0과 음수도 그대로 넣는다.
- **해외 KIS 어댑터**: 외화의 주문 가능 금액을 넣는다. 읽지 못하면 키를 빼지 않고 오류다([09](09-kis-overseas-adapter.md#잔고와-보유)).
- **가상 어댑터**(`MockBrokerAdapter`/`TestBrokerAdapter`): `cash`와 같은 값을 넣는다. 두 어댑터의 현금은 체결 때 곧바로 바뀌어 D+2의 뜻과 같다.

**`get_buyable()` 어댑터별 반환 정책 (#2384)**: `get_buyable()`는 `BrokerAdapter` ABC의 `@abstractmethod`이므로 모든 어댑터가 구현해야 한다(미구현 시 인스턴스화 불가). 계좌 대표 매수가능액을 물을 때의 대표 종목은 어댑터의 `purchasable_probe_symbol`이 정하고, 기반 클래스(`BrokerAdapter`, `KISBaseAdapter`)에는 값이 없다. 어댑터별 규약은 다음과 같다.
- **KIS 어댑터**(`KISBaseAdapter` `@abstractmethod` → `KISDomesticAdapter` impl, `get_account_balance`과 동형 레이어): `inquire-psbl-order`를 호출해 위 키를 채운다(08-kis-domestic-adapter §inquire-psbl-order 참조).
- **가상 어댑터**(`MockBrokerAdapter`/`TestBrokerAdapter`): 브로커 호출 없이 보유 현금(`cash`) 기반으로 산정한다 — `order_buyable_amount = order_cash = cash`, `max_buyable_amount = cash`, `order_buyable_qty = max_buyable_qty = floor(cash / 단가)`(시장가/`price=None`이면 내부 현재가로 단가 대체, 단가 0이면 수량 0.0). 이 가상 구현으로 ABC 인스턴스화·테스트 경로가 깨지지 않으며 Virtual 모드에서 합리적 값을 반환한다.
- **KISOverseasAdapter**: 금액 셋은 외화의 주문 가능 금액, 수량 둘은 외화의 주문 가능 수량이다([09](09-kis-overseas-adapter.md#잔고와-보유)).
