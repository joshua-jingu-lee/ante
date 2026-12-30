# Broker Adapter 모듈 세부 설계 - KISBaseAdapter — KIS 공통 레이어

> 인덱스: [README.md](README.md)

# KISBaseAdapter — KIS 공통 레이어

구현: `src/ante/broker/kis.py` 참조

KISBaseAdapter는 한국투자증권 Open API의 국내/해외 공통 로직을 추상화하는 중간 계층이다. `BrokerAdapter`를 상속하며, 시장별 서브클래스(`KISDomesticAdapter`, `KISOverseasAdapter`)가 이를 상속한다.

### 공통 로직

| 항목 | 설명 |
|------|------|
| OAuth2 인증 | 토큰 발급·갱신·만료 관리 (동일 APP KEY) |
| HTTP 클라이언트 | aiohttp 세션, 헤더 구성, 에러 파싱 |
| 요청 창 | 한 프로세스 안에서 계좌마다(계좌마다 어댑터가 하나) 단조 시계의 미끄러지는 창으로 센다 — 어느 1.15초 구간에도 실전 3회·모의 1회 이하(`_rate_limit_per_window`; 1초에 전송·도착의 흔들림 여유 0.15초를 더함). 넘치면 기다린다. 요청 함수(`_request_with_cont`)가 보내는 요청을 모두 센다(첫 시도와 재시도, 연속조회의 쪽마다) — 그 함수를 지나지 않는 것(토큰 발급·종목 마스터 파일의 내려받기)은 세지 않는다. 재시도는 백오프를 기다린 뒤 새로 온 요청으로 줄을 선다. 창에 적는 시각은 창이 빈 뒤 토큰을 확인한(만료 여유 안이면 재발급을 기다린) 뒤의 시각이다. 데몬 없이 도는 CLI의 직접 연결은 별도 프로세스의 별도 어댑터라 창도 따로다. 주문과 조회는 같은 줄을 서고, 차례는 아래 「요청의 줄」이 정한다. 같은 앱 키를 쓰는 계좌가 둘이면 창도 둘이다. 게이트웨이의 계좌별 공통 상한과 따로 걸린다 |
| CircuitBreaker | 장애 감지·차단·복구 상태 머신. **어댑터 전역 단일**(주문 경로 보호 우선)이며 주문·조회 모든 경로가 공유한다. 무엇을 실패로 세는가의 정본은 [10](10-commission-info.md)의 「무엇을 세는가」의 표다. **late-ccld(`get_order_history`) `TimeoutError`는 회계에서 제외**(호출측 opt-out)되어 체결이력 폴 타임아웃이 무관한 treasury 동기화·주문 경로를 broker-wide 로 차단하지 않는다(#2350, [10-commission-info.md](10-commission-info.md)). |
| 재시도 로직 | 지수 백오프 + 에러 분류 기반 재시도. 재시도는 백오프를 기다린 뒤 요청 창을 다시 지나 나간다(「요청 창」). 매수·매도 주문 TR은 접수 여부를 알 수 없는 실패(시간 초과·연결 오류·등록된 KIS 코드가 없는 HTTP 500·502·503·504·해석하지 못한 HTTP 200 본문(디코드하지 못했거나 JSON 객체가 아닌 것, 빈 본문 포함)·결과 코드(`rt_cd`)가 없거나 빈 값(`null`·빈 문자열)인 HTTP 200 본문·주문 번호가 없거나 비어 있거나 문자열이 아닌 성공 응답·직전 거래를 확인하라는 코드(`UNSURE_MSG_CODES`)·HTTP 3xx)에서 다시 보내지 않고 `order_outcome_unknown`으로 끝낸다. 국내의 신규 주문을 보내기 전에 난 토큰의 확인의 실패는 여기에 들지 않는다(#3945). 스톱지정가의 거부는 따로 다룬다(셋 다 [10-commission-info.md](10-commission-info.md) 「에러 처리 및 재시도」) |
| 연속 조회 | 여러 쪽의 목록을 이어 받고 온전한 목록만 값으로 낸다(아래 「연속 조회」) |
| Base URL 결정 | `broker_config.is_paper`에 따라 실전/모의 도메인 분기 |
| `connect()` / `disconnect()` | API 연결·해제 |

### 요청의 줄 (#4010)

요청이 줄을 서는 한도는 둘이다: 게이트웨이의 계좌별 한도와 어댑터의 요청 창. 둘은 차례를 정하는 클래스 하나(`src/ante/core/request_line.py`의 `RequestLine`)를 함께 쓴다.

- 자리가 난 순간에 고른다. 줄에 선 가장 이른 주문(새 주문, 취소, 정정)이 먼저다. 맨 앞의 조회가 그 주문보다 먼저 왔고 이미 두 번 내줬으면 조회가 먼저다. 셈은 맨 앞의 조회마다 새로 센다.
- 자리가 날 때까지 자는 조회는 자리를 쥐지 않는다. 깨어나면 다시 고른다. 끊긴 요청은 줄에서 빠지며 다음을 깨운다.
- 주문끼리와 조회끼리는 온 차례다.

불변식:

1. 줄에 선 주문의 앞에, 그보다 늦게 온 조회는 나가지 않는다. 먼저 온 조회는 이미 주문 둘에 자리를 내준 것만 그 앞에 나가고, 그 수는 하나에 앞선 주문 둘마다 하나를 더한 것까지다. 앞의 답을 받고 하나씩 줄을 서는 취소는, 앞에 선 다른 주문이 둘보다 적으면 줄마다 0이나 1이다. 어느 주문도 도착의 차례보다 뒤로 밀리지 않는다.
2. 줄의 맨 앞의 조회는 뒤에 온 주문에 많아야 두 번 자리를 내준다.

주문이 답을 기다리는 조회는 주문의 자리에 선다. 이 표가 전부이고, 전략이 스스로 읽는 시세는 조회의 자리다.

| 조회 | 주문의 자리를 달라고 하는 자리 |
|---|---|
| 살아 있는 주문의 번호를 찾는 `living_orders()` | 국내 어댑터의 `living_orders()` |
| 규칙과 자금이 시장가 매수에 쓰는 시세 | 서버의 기동이 둘에 시세를 주는 자리(`src/ante/main.py`) |
| 해외의 매도의 거래소를 찾는 보유의 조회 | 해외 어댑터의 `prepare_order()`가 띄우는 조회. 매수는 이 조회를 하지 않는다 |

남는 것:

- 취소가 줄에 서기 직전에 나간 조회의 자리는 기다린다(창 하나). 불변식 1의 줄마다의 수도 남는다.
- 조회는 불변식 2의 안에서 늦다. 쪽이 많으면 쪽마다다. 그 답을 기다리는 체결의 반영과 전략의 스텝도 그만큼 늦고, 스텝은 제 기한에 닿을 수 있다. 주문이 오래 쉬지 않고 이어지면 전략의 스텝이 거듭 기한에 닿고, 세 번 이어 닿으면 봇이 오류로 끝나 그 전략의 매도가 늦거나 나가지 않는다.
- 같은 앱 키의 다른 계좌와 데몬 없이 도는 CLI는 줄이 따로다.
- 매수도 조회를 기다리지 않는다. 그래서 전에는 조회의 뒤에서 기다리다 시세의 기한이나 예산의 회수나 봇과 계좌의 정지에 먼저 막히던 매수가 나갈 수 있다. 규칙의 판정과 예산의 예약과 보내기 앞의 관문은 그대로 거친다.

### 연속 조회

응답 머리말의 `tr_cont`가 `F`나 `M`이면 본문의 두 연속 키를 다음 요청에 싣고 머리말 `tr_cont: N`으로 이어 받는다. 한 조회는 100쪽까지다. 키의 접미사는 `100`(국내)이나 `200`(해외)이고 호출하는 조회가 고른다. 한 쪽의 최대 건수도 조회가 넘긴다. 행의 자리에 객체 하나가 오는 조회는 그것을 한 행으로 받게 고를 수 있다.

온전한 목록만 값으로 나간다. 판정은 쪽마다 위에서 아래로 본다. 끝의 표지는 `tr_cont`가 정확히 `D`나 `E`인 것이고, `F`, `M`, `D`, `E`가 아닌 값과 머리말이 없는 것은 「밝히지 않음」이다. 이 판정을 끄는 인자는 없다.

| 쪽의 꼴 | 결과 |
|---|---|
| 행의 자리가 배열이 아닌 참인 값(객체를 한 행으로 받는 조회의 객체는 뺀다) | 해석 오류(`json.JSONDecodeError`) |
| 다음 쪽이 있다는데 이어 받을 수 없다: 두 키가 모두 비었거나, 키가 문자열이 아닌 참인 값이거나, 100쪽째다 | 끝까지 받지 못한 목록 |
| 다음 쪽이 있다는데 행이 0건이다 | 이어 받는다. 뒤의 쪽이 온전해도 끝까지 받지 못한 목록이다 |
| 다음 쪽이 있고 행이 있다 | 이어 받는다. 최대 건수는 보지 않는다 |
| 끝을 밝히지 않았는데 뒤의 연속 키가 비어 있지 않다 | 끝까지 받지 못한 목록 |
| 끝을 밝히지 않았는데 행이 최대 건수 이상이다 | 끝까지 받지 못한 목록 |
| 행의 자리가 없거나 배열이 아닌 거짓인 값이고 `msg_cd`가 `KIOK0560`이나 `70070000`이다 | 0행의 끝 쪽 |
| 행의 자리가 없거나 배열이 아닌 거짓인 값이고 `msg_cd`가 그 둘이 아니다 | 끝까지 받지 못한 목록 |
| 그 밖(빈 배열, 끝의 표지가 있는 꽉 찬 쪽을 포함한다) | 온전한 끝 쪽 |

끝까지 받지 못한 목록은 재시도하지 않는 `IncompleteListError`(`APIError`의 하위, 공개 코드 `BROKER_API_ERROR`)로 끝난다. 그때까지 받은 행은 값으로 나가지 않는다. 보유와 체결 내역은 받은 행이 깨졌으면 해석 오류로 끝난다. 이어 받는 동안 난 해석 오류와 요청의 실패는 그 오류로 끝난다.

오류의 글에는 거래 코드와, 까닭이 난 쪽의 번호, 까닭, `tr_cont`의 값, 두 키가 저마다 있음인지 없음인지 문자열이 아닌지를 싣는다. 이어 받을 수 없는 것이 아닌 까닭이면 그 쪽의 행의 수, 최대 건수, `msg_cd`도 싣는다. 키의 값은 싣지 않고, `msg_cd`는 영문 대문자와 숫자로 된 글일 때만 싣는다. 까닭이 둘 이상이면 처음 것이고, 뒤에서 이어 받을 수 없게 되면 그 까닭이다. 까닭이 앞의 쪽에서 났고 끝 쪽도 행의 자리가 없으며 `msg_cd`가 위의 둘이 아니면 끝 쪽의 `msg_cd`를 따로 덧붙인다.

확인 수준: `tr_cont`의 네 값의 뜻은 공개 명세로 정했다. `KIOK0560`(「조회할 내용이 없습니다」)은 공개 명세의 응답 예시와 공개 저장소의 기록에 있고, `70070000`(모의투자의 「조회할 내역(자료)이 없습니다」)은 공개 저장소의 기록에 있다. 실제 계좌의 응답으로는 확인하지 못했다.

한계:

- `KIOK0560`과 `70070000`은 목록이 비었다는 증명이 아니다. 모의투자의 `70070000`은 주문이 있어도 온 기록이 있다. 그래도 0행으로 읽는다.
- 끝을 밝히지 않고 뒤의 키도 없이 최대 건수보다 적게 잘린 응답은 알지 못한다.
- 끝을 밝히지 않은 응답이 꼭 최대 건수면 온전해도 오류다.
- 끝이라고 밝힌 응답이 잘렸으면 알지 못한다.

> **is_paper 처리**: Account의 `broker_config`에서 `is_paper` 값을 읽는다 (기본값: `True`, 모의투자). `is_paper`는 KIS 모의투자/실전투자 엔드포인트를 결정하는 브로커 내부 설정이며, Account의 `trading_mode`와 독립적이다. `trading_mode`는 시스템이 브로커 API를 호출할지 여부(VIRTUAL=가상거래, LIVE=실거래)를 결정하고, `is_paper`는 호출 시 어떤 KIS 서버로 요청할지를 결정한다.

### KIS API 특성 요약

| 항목 | 실전투자 | 모의투자 |
|------|----------|----------|
| REST Base URL | `https://openapi.koreainvestment.com:9443` | `https://openapivts.koreainvestment.com:29443` |
| 어댑터의 요청 한도 | 1.15초 창에 3회 | 1.15초 창에 1회 |
| 인증 방식 | OAuth2 (`client_credentials` grant) | 동일 |
| 토큰 유효기간 | 24시간 | 동일 |
| 인증 엔드포인트 | `/oauth2/tokenP` | 동일 |

증권사의 공식 한도는 REST 실전 1초당 18건·모의 1초당 1건이고 단위는 앱 키(종합계좌 8자리)다(공지 「API 호출 유량 안내 (REST, 웹소켓) (2026.04.20 기준)」). 신규 고객은 신청 뒤 3일 동안 실전 초당 3건이다(공지 「[중요] 한국투자증권 Open API 신규 고객 초당 호출 제한 안내」). 한 어댑터의 창 안에서 실전 3회는 두 한도를 모두 만족하고(데몬 없이 도는 CLI의 직접 연결과 같은 앱 키의 다른 계좌는 창이 따로라 합계는 보장하지 않는다) 모의 1회는 공식 한도와 같다. 증권사 쪽 창의 방식과 반복 초과의 벌칙은 공식 문서에서 확인하지 못했다.

### HTTP/Business 에러 분류 (`_handle_response`)

KIS API는 broker-side business failure(예: 원주문번호 오류, 잘못된 종목코드)를 HTTP 200 + `rt_cd != "0"`로만 돌려주지 않는다. 일부 endpoint는 동일한 business failure를 **HTTP 5xx + body에 `rt_cd` / `msg_cd`를 함께 담아** 응답한다.

`KISBaseAdapter._handle_response`는 두 케이스 모두를 broker business error로 승격해 `APIError.error_code`에 `msg_cd`를 보존해야 한다. 그렇지 않으면 downstream(`OrderCancelFailedEvent.error_message`, fingerprinting, retry 정책)이 `IGW00022` 같은 안정적인 broker code 대신 generic `HTTP 500: {...}` 문자열로 오분류된다.

규약:

1. HTTP status != 200이면 응답 body를 텍스트(또는 bytes → utf-8)로 읽고 JSON 파싱을 시도한다. 텍스트는 `Content-Type`에 밝힌 `charset`(없으면 UTF-8)으로 읽고, 읽히지 않는 바이트는 대체 문자로 바꾼다(#3415) — 토큰 발급의 200이 아닌 응답도 같다.
2. 파싱 결과가 dict이고 `rt_cd not in ("", "0")`이면 broker business error로 승격해
   `APIError(error_code=msg_cd, status_code=<http>, retryable=...)` 형태로 raise한다.
3. JSON 파싱 실패, body 부재, 또는 `rt_cd == "0"`이면 generic `HTTP <status>: <요약>` `APIError`로 fallback한다. `<요약>`은 `describe_error_body`(`src/ante/broker/error_codes.py`)가 정한다: 파싱 결과가 dict이고 `msg1`(없으면 `error_description`)이 있으면 그 값, 코드 필드(`msg_cd`, 없으면 `error_code`)만 있으면 `응답 코드 <code>`, 그 밖에는 `응답 본문 생략`. 이 경로는 `msg_cd`를 분류에 쓰지 않는다.
4. **retryable 우선순위**:
   1. `msg_cd` ∈ `PERMANENT_MSG_CODES` → `False` (강제, HTTP 기준 무시).
   2. HTTP status가 non-retryable(401/403/404/422 등) → `False` (강제, msg_cd 무시).
   3. `msg_cd` ∈ `TRANSIENT_MSG_CODES` → `True`.
   4. 그 외 unknown msg_cd → HTTP status retryable 기준에 위임.
5. **메시지 비공백 보장 (#2324)**: business error 승격 시 `msg1`이 문자열이 아니거나 빈 문자열/공백이면 `get_error_message(msg_cd)`로 폴백해 `APIError`의 error_message가 절대 비어 있으면 안 된다. 미등록 코드도 `알 수 없는 에러 ({msg_cd})`로 코드가 보존된 triage-able 메시지가 된다. (generic `HTTP <status>: <요약>` fallback 경로는 해당 없음.)

어댑터가 HTTP 응답으로 만드는 인증·API 오류의 메시지는 응답 본문의 원문을 싣지 않는다 — 상태 코드, 본문에서 꺼낸 메시지 코드·메시지 필드, 고정 요약만 싣는다. 토큰 발급(아래 (3))의 실패도 같다.

HTTP 200 + `rt_cd != "0"` 경로는 기존 동작을 유지하며 별도로 `error_code = msg_cd`만 설정한다 (status_code 미설정) — `msg_cd`가 문자열이 아니면(`null` 포함) 코드가 없는 응답과 같은 메시지·오류 코드로 쓰고 재시도하지 않는다. `rt_cd`가 없거나 빈 값(`null`·빈 문자열)인 응답도 같은 값의 `APIError`가 되며, 매수·매도 TR에서는 재시도 루프가 이를 접수 여부 미상으로 끝낸다([10-commission-info.md](10-commission-info.md) 「신규 주문의 재송신 금지」).

### OAuth2 인증 — single-flight + shared cache + EGW00133 backoff (#2396)

> 계약 확정: #2396. 실제 동작은 구현 #2399(축 iii KIS token, 독립) 머지 후. 본 절은 스펙 계약만 정의한다.

**배경 (#2395)**: 현재 토큰 발급은 per-adapter라, 동일 APP KEY를 공유하는 여러 adapter(KIS 국내/해외 분리 [D-ACC-02](../account/02-design-decisions.md#d-acc-02-kis-국내해외가-같은-계좌번호인데-왜-분리하는가), 같은 app_key)가 동시에 토큰을 발급하면 KIS가 `EGW00133`(접근토큰 발급 1분 1회)을 돌려준다. startup race에서 이 압박이 broker connect 실패로 이어진다.

#### (1) single-flight (app_key 단위, in-process)

`_authenticate`(`src/ante/broker/kis.py`)를 **app_key별 `asyncio.Lock`**으로 직렬화하고 double-check를 적용한다.

- lock key = **app_key** (account_id 아님). 동일 app_key를 쓰는 다중 adapter(국내/해외)가 같은 lock으로 수렴해야 동시 발급(→ `EGW00133`)을 막을 수 있다. lock key를 account_id로 잡으면 동일 app_key 다중 adapter가 미수렴하여 `EGW00133`이 잔존한다(회귀 테스트 필수).

#### (2) shared 토큰 캐시 (v1 = in-process)

권고 v1은 **in-process module-level 캐시** `{app_key: (token, expires_at)}` + `asyncio.Lock`이다. adapter `_ensure_authenticated`가 캐시를 우선 조회한다.

#### (3) `_authenticate` msg_cd 파싱 ([must_fix K])

scope 정정: 일반 `_request` 경로는 이미 `msg_cd`를 파싱한다(위 `_handle_response`). **`_authenticate`(토큰 발급 경로)만** `msg_cd`를 미파싱한다(원래는 `access_token`만 읽고 실패 시 raw text로 `AuthenticationError`를 냈다. 지금 그 메시지는 `인증 실패 (HTTP <status>): <요약>`이다 — `<요약>`은 위 3번과 같다). 토큰 발급 응답에서 `msg_cd`를 파싱하도록 보강한다. 200인데 본문을 해석하지 못하거나 객체가 아니거나 `access_token`이 비어 있지 않은 문자열이 아니어도 같은 오류로 끝나고 토큰을 캐시하지 않는다(#3449).

- 토큰 응답 형태 가정을 명시한다: HTTP 200 + error 바디 vs non-200. `status != 200` 분기 위치를 결정해 파싱 위치를 고정한다(구현 왕복 방지).

#### (4) `EGW00133` ~60s backoff (단일 cadence 레이어 + source cooldown, normative)

> **정정 (#2399 adjudicated, rev4)**: 이전 문안은 "`connect`/`_authenticate` 내부 backoff"를 요구했으나, self-healing 의 반복 `connect` 호출과 곱해져 nested-backoff(최악 5×120s)를 유발하는 잠재 버그가 있다. 아래 **단일 cadence** 정의가 정본이다(additive 안전/정확성 개선).

> **보강 (#2399 attempt3 + 메타 감사, per-app_key cooldown at source)**: 단일-cadence 를 per-call-site **필터**(B 설계)로만 구현하면 "`get_broker`→토큰 재타격" 결함이 호출 경로(startup retry / treasury·fill·reconcile / 서버 기동의 종목 적재 / self-healing burst / runtime / IPC)마다 라운드별로 재생산된다. 이를 막기 위해 단일 cadence 메커니즘을 **(A) per-app_key cooldown at source**(발급 레이어 단일 chokepoint)로 명문화한다(additive). 모든 발급 경로가 cooldown 을 자동 존중하므로 per-call-site 필터는 불필요(있어도 defense-in-depth 로 무해)하다.

`EGW00133`(KIS 공식 "토큰 발급 1분 1회", 토큰 24h 유효)의 ~60s backoff 는 **정확히 한 cadence 레이어**에만 둬서 곱해지지 않게 하고, **발급 차단 자체는 source cooldown 이 보장**한다. 일반 지수 backoff(TRANSIENT)와도 **별도 분기**다.

- **`_authenticate` 는 EGW00133 시 즉시 `TokenRateLimitError`(`AuthenticationError` 서브클래스, `error_code="EGW00133"`)를 raise** 한다 — **내부 sleep/retry 루프 없음**(곱셈 원천 제거). 어떤 caller 루프 안에서도 60s 가 곱해지지 않는다. `connect()` 도 이 예외를 내부 재시도 없이 그대로 전파한다.
- **per-app_key cooldown at source (A)**: 발급 레이어가 module-level `_token_cooldowns: {app_key → 단조 마감}` 를 둔다. EGW00133 수신 시 `TokenRateLimitError` raise **직전** `_token_cooldowns[app_key] = monotonic() + TOKEN_RATE_LIMIT_COOLDOWN_SECONDS`(=60s, module 상수)를 기록한다. cooldown 은 단조 시계로 재므로 시스템 시각이 보정돼도 60s 이고, 예외의 `cooldown_until` 은 raise 시점의 잔여(마감 − 현재 단조 값)를 `now(UTC)` 에 더한 UTC 순간이다. `_authenticate` 는 — **순서 중요** — (1) **유효 캐시 hydrate 를 먼저** 시도(hit 면 cooldown 무영향, T2: 유효 캐시 read 는 절대 막지 않음), (2) cache miss 면 **lock 밖 fast-path** 에서 `monotonic() ≥ 마감` 아니면(=cooldown 내) **HTTP 미호출·즉시 `TokenRateLimitError` raise**, (3) lock 획득→double-check(캐시)→**lock 안 cooldown 재확인**(대기 중 타 코루틴이 기록했을 수 있음)→발급. 그래서 EGW00133 1회면 같은 app_key 의 모든 발급 경로(startup / treasury·fill·reconcile / 서버 기동의 종목 적재 / self-healing burst / runtime / IPC)가 cooldown 동안 토큰을 **재타격하지 않는다**(T4 단일 cadence 의 근본 보장).
- ~60s backoff cadence(대기 후 재시도)는 호출부 **단일 레이어**가 분담한다: (a) **startup**(`main._init_gateway` connect 루프)의 bounded retry(`DEFAULT_MAX_RETRIES_AUTH` × ~60s, 부팅 1회 경로) — 고정 60s 가 아니라 `TokenRateLimitError.cooldown_until` 의 **잔여 cooldown**(`cooldown_until - now`)만큼 sleep 해 cooldown 경계에서 재시도가 무력화되지 않게 한다, **또는** (b) **self-healing** loop 의 `interval`(60s) — EGW00133 시 그 계좌 burst 남은 attempt 를 break 하고 다음 interval 에 위임(burst 당 connect 시도 ≤1회). self-healing `interval`(60s) ≥ cooldown(60s) 이라 다음 burst 에서 cooldown 이 만료돼 발급이 정상 재개된다(정합).

#### (5) connect-path retry (readiness 연동)

`connect` → `_authenticate` 가 `EGW00133`(`TokenRateLimitError`)을 전파하면, **startup** 경로(`_init_gateway`)는 ~60s backoff 후 `max_retries_auth`([10-commission-info.md](10-commission-info.md) 인증 재시도 기본값) 내 흡수 재시도한다(startup race 완화 — 위 (4)(a) 단일 cadence). 소진 시 해당 계좌를 `not_ready(reason="EGW00133")`로 떨어뜨려 readiness 축([account/02-design-decisions.md — D-ACC-09](../account/02-design-decisions.md#d-acc-09-runtime-readiness-축은-accountstatus와-직교한다))과 연동한다(이 계좌 active 주문 차단). 런타임 회복은 self-healing loop 의 interval(60s) cadence 가 무기한 위임받는다(위 (4)(b)). reason 의 `EGW00133` 은 `AuthenticationError.error_code` 에서 **구조적으로** 추출한다(문자열 grep 금지).

#### (6) classify 불변 invariant ([must_fix J], normative)

`EGW00133` backoff 는 위 (4) **단일 cadence 레이어**(startup wrapper / self-healing interval) + source cooldown 에만 있고 `_authenticate` 는 즉시 raise 하므로, gateway 재시도 핸들러·`_request_with_cont` 재시도 루프가 이중 적용하지 않는다. `KISErrorClassifier.classify`의 `AuthenticationError = (retryable=False, record_cb=False)` 분류는 **불변**이다(`TokenRateLimitError` 서브클래스도 동일 분류 — cooldown 도입은 classify 를 손대지 않는다). classify 를 손대면 connect-path backoff 와 gateway 재시도 핸들러가 이중 적용되거나 `EGW00133`이 즉시 비재시도 전파되는 회귀가 발생한다.

#### (7) known-limitation (normative)

멀티프로세스(8 CLI site가 각각 fresh `AccountService`를 생성) 토큰 공유는 **v1 미해결**이다. in-process single-flight + 캐시 + cooldown 은 **단일 서버 런타임 + 동일 프로세스 내 다중 adapter**만 수렴한다(서버 hot-path 해결). `_token_cooldowns` 도 module-level **in-process** 상태라 프로세스 경계를 넘지 않는다. 토큰은 24h 유효하나, CLI cold-path 다발 동시 실행 시 `EGW00133`이 잔존할 수 있다.

영속(파일/DB) 토큰스토어는 멀티프로세스 공유가 가능하나 파일 lock / 동시쓰기 / 만료 경합 / 보안(secret 파일) 복잡도가 커서 **v1 범위 밖(YAGNI)**이며 known-limitation으로 명시하고 **후속 후보**로 anchor한다.

### `EGW00133` / `EGW00201` 에러 코드 등록 (#2396)

> 계약 확정: #2396. 실제 동작은 구현 #2399 머지 후.

`error_codes.py`([10-commission-info.md — 에러 코드 분류](10-commission-info.md#에러-코드-분류))에 등록한다(현재 0건 실측). **`EGW00201`만 `TRANSIENT_MSG_CODES`에 추가**한다(일반 지수 backoff). **`EGW00133`은 `TRANSIENT_MSG_CODES`에 넣지 않는다** — 이 set은 `_handle_response`가 `APIError.retryable=True`를 세팅해 일반 `KISRetryHandler` 지수 backoff로 보내는 전역 SSOT이므로, EGW00133을 넣으면 전용 ~60s token-only backoff가 아니라 generic/이중 retry를 탄다. `EGW00133`은 `KIS_ERROR_MESSAGES` 한글 등록 + **토큰 발급 경로 전용 분류(별도 상수 `TOKEN_RATE_LIMIT_MSG_CODE`)**로만 두고, `_authenticate` 가 감지 시 `TokenRateLimitError` 를 즉시 raise 한다(위 (4)). ~60s backoff 는 startup wrapper / self-healing interval 단일 cadence 가 소비한다. 두 코드 모두 `KIS_ERROR_MESSAGES`에 한글 메시지 등록.

| msg_cd | 분류 | 한글 메시지 | 처리 |
|---|---|---|---|
| `EGW00133` | **auth-only(토큰경로 전용, TRANSIENT_MSG_CODES 제외)** | 접근토큰 발급은 1분당 1회만 허용 | `_authenticate` 즉시 `TokenRateLimitError` raise → **단일 cadence ~60s backoff**(startup wrapper / self-healing interval, 위 (4)) |
| `EGW00201` | transient | 초당 거래 건수 초과 | 일반 TRANSIENT 지수 backoff |

`EGW00133`은 일반 TRANSIENT 지수 backoff가 아니라 **단일 cadence ~60s backoff**(startup wrapper / self-healing interval)임을 명시한다(위 (4)·(6) invariant). `EGW00201`은 일반 TRANSIENT 지수 backoff를 따른다.
