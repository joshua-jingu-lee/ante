# Account 모듈 세부 설계 - AccountService 인터페이스

> 인덱스: [README.md](README.md)

# AccountService 인터페이스

### 생성자

정의: `ante.account.service.AccountService` (코드가 정본이다).

### 퍼블릭 메서드

공개 메서드: `src/ante/account/service.py`의 `AccountService`(시그니처와 설명은 소스의 독스트링이 정본이다).

**상태 전환 메서드의 계약**

`suspend`: status → SUSPENDED. 이미 SUSPENDED이면 `AccountAlreadySuspendedError` (409). 단, 미기록 표시(아래 문단)가 남은 계좌는 상태 전이 없이 같은 상태 UPDATE를 다시 시도한다. 정지 알림(critical) 뒤 `AccountSuspendedEvent` 발행(BotManager가 봇 중지와 주문 정리를 한다 — [05-eventbus-integration.md](05-eventbus-integration.md)). 상태 UPDATE가 `Exception`으로 실패하면 메모리의 정지를 되돌리지 않고 미기록 표시를 남긴 뒤, 실패 알림(critical) 한 건과 `AccountSuspendedEvent`를 차례로 내고 `AccountSuspendNotPersistedError`(`EXECUTION_ERROR`)를 올린다. 메시지는 정지가 적용됐지만 DB에 기록되지 않아 재시작하면 활성으로 돌아온다는 뜻이고, 원인 예외는 `__cause__`로만 잇는다. 다시 시도한 쓰기가 성공하면 표시를 지우고 첫 쓰기가 성공한 경우와 같은 알림과 이벤트를 낸다. 상태 UPDATE는 DB의 그 계좌가 삭제 상태가 아닐 때만 쓴다. 서버가 읽어 둔 계좌가 그 사이 DB에서 삭제 상태가 됐으면(서버 기동과 겹친 cold-path 삭제) 상태를 쓰지 않고, `AccountSuspendedEvent`는 내되 정지 알림은 내지 않으며 `AccountDeletedException`(`ACCOUNT_DELETED`)을 올린다. 메모리의 정지는 남는다

`activate`: status → ACTIVE. DELETED 계좌는 활성화 불가. `AccountActivatedEvent` 발행. 상태 UPDATE는 DB의 그 계좌가 삭제 상태가 아닐 때만 쓴다. 서버가 읽어 둔 계좌가 그 사이 DB에서 삭제 상태가 됐으면 메모리의 상태를 되돌리고 이벤트 없이 `AccountDeletedException`(`ACCOUNT_DELETED`)을 올린다

`suspend_all`: 모든 ACTIVE 계좌를 SUSPENDED로 전환 (시스템 전체 Kill Switch). 먼저 후보 중 ACTIVE 계좌 전부를 await 없이 메모리에서 SUSPENDED로 바꾸고 미기록 표시를 남긴 뒤, 계좌마다 `suspend`로 기록·알림·이벤트를 한다(전체 정지의 차단은 어느 구독자보다 먼저 끝난다). 먼저 정지시킨 계좌는 그 사이 겹친 `activate`·`suspend`가 미기록 표시를 지웠어도 표시를 다시 넣고 반드시 `suspend`로 기록한다. 전체 정지가 그 계좌를 기록하기 전에 끝난 활성화는 다시 정지된다 — 킬 스위치가 진행 중인 동안에는 킬 스위치가 이긴다(정지 도중의 활성화가 킬 스위치를 무르지 못하게 한다). 그 사이 삭제된 계좌는 건너뛰고 결과에 넣지 않는다. `suspend`를 시도한 계좌 가운데 서버가 읽은 뒤 DB에서 삭제 상태가 된 계좌도 결과에 넣지 않고 실패로 세지 않는다(그 계좌는 `suspend`의 정지 이벤트만 낸다). 그 계좌는 메모리에 정지로 남아, 재시작 전의 다음 전체 정지의 결과에는 `changed: false`로 들어간다. 미기록 표시가 남은 정지 계좌도 `suspend`로 다시 시도한다. DELETED를 뺀 ACTIVE·SUSPENDED 계좌별 결과(`account_id`·`previous_status`·`status`·`changed`)를 반환한다. `changed`·`previous_status`는 호출 직전 상태로 정한다. 이미 목표 상태인 계좌는 `changed: false`이고, 다시 시도한 계좌도 `previous_status: suspended`·`changed: false`다. 한 계좌의 `suspend`가 예외로 실패해도 나머지 후보 계좌를 모두 시도한다. 실패가 하나라도 있으면 결과 목록을 돌려주지 않고 `AccountSuspendAllFailedError`(`ACCOUNT_SUSPEND_ALL_FAILED`)를 올린다. 이 오류는 실패한 계좌 id 목록과 이번 호출에서 정지된 계좌 수를 싣고, 원인 예외는 로그에만 남긴다. 작업 취소는 가두지 않는다. 상태 쓰기가 실패한 계좌는 `suspend`의 규칙대로 정지와 미기록 표시가 남아, 다시 보낸 `suspend_all`이 그 계좌를 다시 시도한다. 순회 도중 작업이 취소되면 남은 계좌는 메모리 정지·미기록으로 남아 다시 보낸 정지가 기록한다. 재시작하면 DB 값(활성)을 따른다(아래 미기록 표시 문단과 같다)

