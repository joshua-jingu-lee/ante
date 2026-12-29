# Broker Adapter 모듈 세부 설계 - CommissionInfo

> 인덱스: [README.md](README.md)

# CommissionInfo

> 소스: `src/ante/broker/models.py`

정의: `ante.broker.models.CommissionInfo` (코드가 정본이다).

- `buy_commission_rate`: 매수 수수료율 (예: 0.015%)
- `sell_commission_rate`: 매도 수수료율 (세금 포함, 예: 0.195%)

기본값: `buy_commission_rate` = `0.00015`, `sell_commission_rate` = `0.00195`. 생성자의 기본값이고, 새 계좌의 요율은 [0이다](06-broker-presets.md).

> **변경 이유**: 기존 `commission_rate + sell_tax_rate` 분리 방식은 국내주식 전용이었다. 해외주식은 매도 세금 구조가 다르므로, 매수/매도 총비용을 각각 단일 필드로 표현하여 시장에 무관하게 동일한 인터페이스를 제공한다.

### CircuitBreaker

> 소스: `src/ante/broker/circuit_breaker.py`

API 장애 시 연쇄 호출을 방지하는 서킷 브레이커. CLOSED → OPEN → HALF_OPEN 상태 머신.

공개 메서드: `src/ante/broker/circuit_breaker.py`의 `CircuitBreaker`(시그니처와 설명은 소스의 독스트링이 정본이다).

상태 전환 시 `CircuitBreakerEvent`를 EventBus에 발행한다.

