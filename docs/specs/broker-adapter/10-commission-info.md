# Broker Adapter 모듈 세부 설계 - CommissionInfo

> 인덱스: [README.md](README.md)

# CommissionInfo

> 소스: `src/ante/broker/models.py`

정의: `ante.broker.models.CommissionInfo` (코드가 정본이다).

- `buy_commission_rate`: 매수 수수료율 (예: 0.015%)
- `sell_commission_rate`: 매도 수수료율 (세금 포함, 예: 0.195%)

기본값: `buy_commission_rate` = `0.00015`, `sell_commission_rate` = `0.00195`.

> **변경 이유**: 기존 `commission_rate + sell_tax_rate` 분리 방식은 국내주식 전용이었다. 해외주식은 매도 세금 구조가 다르므로, 매수/매도 총비용을 각각 단일 필드로 표현하여 시장에 무관하게 동일한 인터페이스를 제공한다.

### CircuitBreaker

> 소스: `src/ante/broker/circuit_breaker.py`

API 장애 시 연쇄 호출을 방지하는 서킷 브레이커. CLOSED → OPEN → HALF_OPEN 상태 머신.

| 메서드 | 설명 |
|--------|------|
| `check()` | OPEN이면 `CircuitOpenError` 발생 |
| `record_success()` | 성공 기록, HALF_OPEN → CLOSED 전환. OPEN 동안의 성공은 무시한다 |
| `record_failure()` | 실패 기록, 임계치 도달 시 OPEN 전환 |

상태 전환 시 `CircuitBreakerEvent`를 EventBus에 발행한다.