`activate_all`: 모든 SUSPENDED 계좌를 ACTIVE로 복구. DELETED를 뺀 ACTIVE·SUSPENDED 계좌별 결과(`account_id`·`previous_status`·`status`·`changed`)를 반환한다. `activate`를 시도한 계좌 가운데 서버가 읽은 뒤 DB에서 삭제 상태가 된 계좌는 건너뛰고 결과에 넣지 않으며 실패로 세지 않는다. 이미 목표 상태인 계좌는 `changed: false`. 한 계좌의 `activate`가 예외로 실패하면 거기서 멈추고 뒤의 계좌는 시도하지 않는다. 이때 `AccountActivateAllFailedError`(`ACCOUNT_ACTIVATE_ALL_FAILED`)를 올리며, 실패한 계좌 id와 그 전에 활성화된 계좌 수를 싣고 원인 예외를 `__cause__`로 잇는다. 실패한 계좌는 `activate`의 규칙대로 호출 전 상태로 돌아간다

삭제되지 않은 계좌가 없을 때 `create_default_test_account`를 부르는 서버 기동(`main._init_account`)은 그 메서드가 `AccountAlreadyExistsError`로 끝나면 그 오류의 문구에 복구 안내(서버를 끈 상태에서 `ante account create`로 `test`가 아닌 ID의 계좌를 만든 뒤 다시 기동)를 덧붙여 기동을 실패로 끝낸다.

`activate`·`delete`는 상태 UPDATE가 실패하면(작업 취소 포함) 캐시에 든 그 계좌 객체의 `status`·`updated_at`을 호출 전 값으로 제자리에서 되돌리고 같은 예외를 다시 올린다. 이벤트는 UPDATE가 성공한 뒤에만 발행한다: `activate`의 `AccountActivatedEvent`·알림, 그리고 활성 계좌를 지울 때 `delete`가 내는 `AccountSuspendedEvent`(캐시에서 계좌를 뺀 뒤 발행). UPDATE가 커밋된 뒤에 취소가 닿으면 DB는 바뀐 채 캐시만 되돌아갈 수 있다 — `activate`라면 캐시가 정지로 남아 주문이 막히고, 재시작하면 DB 값을 따른다.

미기록 표시는 `AccountService`의 메모리에만 있다. 재시작하면 쓰기가 실패한 계좌는 DB 값(활성)을, 쓰기 뒤 발행 도중 끊긴 계좌는 DB 값(정지)을 따른다. 작업 취소는 표시를 남기고 올린다(쓰기 도중이면 이벤트를 내지 않는다). 새 주문과 정정은 캐시의 정지로 막히고(취소는 막지 않는다), 다시 보낸 정지가 거부되지 않고 같은 알림과 이벤트를 내어 봇 중지와 주문 정리를 이룬다. `activate`·`delete`는 상태 쓰기가 성공한 뒤에만 그 계좌의 표시를 지운다. CLI의 `account list`·`account info`·`system status`는 CLI 프로세스에서 DB를 읽으므로, 다시 보낸 정지의 쓰기가 성공하기 전까지 `account list`·`account info`는 그 계좌를 활성으로 보이고 `system status`는 그 계좌를 정지로 세지 않는다(텔레그램 `/status`는 데몬의 메모리를 읽어 정지로 센다). `AccountSuspendNotPersistedError`·`ACCOUNT_SUSPEND_ALL_FAILED`나 실패 알림을 받으면 정지를 다시 보낸다.

소스: `src/ante/account/service.py`

### 브로커 인스턴스 생성

