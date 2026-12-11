# Approval 모듈 세부 설계 - ApprovalService

> 인덱스: [README.md](README.md)

# ApprovalService

**생성자 파라미터:**

| 파라미터 | 타입 | 설명 |
|----------|------|------|
| `db` | Database | SQLite 연결 인스턴스 |
| `eventbus` | EventBus | 이벤트 발행용 |
| `executors` | dict[str, Callable] | 유형별 승인 시 실행 핸들러 |
| `validators` | dict[str, Callable] | 유형별 사전 검증 핸들러. `fail` 시 요청 생성 차단, `warn` 시 reviews에 경고 첨부 |
| `auto_approve_evaluator` | AutoApproveEvaluator \| None | 전결 규칙 평가기. `bot_create` 자동승인은 Account resolver로 조회한 `Account.trading_mode == "virtual"`일 때만 허용 |

**메서드:**

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|----------|--------|------|
| `initialize` | — | None | 스키마 생성 |
| `create` | type, requester, title, body, params, reference_id, expires_at | ApprovalRequest | 요청 생성 + ApprovalCreatedEvent 발행 |
| `add_review` | id, reviewer, result, detail | ApprovalRequest | 검토 의견 추가 (시스템 모듈 또는 외부 Agent) |
| `approve` | id, resolved_by | ApprovalRequest | 승인 처리 + 자동 실행 |
| `reject` | id, resolved_by, reject_reason | ApprovalRequest | 거절 처리 |
| `cancel` | id, requester | ApprovalRequest | 요청자 철회 (pending/on_hold → cancelled). 본인 요청만 철회 가능 |
| `hold` | id | ApprovalRequest | 보류 전환 |
| `resume` | id | ApprovalRequest | 보류 해제 → pending |
| `reopen` | id, requester, body, params | ApprovalRequest | 거절된 요청을 수정하여 재상신 (rejected → pending). body와 params를 갱신할 수 있다. 본인 요청만 reopen 가능. 사전 검증(validator)을 재실행한다 |
| `get` | id | ApprovalRequest \| None | 단건 조회 |
| `list` | status, type, search, limit, offset | list[ApprovalRequest] | 필터 조회. `search`: title/requester LIKE 키워드 검색 |
| `expire_stale` | — | int | 만료 기한이 지난 요청 일괄 expired 처리. 처리 건수 반환 |
| `list_invalid_type_requests` | status (optional) | list[ApprovalRequest] | `ApprovalType` enum SSOT 외 `type` 을 가진 legacy row 조회 (#1472 SPLIT-D). 정상 type row 는 결과에서 자동 제외 |
| `cancel_invalid_type_request` | id, resolved_by, suppress_notification=True, detail | ApprovalRequest | administrative cancellation. 정상 type row 와 종결 상태 row 는 거부. history 에 `cancelled_invalid_type` 액션 기록 (#1472 SPLIT-D) |

### 전결 평가

`create()`는 요청을 저장하기 전 `AutoApproveEvaluator.should_auto_approve()`를 await한다.
전결이 성립하면 요청은 즉시 `APPROVED`가 되고, `resolved_by`는
`"system:auto_approve"`로 기록되며 executor가 실행된다.

`bot_create` 전결은 `params["config"]["account_id"]`를 먼저 보고, 없으면
`params["account_id"]`를 사용해 Account를 조회한다. 조회된 Account의
`trading_mode`가 `"virtual"`일 때만 자동 승인한다. `mode` 필드나
`broker_config.is_paper`는 자동승인 판단에 사용하지 않는다. 계좌가 문자열이 아니면
전결하지 않는다.

`bot_create` 실행 계약은 `params["config"]`를 표준 payload로 사용한다.
executor는 이 값을 `BotConfig`로 변환하고, `strategy_id`로
`StrategyRegistry`의 ADOPTED 전략 레코드를 조회한 뒤 `StrategyLoader`로
전략 클래스를 로드해 `BotManager.create_bot(config=..., strategy_cls=...,
source_path=...)`를 호출한다. `strategy_cls`는 JSON params에 저장하지 않으며,
예산 배정은 별도 `budget_change` 결재로 처리한다.

### 만료 스케줄러

`expire_stale()`은 **주기적 스케줄러**로 호출한다. `main.py`의 `asyncio` 이벤트 루프에서 5분 간격 태스크로 등록한다.

정의: `ante.main._approval_expire_loop` (코드가 정본이다).

만료 처리 시 건별로 `ApprovalResolvedEvent(status=expired)`가 발행되어 사용자에게 알림이 전달된다.

### 자동 실행 (Executor)

승인되면 그 유형의 executor로 즉시 실행한다(실행 단계와 그 결과의 기록은 아래 "Executor 이중 검증"의 **실행 결과 기록**). Executor는 시스템 초기화 시 등록된다.

유형별 Executor는 `ante.approval.handlers.build_executors`가 만들고, 초기화 때 `ante.main._init_approval`이 `ApprovalService`의 `executors`로 넘긴다. 유형별 실행 내용은 [05-approval-types.md](05-approval-types.md)의 표를 따른다.

### Executor 이중 검증

결재 요청의 유효성은 **생성 시(사전)**와 **실행 시(사후)** 두 단계에서 검증된다.
요청 생성과 승인 사이에 시스템 상태가 변할 수 있으므로, 양쪽 모두에서 검증이 필수적이다.

**1단계 — 사전 검증 (요청 생성 시)**

`create()` 호출 시 유형별로 등록된 `validators`가 현 시점의 상태를 검증한다.
검증기는 `pass`·`warn`·`fail` 등급을 돌려준다. `pass`는 아무것도 남기지 않고, `reviews`에 첨부되는 것은 `warn`뿐이며, `fail`은 요청을 만들지 않는다(`reopen`에서는 재상신되지 않고 rejected로 남는다). `warn`·`fail`의 동작은 아래 표와 같다.

| 등급 | 동작 | 성격 |
|------|------|------|
| `fail` | **요청 생성 차단** — 예외를 발생시켜 요청이 만들어지지 않는다 | 논리적으로 실행 불가능한 상태. 해소 없이는 승인해도 executor가 반드시 거부한다 |
| `warn` | 요청은 생성되되 경고가 reviews에 첨부된다 | 판단 여지가 있는 상태. 사용자가 상황을 보고 승인 여부를 결정할 수 있다 |

`fail`로 차단함으로써 Agent가 선행 조건을 먼저 해소(봇 전략 변경, 포지션 청산 등)한 뒤 재시도하도록 유도한다.

`create()`·`reopen()`에 넘긴 `params`가 객체가 아니면 검증기보다 먼저 `APPROVAL_VALIDATION_ERROR`로 거부한다(`create()`는 비어 있는 값을 빈 객체로 본다). 계좌를 받는 세 유형(`budget_change`·`rule_change`·`bot_create`)은 요청 때와 `params`를 넘긴 재상신 때 검증기보다 먼저 계좌(`params.config`가 객체이고 그 `account_id`가 null이 아니면 그것, 아니면 `params.account_id`)를 보고, 문자열이 아니면 `VALIDATION_ERROR`로 거부한다.

| 유형 | 검증 내용 | 등급 | 검증 주체 |
|------|----------|------|----------|
| `strategy_adopt`·`strategy_retire` | `params.strategy_id`·`params.report_id`가 null이 아닌 값으로 있으면 문자열인가(이 유형의 다른 검사보다 먼저 본다) | `fail` | ApprovalService(검증기) |
| `strategy_adopt` | `params.strategy_id`의 전략이 있고 REGISTERED 상태인가(ADOPTED는 「이미 채택된 전략입니다」, ARCHIVED는 「이미 보관된 전략입니다」) | `fail` | StrategyRegistry |
| `strategy_retire` | `params.report_id`가 누락되었는가 | `fail` | ApprovalService(검증기) |
| `strategy_retire` | 전략이 이미 ARCHIVED 상태인가 | `fail` | StrategyRegistry |
| `strategy_adopt`·`strategy_retire` | `params.report_id`의 리포트가 있고 그 리포트의 전략 이름·버전(`strategy_name`·`strategy_version`)이 전략의 `name`·`version`과 문자열로 같은가(정규화 없음). 전략의 확인(채택은 REGISTERED 검사, 폐기는 ARCHIVED 검사까지) 뒤에 본다. 어긋남의 문구에는 전략의 이름과 버전을 싣고 리포트의 내용은 싣지 않는다 | `fail` | ReportStore |
| `bot_create` | `params.config`의 키가 `bot_id`·`strategy_id`·`name`·`account_id`·`interval_seconds` 가운데에만 있고, `bot_id`·`strategy_id`·`name`이 null이 아닌 값으로 있으면 문자열이고, `interval_seconds`가 있으면 불리언이 아닌 정수이며, `BotConfig`로 변환 가능한가 | `fail` | BotManager |
| `bot_create` | 전략이 adopted 상태인가 | `fail` | StrategyRegistry |
| `bot_create` | 동일 ID의 봇이 이미 존재하는가(삭제한 봇의 ID 포함) | `fail` | BotManager |
| `bot_delete` | 보유 포지션이 있는가 | `fail` | Trade |
| `bot_delete` | 봇이 stopped 상태인가 | `fail` | BotManager |
| `bot_change_strategy` | 봇이 실행 중·정지 중이 아닌가 | `fail` | BotManager |
| `bot_change_strategy` | 전략이 adopted 상태인가 | `fail` | StrategyRegistry |
| `bot_assign_strategy` | 봇이 존재하는가 | `fail` | BotManager |
| `bot_assign_strategy` | 전략이 adopted 상태인가 | `fail` | StrategyRegistry |
| `bot_resume` | 봇이 stopped 또는 error 상태인가 | `fail` | BotManager |
| `bot_stop` | `params.bot_id`가 null이 아닌 값으로 있으면 문자열인가(봇이 실제로 있는지는 보지 않는다) | `fail` | ApprovalService(검증기) |
| `budget_change` | `params.bot_id`가 비어 있지 않은 문자열이고, `params.amount`가 있고 불리언이 아닌 0 이상의 유한한 숫자이며, `params.current`가 있으면 같은 형식인가(없으면 0으로 본다. 봇이 실제로 있는지는 보지 않는다) | `fail` | Treasury |
| `budget_change` | Treasury 미할당 잔액이 증액분을 감당할 수 있는가 | `warn` | Treasury |
| `rule_change` | `params.account_id`가 계좌 ID 형식이고 그 계좌의 RuleEngine이 있는가, `bot_id`의 봇이 있고 그 계좌의 봇인가, `rules`가 리스트이고 모든 항목을 룰로 만들 수 있는가(빈 리스트 허용, 봇 상태는 보지 않는다) | `fail` | RuleEngineManager·BotManager |

`bot_delete`·`bot_change_strategy`·`bot_assign_strategy`·`bot_resume`은 위의 검사보다 `bot_stop`과 같은 `params.bot_id`의 형식(배정·교체는 `params.strategy_id`도)을 먼저 본다.

검증기는 결과의 목록을 돌려준다. 그 가운데 `fail`이 있으면 `ApprovalValidationError`로 요청을 거부하고, `warn`은 `reviews`에 첨부한다.

정의: `ante.approval.service.ApprovalService._validate_params` (코드가 정본이다).

**2단계 — 실행 시 검증 (승인 후 executor 내부)**

`approve()` → executor 호출 시, executor는 **현 시점의 사전조건(precondition)**을 다시 검증한다.
사전 검증을 통과했더라도 승인 대기 중 상태가 변할 수 있으므로 이 검증은 필수적이다.
조건 불충족 시 executor가 예외를 발생시키며, 실행 실패로 기록된다.

| 유형 | 실행 시 사전조건 | 실패 시 |
|------|-----------------|--------|
| `strategy_adopt` | 전략이 REGISTERED 상태 — `StrategyRegistry.adopt_via_approval`(채택 전용, 전이표 검사)로 전략을 먼저 바꾸고 그 뒤에 리포트를 `adopted`로 바꾼다 | 거부 — 전략 미발견 또는 전이 불가(이미 ADOPTED·ARCHIVED). 전략의 전이가 거부되면 리포트는 바뀌지 않는다 |
| `strategy_retire` | 전략이 REGISTERED 또는 ADOPTED 상태 | 거부 — 이미 ARCHIVED 상태 |
| `budget_change` | `params.bot_id`·`params.amount`의 형식(1단계와 같다), Treasury 미할당 잔액 ≥ 증액분 | 거부 — 형식 오류 또는 자금 부족 |
| `bot_create` | `params.config`가 `BotConfig`로 변환 가능, 전략이 adopted 상태, 동일 봇 미존재 | 거부 — payload 오류, 전략 미채택 또는 봇 중복 |
| `bot_delete` | 봇이 stopped 상태, 보유 포지션 없음 | 거부 — 봇 중지 및 포지션 청산 필요 |
| `bot_change_strategy` | 봇이 실행 중·정지 중이 아님, 전략이 adopted 상태 | 거부 — 실행 중·정지 중에는 전략 변경 불가 또는 전략 미채택 |
| `bot_resume` | 봇이 stopped 또는 error 상태 | 거부 — 이미 running 상태 |
| `bot_assign_strategy` | 봇이 존재, 전략이 adopted 상태 | 거부 — 봇 미존재 또는 전략 미채택 |
| `rule_change` | 봇이 존재하고 그 계좌의 봇, `rules`가 리스트, 전략별 룰 저장값을 읽을 수 있음, 저장할 사전 전체를 룰로 만들 수 있음 | 거부 — 봇 미존재·계좌 불일치·잘못된 규칙·저장값 읽기 오류(저장하지 않는다). 저장한 뒤 그 계좌의 RuleEngine이 같은 룰을 싣지 못했거나 전략별 룰 원인의 차단이 남았으면 실행 실패로 끝나되 저장은 남아 재기동 때 적용된다(이력의 사유에 그렇게 적는다) |

알려진 한계(`strategy_adopt`·`strategy_retire`): 실행 단계는 리포트를 다시 보지 않는다 — 요청과 승인 사이에 리포트가 바뀌어도, 리포트의 대조가 생기기 전에 만들어진 대기 중인 결재여도 승인 때 리포트를 확인하지 않는다.

알려진 한계(`strategy_adopt`):
- 요청과 승인 사이에 전략의 상태가 바뀌면(채택·보관) 실행 단계가 전략의 전이를 거부한다 — 결재는 `execution_failed`이고 리포트는 바뀌지 않는다.
- 전략을 바꾼 뒤 리포트의 갱신이 저장소의 오류로 실패하면 전략만 ADOPTED로 남고 결재는 `execution_failed`다. 다시 승인해도 전략의 전이가 거부되므로 리포트는 고쳐지지 않는다.

알려진 한계(`bot_assign_strategy`·`bot_change_strategy`):
- 배정·교체 결재의 요청 단계는 전략의 로드와 계좌 거래소 일치를 보지 않는다. 실행 단계의 전략 준비(`BotManager`의 「전략 교체」 순서)가 막아 결재는 실행 실패(`execution_failed`)로 끝나고 봇은 바뀌지 않는다.
- 실행 단계의 채택 확인과 봇 설정 저장 사이(전략 준비 동안, 배정 결재는 실행 중인 봇을 멈추는 동안도)에 다른 결재가 그 전략을 폐기하면 폐기된 전략이 배정될 수 있다.

**실행 결과 기록**: executor 성공 시 `APPROVED` 상태를 유지하고, 실패 시 `EXECUTION_FAILED`로 전환한다. 결과와 에러 메시지는 감사 이력(`history`)에 기록된다.

실행 단계는 그 유형의 executor에 결재의 `params`를 넘겨 끝나기를 기다린다 — `approve()`와 전결의 `create()`가 같은 단계를 쓴다. 그 유형의 executor가 등록돼 있지 않으면 실패와 같은 전환(`EXECUTION_FAILED`)으로 다루고 이력의 `action`은 `no_executor`다(다른 처리가 먼저 결재의 상태를 바꿨으면 이 전환과 기록은 저장하지 않는다).

정의: `ante.approval.service.ApprovalService._execute_approved` (코드가 정본이다).

`execution_failed` 상태에서는 원인 해소 후 다음 전환이 가능하다:
- `approve()` → 재승인하여 executor 재실행
- `reject()` → 거절 처리
- `hold()` → 보류 전환
- `cancel()` → 철회

### Administrative cancellation (#1472 SPLIT-D)

`_VALID_APPROVAL_TYPES` SSOT (`frozenset(t.value for t in ApprovalType)`) 외의
`type` 값을 가진 legacy row 는 일반 `cancel()` 의 requester ownership rule
(`request.requester != requester` 거부) 로 정리할 수 없다. invalid row 의
`requester` 는 신뢰할 수 없거나 더 이상 존재하지 않을 수 있기 때문이다.

이런 row 만을 위한 administrative 경로로 `list_invalid_type_requests()` 와
`cancel_invalid_type_request()` 가 추가되었다.

**식별** — `list_invalid_type_requests(status=None)`
- `_VALID_APPROVAL_TYPES` 에 없는 `type` 의 row 만 반환한다 (`NOT IN`).
- 정상 type row 는 enum SSOT 의 모든 멤버를 자동으로 제외하므로 신규
  `ApprovalType` 멤버 추가 시 별도 코드 변경 없이 결과에서 빠진다.
- `status` 인자로 추가 필터링이 가능하다 (예: `pending`).

**Cleanup** — `cancel_invalid_type_request(id, *, resolved_by, suppress_notification=True, detail)`
- `request.type` 이 `_VALID_APPROVAL_TYPES` 안에 있으면 `ValueError` 로 거부
  한다. 정상 type row 가 administrative 경로로 처리되는 사고를 invariant
  로서 차단한다.
- 처리 가능 상태는 `pending`, `on_hold`, `execution_failed` 한정 (일반
  `cancel()` 과 동일한 status flow edge `pending|on_hold|execution_failed →
  cancelled` 를 재사용한다). 종결 상태(approved/rejected/cancelled/expired)
  는 `ValueError` 로 거부한다.
- status 는 `cancelled` 로, `resolved_by`/`resolved_at` 은 호출자가 전달한
  `resolved_by` 값(IPC `actor`) 로 기록된다.
- history 에 `cancelled_invalid_type` 액션이 append 되어 후속 audit 추적
  경로를 제공한다.
- `suppress_notification=True` (기본) 일 때는 `ApprovalResolvedEvent` /
  `NotificationEvent` 를 발행하지 않는다. legacy cleanup 알림이 운영자/
  Agent 에게 노이즈로 전달되는 것을 막기 위한 것이다. `False` 로 호출
  하면 일반 `cancel()` 과 동일하게 event/notification 경로를 탄다.

**Authorization boundary** — administrative mutation 이므로 호출 경계
(`approval.cancel_invalid` IPC) 는 `approval:admin` scope 를 필수로 한다.
일반 `cancel()` 이 `approval:write` 로도 통과하는 것과 구분된다. 인증된
member id 는 IPC `actor` 로 전달되어 service `resolved_by` 와 AuditLogger
`member_id` 양쪽에 동일 값으로 기록된다.

**Audit trail** — IPC 핸들러(`_handle_approval_cancel_invalid`) 는 성공
후 `audit_logger.log(member_id=actor, action="approval.cancel_invalid",
resource=f"approval:{id}", detail=request.type)` 를 호출한다.
`ServiceRegistry.audit_logger` 가 `None` (테스트/legacy 환경) 이면 audit
호출은 skip 되며, service `history` append 가 fallback 추적 경로다.

**Status flow** — 신규 edge 가 도입되지 않는다. 기존
`pending|on_hold|execution_failed → cancelled` edge 를 재사용한다
([06-status-flow.md](06-status-flow.md) 참고).