**공유 범위 (normative, #2350)**: 차단기는 **어댑터 인스턴스(=계좌)당 단일**
(`name="kis"`)이며, 주문·조회 모든 경로가 공유하는 `_request()`/`_request_with_cont()`
흐름에 통합된다. 이 단일 차단기는 주문 연쇄 호출 방지(주문 경로 보호)를 1차
목적으로 한다. 단일 인스턴스이므로 한 concern 의 실패 누적이 OPEN 을 유발하면 같은
어댑터의 다른 concern(잔고/포지션 조회, 주문 등)도 `check()` 단계에서 함께 차단된다
(blast radius 경계는 [15-reconciliation.md](15-reconciliation.md) §대사 참조).
`stop_limit`의 취소만 예외다(아래 「스톱지정가의 거부」).

**late-ccld TimeoutError 회계 제외 (normative, #2350)**: 체결이력 조회
(`get_order_history` → `inquire-daily-ccld`)의 `TimeoutError` 계열(aiohttp timeout
포함, `TimeoutError` 하위)은 **차단기 회계에 기록되지 않는다**(호출측 opt-out
`cb_exempt_timeout=True`). late-ccld 조회 타임아웃이 어댑터 전역 단일 차단기를
OPEN 시켜 무관한 treasury 잔고/포지션 동기화·주문 경로까지 broker-wide 로 차단하는
cross-concern 결합을 끊기 위함이다. 이 문단의 회계 제외는 **`get_order_history` 경로의
`TimeoutError` 에 한정**되며, HTTP 5xx/`APIError` 등 다른 실패는 기록한다(실제 KIS
서버 장애 보호 유지). 예외는 [18 §6.2](18-fill-recovery.md)의 까닭이 있는 조회다.
차단기 상태 머신·에러 분류(`KISErrorClassifier`)
자체는 무변경이고, `check()` 통과는 그대로라 다른 concern 이 연 차단기에는 종속한다.
체결 폴 루프의 steady-state cooldown 은 [18-fill-recovery.md](18-fill-recovery.md)
참조.

**해석하지 못한 200 응답의 회계**: HTTP 200 응답의 본문을 디코드하지 못했거나
JSON이 아니거나 JSON 객체가 아니어서, 또는 `Content-Type`이 JSON이 아니어서
`_handle_response`가 `json.JSONDecodeError`나 `aiohttp.ContentTypeError`를 올리면,
`KISErrorClassifier.classify`가 그 예외를 「재시도 없음·차단기 기록 없음」으로
분류하므로 차단기 회계에 기록되지 않는다.

### 에러 코드 분류

> 소스: `src/ante/broker/error_codes.py`

KIS API 응답 코드를 영구 에러(재시도 불필요)와 일시 에러(재시도 필요)로 분류.

| 상수 | 설명 |
|------|------|
| `PERMANENT_MSG_CODES` | 재시도 불필요 코드 frozenset |
| `TRANSIENT_MSG_CODES` | 재시도 필요 코드 frozenset |
| `RETRYABLE_HTTP_STATUS_CODES` | 500, 502, 503, 429 |

### 에러 처리 및 재시도

KISBaseAdapter는 지수 백오프 방식의 재시도 로직을 내장한다. 토큰 만료는 응답으로 감지하지 않고 어댑터가 기록한 만료 시각(발급 시점 + 24시간)으로만 판정하며, 요청의 매 시도 전송 직전에 그 시각 5분 전을 넘었으면 선제적으로 재발급을 시도한다. 응답을 보고 재인증한 뒤 다시 보내는 경로는 없다(#2908) — 선제 재발급이 놓친 경우(시계 어긋남, KIS 쪽 조기 폐기) 그 요청이 재시도되더라도 기록된 만료 시각 5분 전이 지나기 전에는 같은 토큰으로 다시 보내며, 재발급은 그 시각이 지난 뒤의 선제 확인에서야 시도한다. 모든 API 응답에서 `rt_cd != '0'`이면 `APIError`를 발생시킨다. CircuitBreaker가 `_request()` 흐름에 통합되어, 연속 실패 시 자동으로 요청을 차단한다. 회계 판정은 `to_api_error()` 변환 **전 raw 예외** 기준이며, 재시도 루프에서 `record_failure` 분류이면서 호출측 `cb_exempt_timeout`+`TimeoutError` 조합이 아닐 때만 `record_failure()`를 호출한다. 단, **late-ccld(`get_order_history`) 경로의 `TimeoutError`는 차단기 회계에서 제외**된다(위 CircuitBreaker 절·[18-fill-recovery.md](18-fill-recovery.md) 참조).

**신규 주문의 재송신 금지 (normative, #2911)**: 매수·매도 주문 TR(`VTTC0012U`·`TTTC0012U`·`VTTC0011U`·`TTTC0011U`)은 접수 여부를 알 수 없는 실패에서 다시 보내지 않는다. 그런 실패는 `TimeoutError`, 연결 오류(`ConnectionError`·`OSError` 계열과 aiohttp의 `ClientConnectionError`·`ClientPayloadError` — 응답을 받는 도중의 끊김 포함), HTTP 500·502·503·504 가운데 등록된 KIS 오류 코드(`msg_cd`)가 붙지 않은 것(코드가 없거나 위 「에러 코드 분류」의 어느 목록에도 없는 코드), HTTP 200인데 본문을 해석하지 못한 응답(본문을 디코드하지 못한 것(#3415)과 디코드한 본문이 JSON 객체가 아닌 것 — 빈 본문 포함(#3460) — 을 포함한다), HTTP 200인데 본문의 JSON 객체에 결과 코드(`rt_cd`)가 없거나 빈 값(`null`·빈 문자열)인 응답(`msg_cd`가 붙어 있어도 같다), 결과 코드가 `"0"`인 HTTP 200인데 응답에 주문 번호가 없거나 비어 있거나 문자열이 아닌 것(신규 주문(`place_order`)이 판정한다, #3481)이다. 이 실패는 `APIError(error_code="order_outcome_unknown", retryable=False)`로 끝나고(차단기 기록은 다른 요청과 같은 기준이다), 게이트웨이가 이를 `OrderFailedEvent(error_code="order_outcome_unknown")`과 ERROR 알림 「주문 접수 여부 미상」으로 알린다. 예약 해제·거래 기록은 다른 주문 실패와 같다. 그 밖의 실패 — HTTP 429, 등록된 코드가 붙은 응답(HTTP 200이면 `rt_cd`가 비어 있지 않고 `"0"`이 아닌 것에 한한다), HTTP 200의 거부(`rt_cd`가 비어 있지 않고 `"0"`이 아닌 응답) — 의 재시도 여부는 [07-kis-base-adapter.md](07-kis-base-adapter.md) 「HTTP/Business 에러 분류」의 retryable 우선순위와 `is_retryable_msg_code`의 기존 판정 그대로다(`stop_limit`은 아래 「스톱지정가의 거부」가 먼저다. HTTP 200의 거부에서 `msg_cd`가 문자열이 아니면 재시도하지 않는다). 취소와 조회·인증 요청의 재시도는 이 규칙의 대상이 아니다. 정정은 아래 「정정의 재송신 금지」를 따른다. 게이트웨이의 증권사 제출 호출(`broker.place_order`) 도중에 그 처리가 취소되면(봇 정지·서버 종료 등) 게이트웨이는 같은 `OrderFailedEvent(error_code="order_outcome_unknown")`과 같은 알림을 낸 뒤 취소를 다시 올린다 — `error_message`(알림의 사유)는 제출 도중의 취소임을 적는 정해진 문장이다(#2598). 그 호출 앞(게이트웨이의 한도 대기·브로커 획득·준비 관문)에서 끊긴 주문은 요청이 나가지 않았으므로 보통의 실패(`error_code`가 빈 `OrderFailedEvent`)로 끝난다(#3905). 제출 호출이 돌아온 뒤(증권사 응답을 받은 뒤) `OrderSubmittedEvent`의 발행 도중에 처리가 취소되면 게이트웨이는 실패 이벤트도 알림도 내지 않고, 그 주문의 추적 기록을 직접 마친 뒤(이미 있으면 그대로 둔다) 취소를 다시 올린다 — 봇 정지의 정리가 그 기록으로 그 주문을 취소한다(#3406). 알려진 한계: 그 기록 도중에 한 번 더 취소되면 기록이 빠질 수 있다. 서버 종료에서는 그 주문이 증권사에 열린 채 남고 추적 기록만 있다. DB의 이벤트 이력(`event_log`)에는 그 제출 이벤트가 없을 수 있다(이벤트 버스의 메모리 이력에는 남는다). 기록이 저장된 뒤 기록 호출이 돌아오기 전에 끊기면 전략의 열린 주문 조회(인메모리)에서 그 주문이 빠질 수 있다(정지의 정리는 DB를 읽어 영향이 없다). 알리는 도중에 한 번 더 취소되면 실패 이벤트나 알림이 빠질 수 있다. 접수 여부를 자동으로 확인하지는 않는다(#2998).

**스톱지정가의 거부 (normative, #3856)**: `stop_limit`의 신규 주문과 취소([08 「스톱지정가의 요청과 취소」](08-kis-domestic-adapter.md#스톱지정가의-요청과-취소-3856))에서 아래의 거부는 다시 보내지 않고 곧바로 끝내며 차단기에 기록하지 않는다. 그 밖의 실패의 재시도는 다른 요청과 같고, 신규 주문은 차단기 기록도 그렇다(취소의 차단기는 아래). 시장가와 지정가의 주문과 그 취소에는 적용하지 않는다.

| 보낸 것 | 곧바로 끝내는 거부 |
|---|---|
| 신규 주문, 취소의 둘째 바디 | 오류 코드가 붙은 `APIError`. 그 코드가 `TRANSIENT_MSG_CODES`와 `EGW00133`이 아니고, 위의 접수 여부를 알 수 없는 실패의 정의에도 들지 않아야 한다 |
| 취소의 첫 바디 | `rt_cd`가 거부이고 오류 코드가 붙은 응답. 그 코드가 `TRANSIENT_MSG_CODES`와 `EGW00133`이 아니어야 한다. HTTP 상태는 보지 않으며, 200이 아닌 응답은 `rt_cd`가 `null`이어도 거부로 읽는다. HTTP 200에서 `rt_cd`가 없거나 빈 값이면 거부가 아니다 |

- 취소의 첫 바디가 이렇게 거부되면 둘째 바디를 보낸다. 시간 초과, 코드가 없는 5xx, 일시 코드는 거부가 아니므로 첫 바디를 재시도하고, 끝까지 거부가 오지 않으면 둘째 바디를 보내지 않고 실패로 끝난다. 취소는 다시 보내도 겹치지 않으므로 신규 주문보다 넓게 본다.
- `stop_limit`의 취소(원주문의 값을 받은 취소)는 두 바디 모두 차단기를 보지 않고 실패를 적지도 않는다(#3867). 실패는 차단기의 상태와 횟수와 마지막 실패의 시각을 바꾸지 않는다. 성공은 다른 요청처럼 적는다: 닫혀 있으면 횟수를 지우고, 열려 있는 동안에는 닫지 않고, 다른 요청이 먼저 반쯤 열림으로 바꾼 뒤면 닫는다.
- 한 요청의 재시도 상한을 취소의 두 바디가 나눠 쓴다. 기본값(`DEFAULT_MAX_RETRIES_ORDER`)에서 취소 하나가 보내는 요청은 많아야 다섯이다.
- 신규 `stop_limit`과 시장가와 지정가의 주문과 취소는 차단기를 본다. 대가: 증권사가 답하지 않으면 `stop_limit`의 취소마다 끝까지 기다려 정지의 결과의 알림이 늦다.

**한 번만 보내는 취소 (#3957)**: `cancel_order(once=True)`는 어떤 실패도 다시 보내지 않고 차단기에 적지 않는다. 성공은 다른 요청처럼 적는다. 차단기를 보는 것은 그대로다: 지정가의 취소는 열려 있으면 보내지 않고, `stop_limit`의 취소는 보지 않는다. `stop_limit`의 취소는 첫 바디가 거부되면 둘째 바디를 보내며 저마다 한 번이다. 답이 없거나 끊긴 실패도 글이 있는 `APIError`로 올린다.

**정정의 재송신 금지 (#3946)**: 정정도 위의 접수 여부를 알 수 없는 실패에서 다시 보내지 않고 `APIError(error_code="order_outcome_unknown")`로 끝난다. 취소와 거래 코드가 같으므로 거래 코드가 아니라 호출마다의 표지로 가른다. 분명한 일시 거부는 다시 보낸다. 보내기 앞의 실패(조직번호 미상, 열린 차단기, 인증)와, 신규 주문의 판정으로 접수 여부를 알 수 없는 실패가 아닌 거부(코드가 없는 HTTP 400과 429도)는 `ModifyNotAppliedError`다.

**살아 있는 주문의 조회 (#3946)**: 정정한 주문의 번호를 찾는 `living_orders()`의 조회는 어떤 실패도 차단기에 적지 않고 다시 시도하지 않는다. 차단기가 열려 있으면 묻지 않는다. 성공은 다른 요청처럼 적는다. 계좌의 어댑터마다 조회 하나를 나눠 쓴다: 겹친 물음은 같은 요청을 기다리고, 성공의 답은 10초, 실패의 답은 60초 동안 다시 묻지 않는다. 묻기 시작한 때가 그 정정보다 앞인 답은 쓰지 않는다. 체결의 폴은 폴마다 새로 묻는다. 묻고 5초가 지나면 기다리던 쪽은 모름으로 읽고, 나간 요청은 끊지 않는다. 대가: 이 조회는 요청의 빈도 제한의 한 자리를 쓴다. 같은 계좌의 다른 흐름의 취소가 그 한 자리(1.15초)까지 밀릴 수 있다. 번호를 모르는 주문을 가진 봇의 정지와 계좌나 전체의 정지가 겹치면, 계좌의 정리가 그 봇을 기다리므로 다른 봇의 취소가 조회의 기한(5초)까지 밀릴 수 있다. 정정한 주문의 취소도 정정하지 않은 주문의 취소처럼 한도를 나눠 쓴다.

**오퍼레이션별 기본값**: `src/ante/broker/kis.py`의 `DEFAULT_MAX_RETRIES_*`·`DEFAULT_BACKOFF_BASE`·`DEFAULT_TIMEOUT_*`·`DEFAULT_CB_*` 상수와 `KISBaseAdapter.__init__`이 읽는 `broker_config` 키(`retry.*`·`timeout.*`·`circuit_breaker.*`, 시간은 초). 기본값에서 KIS의 취소 한 번은 HTTP만 최대 47초(시도 4회 × 10초, 시도 사이 1·2·4초), `stop_limit`의 취소는 최대 약 57초(요청 다섯과 대기 7초)이고 토큰 갱신과 호출 한도 대기가 더해진다.