**공유 범위 (normative, #2350)**: 차단기는 **어댑터 인스턴스(=계좌)당 단일**
(`name="kis"`)이며, 주문·조회 모든 경로가 공유하는 `_request()`/`_request_with_cont()`
흐름에 통합된다. 이 단일 차단기는 주문 연쇄 호출 방지(주문 경로 보호)를 1차
목적으로 한다. 단일 인스턴스이므로 한 concern 의 실패 누적이 OPEN 을 유발하면 같은
어댑터의 다른 concern(잔고/포지션 조회, 주문 등)도 `check()` 단계에서 함께 차단된다
(blast radius 경계는 [15-reconciliation.md](15-reconciliation.md) §대사 참조).

**late-ccld TimeoutError 회계 제외 (normative, #2350)**: 체결이력 조회
(`get_order_history` → `inquire-daily-ccld`)의 `TimeoutError` 계열(aiohttp timeout
포함, `TimeoutError` 하위)은 **차단기 회계에 기록되지 않는다**(호출측 opt-out
`cb_exempt_timeout=True`). late-ccld 조회 타임아웃이 어댑터 전역 단일 차단기를
OPEN 시켜 무관한 treasury 잔고/포지션 동기화·주문 경로까지 broker-wide 로 차단하는
cross-concern 결합을 끊기 위함이다. 이 문단의 회계 제외는 **`get_order_history` 경로의
`TimeoutError` 에 한정**되며, HTTP 5xx/`APIError` 등 다른 실패는 기존대로 기록한다
(실제 KIS 서버 장애 보호 유지). 끊긴 동안의 REST 폴링의 시세 조회는 따로 성공과 실패를
모두 기록하지 않는다([api-gateway.md](../api-gateway/api-gateway.md)의 「실시간 시세 연동」). 차단기 상태 머신·에러 분류(`KISErrorClassifier`)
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

**신규 주문의 재송신 금지 (normative, #2911)**: 매수·매도 주문 TR(`VTTC0012U`·`TTTC0012U`·`VTTC0011U`·`TTTC0011U`)은 접수 여부를 알 수 없는 실패에서 다시 보내지 않는다. 그런 실패는 `TimeoutError`, 연결 오류(`ConnectionError`·`OSError` 계열과 aiohttp의 `ClientConnectionError`·`ClientPayloadError` — 응답을 받는 도중의 끊김 포함), HTTP 500·502·503·504 가운데 등록된 KIS 오류 코드(`msg_cd`)가 붙지 않은 것(코드가 없거나 위 「에러 코드 분류」의 어느 목록에도 없는 코드), HTTP 200인데 본문을 해석하지 못한 응답(본문을 디코드하지 못한 것(#3415)과 디코드한 본문이 JSON 객체가 아닌 것 — 빈 본문 포함(#3460) — 을 포함한다), HTTP 200인데 본문의 JSON 객체에 결과 코드(`rt_cd`)가 없거나 빈 값(`null`·빈 문자열)인 응답(`msg_cd`가 붙어 있어도 같다), 결과 코드가 `"0"`인 HTTP 200인데 응답에 주문 번호가 없거나 비어 있거나 문자열이 아닌 것(신규 주문(`place_order`)이 판정한다, #3481)이다. 이 실패는 `APIError(error_code="order_outcome_unknown", retryable=False)`로 끝나고(차단기 기록은 다른 요청과 같은 기준이다), 게이트웨이가 이를 `OrderFailedEvent(error_code="order_outcome_unknown")`과 ERROR 알림 「주문 접수 여부 미상」으로 알린다. 예약 해제·거래 기록은 다른 주문 실패와 같다. 그 밖의 실패 — HTTP 429, 등록된 코드가 붙은 응답(HTTP 200이면 `rt_cd`가 비어 있지 않고 `"0"`이 아닌 것에 한한다), HTTP 200의 거부(`rt_cd`가 비어 있지 않고 `"0"`이 아닌 응답) — 의 재시도 여부는 [07-kis-base-adapter.md](07-kis-base-adapter.md) 「HTTP/Business 에러 분류」의 retryable 우선순위와 `is_retryable_msg_code`의 기존 판정 그대로다(HTTP 200의 거부에서 `msg_cd`가 문자열이 아니면 재시도하지 않는다). 정정·취소 TR(`VTTC0013U`·`TTTC0013U`)과 조회·인증 요청의 재시도는 이 규칙의 대상이 아니다. 게이트웨이의 증권사 제출 호출(`broker.place_order`) 도중에 그 처리가 취소되면(봇 정지·서버 종료 등) 게이트웨이는 같은 `OrderFailedEvent(error_code="order_outcome_unknown")`과 같은 알림을 낸 뒤 취소를 다시 올린다 — `error_message`(알림의 사유)는 제출 도중의 취소임을 적는 정해진 문장이다(#2598). 그 호출 앞(게이트웨이의 한도 대기·브로커 획득·준비 관문)에서 끊긴 주문은 요청이 나가지 않았으므로 아무것도 내지 않는다. 제출 호출이 돌아온 뒤(증권사 응답을 받은 뒤) `OrderSubmittedEvent`의 발행 도중에 처리가 취소되면 게이트웨이는 실패 이벤트도 알림도 내지 않고, 그 주문의 추적 기록을 직접 마친 뒤(이미 있으면 그대로 둔다) 취소를 다시 올린다 — 봇 정지의 정리가 그 기록으로 그 주문을 취소한다(#3406). 알려진 한계: 그 기록 도중에 한 번 더 취소되면 기록이 빠질 수 있다. 서버 종료에서는 그 주문이 증권사에 열린 채 남고 추적 기록만 있다. DB의 이벤트 이력(`event_log`)에는 그 제출 이벤트가 없을 수 있다(이벤트 버스의 메모리 이력에는 남는다). 기록이 저장된 뒤 기록 호출이 돌아오기 전에 끊기면 전략의 열린 주문 조회(인메모리)에서 그 주문이 빠질 수 있다(정지의 정리는 DB를 읽어 영향이 없다). 알리는 도중에 한 번 더 취소되면 실패 이벤트나 알림이 빠질 수 있다. 접수 여부를 자동으로 확인하지는 않는다(#2998).

**오퍼레이션별 기본값**:

| 설정 | config 키 | 기본값 | 설명 |
|------|-----------|--------|------|
| 주문 재시도 | `retry.max_retries_order` | 3 | 주문 API 최대 재시도. 매수·매도 주문은 접수되지 않은 것이 분명한 거부에만 재시도한다(아래 「신규 주문의 재송신 금지」) |
| 조회 재시도 | `retry.max_retries_query` | 2 | 조회 API 최대 재시도 |
| 인증 재시도 | `retry.max_retries_auth` | 2 | 인증 API 최대 재시도 |
| 백오프 기준 | `retry.backoff_base_seconds` | 1.0 | 지수 백오프 기본 대기 시간 |
| 주문 타임아웃 | `timeout.order` | 10초 | 주문 API 타임아웃 |
| 조회 타임아웃 | `timeout.query` | 5초 | 조회 API 타임아웃 |
| 인증 타임아웃 | `timeout.auth` | 10초 | 인증 API 타임아웃 |
| CB 실패 임계치 | `circuit_breaker.failure_threshold` | 5 | OPEN 전환까지 연속 실패 횟수 |
| CB 복구 대기 | `circuit_breaker.recovery_timeout` | 60 | OPEN → HALF_OPEN 대기 시간(초) |

### ~~실시간 스트리밍 — KISStreamClient~~ (스펙 아웃)

> **스펙 아웃**: 오픈 시점에는 실시간 WebSocket 스트리밍을 포함하지 않는다. `KISStreamClient` 및 관련 코드는 별도 스펙으로 재설계 시 반영한다.