`get_broker()`는 `broker_type`으로 `BROKER_REGISTRY`에서 어댑터 클래스를 조회하고, Account의 `credentials`, `broker_config`, `buy_commission_rate`, `sell_commission_rate`와 [하루의 시간대](../core/core.md#계좌의-하루)(`day_zone`)를 어댑터 config로 전달하여 인스턴스를 생성한다. 최초 호출 시 생성하고 이후 캐싱한다.

**캐시-연결 의미론**: `get_broker()`는 최초 생성 경로에서 어댑터의 `connect()`를 수행하고 **연결 성공 후에만 캐시에 기록**한다. connect가 실패하면 캐시에 어댑터를 남기지 않고 예외를 그대로 전파한다 — 일시적 인증/네트워크 실패로 `is_connected=False`인 미연결 어댑터가 캐시에 잔존해 장기 실행 runtime의 후속 소비자가 이를 재사용하는 일을 막는다. 이 원칙은 재연결 경로(`_reconnect_broker`)의 connect-성공-후-캐시 의미론과 동일하다. cache-hit 경로(런타임 hot-path)는 connect 호출 없이 캐시된 인스턴스를 즉시 반환한다.

**connect 멱등**: 모든 BrokerAdapter의 `connect()`는 멱등이다 — 이미 연결된 상태(`is_connected`이고 활성 세션 보유)면 새 세션을 만들지 않고 no-op으로 반환한다. 따라서 `get_broker()`가 connect한 어댑터에 호출자가 `connect()`를 재호출해도 세션 교체로 인한 누수가 없다. cache-miss 경로는 per-account 락으로 직렬화하고 락 안에서 캐시를 재검사(double-checked)하므로, 동일 계좌의 동시 `get_broker()` 호출도 단일 인스턴스·단일 connect로 수렴한다.

**cached-only 조회**: `get_cached_broker()`는 이미 캐시된 어댑터만 반환하며(build/connect 없음), 미캐시면 `None`을 반환한다. 종료 루프처럼 "이미 연결된 어댑터만 끊으면 되는" 경로는 이 접근자를 사용해, 미캐시 계좌를 끊기 위해 새로 인증/연결하는 회귀를 피한다(미캐시 = 끊을 연결도 없음). 조회는 `get_broker()`/`_reconnect_broker()`와 동일한 per-account lock 안에서 수행하여 in-flight 초기 연결을 drain한 뒤 캐시를 재확인한다(async 메서드). 동기 즉시 조회였다면, 종료 중 cache-miss `get_broker()`가 lock을 쥔 채 `connect()`를 대기하는 in-flight 구간을 `None`으로 보고 skip하고, 그 connect가 직후 성공해 disconnect 루프 종료 뒤 캐시에 기록된 세션이 DB close 이후까지 잔존했다 — lock 대기로 connect 완료를 기다린 뒤 조회해 이 윈도를 닫는다(연결 성공 시 캐시된 어댑터 반환→disconnect, 실패 시 `None`).

> **`trading_mode`와 `broker_config`의 분리**: `trading_mode`는 시스템이 브로커 API를 실제로 호출할지 결정한다 (VIRTUAL=가상거래, LIVE=실거래). `broker_config`는 브로커 내부 동작 설정을 담는다. 예를 들어 KIS 브로커의 `is_paper`는 모의투자/실전투자 엔드포인트를 결정하는 브로커 내부 관심사이므로 `broker_config`에 속한다. `get_broker()`는 `trading_mode`로부터 `is_paper`를 파생하지 않는다.

#### 가상 전용 브로커 타입

`mock`과 `test`와 `kis-overseas`는 가상 전용 브로커 타입이다. 이 타입들의 `live` 조합은 두 곳에서 `InvalidBrokerTypeError`(`ACCOUNT_INVALID_BROKER_TYPE`)로 거부한다. 메시지는 타입이 틀린 것이 아니라 `trading_mode`와의 조합이 허용되지 않는다는 것을 밝힌다.

- **계좌 생성**: `_persist_account`(`create`와 seed가 공유하는 단일 지점)에서 거부한다. `trading_mode`와 `broker_type`은 불변 필드라 수정 경로는 따로 막지 않는다.
- **어댑터 조립**: `_build_broker_adapter`가 같은 조합이면 같은 오류를 낸다. DB를 직접 고친 행에 대한 방어다.

판정은 `Account.trading_mode`로 한다. 어댑터 config의 `trading_mode`는 `broker_config`가 덮어쓸 수 있으므로 쓰지 않는다. 가상 전용 타입의 집합은 한 곳에 두고 두 지점이 함께 쓴다. 상세는 [broker-adapter/12-test-broker-adapter.md](../broker-adapter/12-test-broker-adapter.md#가상-전용)를 따른다.

제품에는 이 거부를 끄는 스위치가 없다. 데몬 구동 시나리오의 하네스는 자기 하위 프로세스에 싣는 테스트 주입으로 `(mock, live)`만 연다([broker-adapter/12-test-broker-adapter.md](../broker-adapter/12-test-broker-adapter.md#가상-전용)).

### 증권사 타입과의 짝

실제 시장에 붙는 증권사 타입(프리셋의 거래소가 `TEST`가 아닌 타입)의 계좌는 새로 만들 때는 `exchange`와 `currency`와 `timezone`이, 시간대를 고칠 때는 `timezone`이 [프리셋](03-data-model.md#broker_presets)의 값과 글자까지 같아야 한다. 다르면 `AccountBrokerMismatchError`(`ACCOUNT_BROKER_MISMATCH`)로 거부하고, 메시지에 어긋난 칸과 필요한 값을 적는다.

- **계좌 생성**: `_persist_account`가 거래소의 어휘와 등록된 타입을 확인한 뒤 셋을 견준다.
- **시간대의 수정**: `update`가 `timezone`을 받으면 IANA 이름인지 확인한 뒤 그 칸만 견준다. `repair_timezone`도 이 길을 지난다.
- **저장된 행**: 어긋난 행은 거부하지 않고 경고만 한다. `initialize`가 저장된 값을 그대로 싣고, 실은 계좌마다 경고 로그를 한 줄 남긴다. IANA 이름이 아닌 시간대는 따로 알리므로 이 경고에 넣지 않는다. 알려진 한계: 삭제된 행도 시장과 하루의 칸을 읽으므로, 그 칸이 UTF-8이 아닌 글로 손상됐으면 살아 있는 행처럼 기동이 실패한다.

뜻이 같은 다른 이름의 시간대(`ROK`)도 새로 쓸 때 거부한다. 거래 시간과 수수료율은 견주지 않는다. 수수료율은 유한한 0 이상 1 미만의 수만 저장한다. 거래소가 `TEST`인 타입과 프리셋에 없는 타입의 행은 짝을 보지 않는다.

### 런타임 구조 변경 차단

브로커 어댑터와 계좌별 consumer(Treasury, RuleEngine, Gateway, BotManager)는 서버 시작 시점의
계좌 topology를 기준으로 구성된다. 따라서 런타임 중에는 계좌 구조를 바꾸지 않는다.

**런타임 허용 필드**:
- `name`
- `timezone`
- `trading_hours_start`
- `trading_hours_end`
- 향후 추가되는 표시/운영 메타데이터 중 브로커 재초기화가 필요 없는 필드

**cold-path 전용 필드/작업** (9 필드):
- `create()`
- `delete()`
- `credentials`
- `broker_config`
- `buy_commission_rate`
- `sell_commission_rate`
- `market_order_reserve_buffer_rate` (#1333: Treasury 시장가 매수 reserve 정책)
- 계좌 생성 후 불변 필드: `exchange`, `currency`, `trading_mode`, `broker_type`

#### 예약이 남은 매수와 매수 요율

`update`는 예약이 남은 매수가 있는 계좌의 `buy_commission_rate`를 다른 값으로 바꾸지 않고 `AccountHasOpenReservationsError`(`ACCOUNT_HAS_OPEN_RESERVATIONS`)로 거부한다. 거부하지 않으면 예약과 그 뒤의 체결의 요율이 갈린다([까닭](../treasury/03-treasury-model.md#예약과-체결의-요율)).

- 예약이 남은 매수는 그 계좌의 `treasury_reservations`의 행이고, 남은 몫이 0인 행도 센다. 표가 없는 DB는 0건이고, 그 밖의 읽기 오류는 저장하지 않고 올린다.
- 확인과 저장은 한 트랜잭션이다.
- 값이 같거나 `sell_commission_rate`만 바꾸면 거부하지 않는다.
- 저장된 매수 요율이 쓸 수 없는 값(음수나 유한하지 않은 수)이면 예약이 남아 있어도 거부하지 않는다. 그런 계좌의 가상의 주문은 실패로 끝나고 증권사를 거친 체결의 수수료는 0으로 적혀 예약과 어차피 맞지 않으며, 거부하면 고칠 길이 막힌다.

#### service-layer 가드 (#1144)

`AccountService`는 boot/cold-path/runtime을 구분하는 `_runtime_started: bool` 플래그를 갖는다(기본값 `False`). 부팅 시점에 일어나는 mutation — `create_default_test_account()`(계좌 0개 자동 생성)와 `_migrate_is_paper_to_broker_config()`(KIS 계좌 `broker_config` update) — 이 모두 끝난 직후 `main._init_account`가 `account_service.mark_runtime_started()`를 호출해 플래그를 `True`로 전환한다. `mark_runtime_started`는 멱등이며, 이후 cold-path 전용 메서드/필드 변경 요청은 다음 invariant에 따라 즉시 차단된다.

- **가드 우선순위**: `create()` / `delete()` / `update()`의 런타임 가드는 `get()`/DELETED/IMMUTABLE 등 어떤 다른 검사보다 *먼저* 평가된다. 즉, 존재하지 않거나 DELETED 상태인 계좌에 structural 키가 들어오더라도 cold-path 응답이 우선이다(structural cold-path > existence > deleted > immutable). `update()` 가드는 raw kwargs 키만 보고 값(None 포함)은 무관하다 — `update(account_id, credentials=None)`도 키 존재만으로 차단된다.
- **mutable-only 흐름**: structural 키와 교집합이 없는 호출(예: `update(account_id, name="…", timezone="…")`)은 런타임에서도 정상 동작한다. 가드는 `set(fields) & STRUCTURAL_FIELDS`가 비어 있으면 통과한다.
- **structural 필드 정합 (S4)**: service의 `STRUCTURAL_FIELDS` 상수 9개(#1333 으로 `market_order_reserve_buffer_rate` 추가)가 cold-path 가드의 단일 기준이다.
- **부팅 mutation 보호 (S3)**: `mark_runtime_started` 호출은 boot mutation 종료 *후*로 고정된다. migration이 플래그 활성 후로 옮겨가면 자기 자신의 structural `broker_config` update가 차단되어 부팅이 깨진다 — `tests/unit/test_account_runtime_init_order.py`가 이 순서를 강제한다.

#### 안정 에러 코드 (#1144 S5)

IPC 서버(`_dispatch`)는 `ipc_error_payload` → `error_spec_for_exception`으로 코드를 정한다. 에러 레지스트리(`EXCEPTION_TO_SPEC`)를 MRO로 찾는 것이 먼저이고, 그다음이 SCREAMING_SNAKE 모양의 `code` 속성이며, 둘 다 없으면 `EXECUTION_ERROR`다(정본: `src/ante/contracts/helpers.py`의 `error_spec_for_exception`). `AccountStructuralChangeRequiresStoppedServerError`(클래스 레벨 속성 `code: str = "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER"`도 노출한다)와 `AccountAlreadySuspendedError`는 레지스트리에 각자의 코드로 올라 있다.

#### CLI / 다중 active runtime 정책

CLI cold-path 명령(`ante account create/delete/set-credentials/set-commission`)은 `_assert_no_active_runtime` guard([정본의 판정](../config/03-design-decisions.md#10-단일-active-runtime-정책))로 서버 실행 여부를 먼저 확인하고, runtime이 살아 있으면 서비스 메서드를 호출하지 않는다. service-layer 가드는 그 1차 가드를 우회한 비정상 경로(예: 직접 코드 호출, 테스트 monkeypatch, 또는 향후 도입될 IPC `account.create/update`/등 핸들러)의 defense-in-depth 역할이다.

### 에러 클래스

소스: `src/ante/account/errors.py`. `AccountError`는 `src/ante/core/account_id.py`에
정의되고 `ante.account.errors`가 재수출한다.

에러 코드: [`error-codes.md`](../../architecture/generated/error-codes.md)

- `AccountDeletedException`: DELETED 계좌 수정/정지/활성화 시도 시
- `AccountImmutableFieldError`: 불변 필드 수정 시도 시 (exchange, currency, trading_mode, broker_type)
- `AccountBrokerMismatchError`: 거래소·통화·시간대가 증권사 타입의 프리셋과 다를 때
- `AccountAlreadySuspendedError`: 이미 정지된 계좌 재정지 시도 시 (409)
- `AccountStructuralChangeRequiresStoppedServerError`: 런타임 구조 변경 차단
- `AccountHasActiveBotsError`: delete() 시 활성(non-deleted) 봇 잔존 시 (꺼진 채 삭제가 접수된 봇 포함, orphan bot 무결성)
- `AccountHasOpenReservationsError`: 예약이 남은 매수가 있는데 매수 요율을 다른 값으로 바꾸려 할 때 (`update`)
- `AccountReconcileNotApplicableError`: reconcile 이 면제인 계좌(가상)에 대한 수동 대사 시도 시 (`ensure_reconcile_applicable`)
- `AccountSuspendNotPersistedError`: 정지는 메모리에 적용됐지만 상태 DB 쓰기가 실패 시 (`suspend`). 코드는 `EXECUTION_ERROR`
- `AccountSuspendAllFailedError`: 일괄 정지에서 한 계좌 이상이 실패 시 (`suspend_all`)
- `AccountActivateAllFailedError`: 일괄 활성화가 한 계좌의 실패에서 멈출 시 (`activate_all`)
