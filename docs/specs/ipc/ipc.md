# IPC 모듈 세부 설계

> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/ipc/` 를 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) — "단일 asyncio 프로세스", D-002
> 참조: [cli/README.md](../cli/README.md) — CLI 커맨드 분류

## 개요

IPC 모듈은 **CLI 프로세스가 서버 프로세스의 서비스 계층을 호출**할 수 있게 하는 프로세스 간 통신 인프라이다.

### 배경

Ante는 "이벤트 드리븐 모듈러 모놀리스"로, 모든 핵심 컴포넌트가 단일 asyncio 프로세스 안에서 동일한 EventBus를 공유한다. 런타임 mutation은 이 프로세스 안에서 실행되어야 이벤트 체인이 정상 작동한다.

그러나 CLI는 별도 프로세스로 실행되며, 서비스를 독립적으로 생성한다. 이로 인해 CLI에서 발행한 이벤트가 서버의 구독자에 전달되지 않아, 런타임 부수효과(봇 중지, 예산 환수, 알림 등)가 누락된다.

IPC 모듈은 이 격차를 해소하여, **CLI가 서버 서비스 인스턴스를 통해 동일한 검증·실행·이벤트 경로**를 타도록 한다.

```
CLI (별도 프로세스)            서버 프로세스
┌──────────────────────┐       ┌─────────────────────────┐
│ 1. ANTE_MEMBER_TOKEN │       │ IPCServer               │
│    → 인증 (DB 읽기)  │       │  → CommandRegistry      │
│ 2. @require_scope    ├──────►│  → _dispatch()          │
│ 3. IPCClient.send()  │ Unix  │                         │
└──────────────────────┘ socket│  Service Registry       │
                               │  ├ EventBus             │
                               │  ├ BotManager           │
                               │  ├ RuleEngine           │
                               │  └ Treasury             │
                               └─────────────────────────┘
```

### 설계 원칙

- **단일 실행 경로**: 비즈니스 로직과 이벤트 발행은 서버 프로세스에서만 수행된다
- **권한 검증은 Member/CLI에서, 실행은 서버에서**: CLI가 Member SSOT 기반 인증·권한 확인 후 커맨드를 서버에 위임한다
- **기존 서비스 재사용**: 새로운 서비스 계층을 만들지 않고, 서버의 기존 서비스 인스턴스를 그대로 호출한다
- **오프라인 커맨드 비간섭**: 읽기 전용·오프라인 커맨드(조회, 백테스트 등)는 기존 "직접 모듈 임포트" 방식을 유지한다

## CLI 커맨드 분류

CLI 명령 시그니처의 SSOT는
[cli/03-commands.md](../cli/03-commands.md)다. 이 절은 그중 IPC 서버가 라우팅해야 하는
런타임 커맨드와 cold-path 예외만 설명한다.

구분 기준: **서버 프로세스가 보유한 EventBus 구독자, 인메모리 작업, 외부 연결,
인증·세션 상태가 관여하는가?**

- 있으면 → **런타임 커맨드** → IPC를 통해 서버에 위임
- 없으면 → **오프라인 커맨드** → 직접 모듈 임포트 (기존 유지)

### 런타임 커맨드 (IPC 대상)

명령·분류·필요 서비스·감사·요청 모델은 생성 문서
[ipc-commands.md](../../architecture/generated/ipc-commands.md), CLI에서 가는 길은 생성 문서
[cli-execution.md](../../architecture/generated/cli-execution.md)의 `runtime_ipc`, 각 명령이 부르는
서비스는 `src/ante/ipc/registry.py`의 `_handle_<명령의 점을 밑줄로>`다.
`ante bot signal-key --rotate`는 `bot.signal_key.rotate`를, `ante signal connect`는
`signal.connect`를 보낸다.

#### Account

`ante account create`, `ante account delete`, `ante account set-credentials`는 IPC 대상이 아니다.
이 명령들은 cold-path structural 커맨드이며, active Ante runtime이 살아 있으면 CLI guard에서 차단된다.
특히 `account.delete`는 1.0 IPC 계약(`CommandRegistry`)에 등록되지 않으며, cold-path CLI에서
직접 `AccountService.delete()`를 호출한다. 활성 봇이 남아 있는 계좌는 service preflight
(`AccountHasActiveBotsError`)에서 차단된다.

#### Bot

`bot.status`·`bot.info`·`bot.start`·`bot.stop`·`bot.update`의 응답은 `{"bot": info}`이고, 이 가운데
`bot.status`만 `strategy_registry`·`treasury_manager`·`trade_service`가 있으면 strategy·budget·positions를
보강한다. `info`에는 멈춘 사유 `stop_reason`이 있다(값과 `null`인 때는
[bot/03-design-decisions.md](../bot/03-design-decisions.md)의 「멈춘 사유」). `bot.list`는 `--account` 필터를 거친 뒤 7키(`bot_id`·`name`·`strategy_id`·`account_id`·`status`·`created_at`·`stop_reason`)를
`{"bots": [...]}`로 낸다. `bot.stop`과 `bot.remove`(`{bot_id, removed}`)의 응답에는 정리한 주문 `cleanup`
(`{cancelled, failed, lookup_failed, incomplete, steps_failed}` — 취소한 주문의 수, 취소에 실패한 주문과 예외로 끝난 정리
단계의 수, 열린 주문 조회의 실패, 기한을 넘긴 정리 단계의 수, 예외로 끝난 정리 단계의 수)이 더해진다. 취소에 실패한 주문의 수는 `failed`에서 `steps_failed`를 뺀 값이다. 실행 중이거나 정지 중인 봇의
`bot.remove`는 정지와 삭제의 정리를 한 정리로 센다(bot/03 「정지 때의 미체결 주문」). 건너뛴 주문은 키에 없다. 취소를 보내고 확인을 기다리는 주문이 있으면 그 수 `awaiting_confirmation`이 더해지고, 0이면 싣지 않는다. 명령은 멱등하다(bot/03 「BotManager」): 이미 멈춘 봇의
`bot.stop`은 성공이고 `cleanup`의 `cancelled`·`failed`·`incomplete`·`steps_failed`는 0이고 `lookup_failed`는 `false`다(이 정지가 정리한 것이 없다). `bot.positions`는 봇의 계좌로 좁힌 `{"positions": [...]}`(symbol·quantity·avg_entry_price·realized_pnl)이고
`trade_service`가 없으면 빈 목록이다. `bot.signal_key`는 `{bot_id, signal_key}`이고 `signal_key`는 null일 수 있다.

`bot.start`/`bot.stop`은 mutating, `bot.status`는 read-only다. 세 명령 모두 다음 stable
error code를 사용한다.

- `BOT_NOT_FOUND` (재사용 SSOT: `src/ante/bot/exceptions.py:BOT_NOT_FOUND_CODE`):
  `BotManager.get_bot()`이 `None`을 반환하거나, `bot.start`/`bot.stop`의
  `start_bot()` / `stop_bot()`이 `BotNotFoundError`를 올림(삭제 중이거나 삭제가 멈춘 봇의 시작과 정지).
- `BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED` (신규): `bot.start`에서 계좌의 브로커
  프리셋(`BROKER_PRESETS[account.broker_type].required_credentials`)이 요구하는
  인증정보 키 가운데 계좌의 `credentials`에 없거나 값이 비었거나 공백만인 키가 있음.
  메시지는 `계좌에 인증정보(<key>)가 설정되지 않았습니다`이고, 빠진 키가 여럿이면 `<key>`는
  프리셋 순서로 첫 키다. 필수 인증정보가 없는 브로커(`mock`)는 이 사전 확인을
  통과한다. 프리셋이 없는 `broker_type`은 `app_key`만 확인한다.
- `BOT_STATE_CONFLICT` (신규): `bot.start`/`bot.stop`의 `BotManager.start_bot()` /
  `stop_bot()` 호출 중 `BotNotFoundError` 밖의 `BotError`(서버 종료 중에 닿은 시작은
  「서비스가 종료 중입니다」). 쉬지 않는 봇(재시작 대기 포함)의 `bot.update`와 열린 주문·예산 환수·저장에서 멈춘 `bot.remove`도 이 코드다.
- `ACCOUNT_SUSPENDED` (재사용, `bot.start` 한정): 인증정보 사전 확인을 지난 뒤
  `BotManager.start_bot()`이 봇의 계좌가 정지(suspended)라 `AccountSuspendedError`로
  거부함(#3369). 봇의 상태는 바뀌지 않는다.
- `STRATEGY_NOT_FOUND` (재사용, `bot.create` 한정): `strategy_id`가 서버의 전략 레지스트리에 없음.

전략의 생성자나 `on_start`의 실패는 `bot.start`의 오류가 아니다 — 성공으로 답하고 그 실패는 봇의 실행의 실패다.

`treasury.allocate`·`treasury.deallocate`의 봇 확인(`BOT_NOT_FOUND`, 계좌 불일치의 `VALIDATION_ERROR`)은 [treasury/04-treasury-interface.md](../treasury/04-treasury-interface.md)의 `bot_status_checker` 항목이 정한다.

서버 실행 중 `ante bot list/info/positions/signal-key`는 각각 `bot.list` /
`bot.info` / `bot.positions` / `bot.signal_key` IPC로 서버의 live 상태를 우선
조회한다(#2112, read-only). 서버가 정지된 상태(`IPC_SERVER_NOT_RUNNING`)에서는
DB에 저장된 persisted snapshot 조회로 fallback한다(runtime IPC + snapshot
fallback). `IPC_TIMEOUT`/server-error는 stale snapshot 은폐를 막기 위해
fallback 없이 surface한다. 단, `ante bot remove`는 server stopped 상태에서 삭제의 의도만
DB에 적는다(정리는 다음 기동). 그 응답의 `cleanup`의 `cancelled`·`failed`·`incomplete`·`steps_failed`는 0이고 `lookup_failed`는 `false`다. 삭제는 두 경로 모두 keep 의미다.

#### Broker

일반 운영 CLI는 broker adapter를 직접 생성하지 않는다. 직접 생성 경로는 서버의
credentials 복호화, 연결 세션, rate limit, circuit breaker, audit 경로를 우회할 수
있다. 서버가 실행 중이 아닐 때의 직접 연결 폴백은 예외다. 서버가 거부하거나 응답하지
않으면 그 코드로 끝난다. `broker order`와 `broker stream prices`는 일반 운영 IPC 대상이 아니며 별도
maintenance/test 스펙 없이는 제공하지 않는다.

`broker.reconcile` 응답의 `fix`는 요청의 플래그이고, `fix_applied`는 보정 경로를
탔는가다. `fix`이고 계좌의 봇이 정확히 하나이면 `true`이며, 보정 건수가 0이어도
`true`다. 봇이 0개이거나 둘 이상인 계좌는 감지만 하므로
([15-reconciliation.md](../broker-adapter/15-reconciliation.md)) `false`다.
`corrections`는 실제 보정 건수(`adjustments`의 길이)다. `ante broker reconcile --fix`의
사람용 출력은 `fix_applied`가 `false`이면 보정 건수 대신 자동 보정을 하지 않았다는 한
줄을 낸다(#2632). `--fix`의 뒤에 고치지 않아 표지가 선 종목이 있으면
([trade/03-07](../trade/03-07-position-reconciler.md#대사가-미룬-종목의-표지-4000)) 응답의
`unfixed`에 종목마다 `symbol`과 `reason`(미룬 때의 사유)을 싣고, 사람용 출력에 종목마다 한 줄을 낸다.
앞서 선 표지가 남은 종목도 든다. 그동안 `bot.positions`는 장부를 싣고, 전략은 [잠정 보유](../trade/03-07-position-reconciler.md#쉬는-동안의-잠정-보유-3945)가 있으면 그것을 본다.
그런 종목이 없으면 `unfixed` 키가 없다. `fix_applied`의 뜻은 그대로다(#3945).

#### Signal

`signal.connect`는 단일 `ante.sock` 위에서 connection-upgrade(3-phase)로 동작하는 유일한
streaming 커맨드다. 핸드셰이크 자체는 `is_mutating=False` read-only이며, 일반 요청
envelope으로 `_dispatch`를 통과해 lifecycle gate와 `required_services`(`bot_manager`)
preflight를 재사용한다.
핸드셰이크 4-게이트 검증과 wire 계약은 `### Signal connect 스트리밍 프로토콜` 절에서
정규로 기술한다. 신규 TCP/WS 포트나 두 번째 소켓 파일은 도입하지 않는다.

### 오프라인 커맨드 (기존 유지)

`system start`, `system stop`, `system status`, 서버 live 상태가 필요 없는 조회
커맨드, `backtest`, `data`, `strategy validate/submit`, `report`, `instrument`,
`member list/info`, `audit` 등.

조회 커맨드라도 서버가 가진 live 상태를 읽어야 하면 런타임 IPC 대상이다. 대표적으로
`bot list/info/status/positions/signal-key`의 live 조회와
`broker status/balance/positions`가 여기에 속한다.

`signal connect`는 더 이상 오프라인 커맨드가 아니다. 데몬에서 RUNNING 중인 봇의
LIVE `svc.bot_manager`/`svc.eventbus`를 경유해 외부 시그널을 전달하고 fill/order_update를
역방향 스트림으로 되돌리는 streaming 런타임 커맨드로, IPC를 통해 서버에 위임한다(아래
`#### Signal` 절과 `### Signal connect 스트리밍 프로토콜` 절). 이 재분류 자체가 #2333의
스펙 레벨 root cause 정정이다 — CLI 프로세스가 자체 `EventBus`/`BotManager`를 구성하던
기존 경로는 데몬 구독자에 닿지 않는 dead-end였다. 분류·계약은 본 스펙에서 확정된다.

### Cold-path structural 커맨드

서버 topology를 바꾸는 명령은 IPC로 서버에 위임하지 않는다. active Ante runtime이
살아 있으면 실패하고, 서버 정지 상태에서만 직접 DB를 수정한다(정책은
[단일 active runtime 정책](../config/03-design-decisions.md#10-단일-active-runtime-정책)). 명령의 목록은 생성 문서
[cli-execution.md](../../architecture/generated/cli-execution.md)의 `cold_path`이고, 분류의 뜻은
[cli/03-commands.md](../cli/03-commands.md#실행-분류)가 정한다.

`account.delete`는 1.0 IPC 계약에서 제외된다. cold-path CLI는 `AccountService.delete()`를
직접 호출하며, IPC 라우팅 테이블(`CommandRegistry`)에 등록하지 않는다.

### 서버 정지 maintenance fallback

`member register/set-emoji/suspend/reactivate/revoke/rotate-token/reset-password/regenerate-recovery-key/recover-token`은
서버 실행 중 런타임 IPC 대상이다. 같은 `config_dir`의 서버가 정지된 상태에서는
bootstrap, recovery, 비상 revoke 같은 운영 복구를 위해 CLI가 MemberService를 직접
생성할 수 있다. 이 fallback은 account cold-path처럼 서버 topology를 바꾸지는 않지만,
인증·세션 상태를 바꾸므로 서버 실행 중 직접 DB 수정은 금지한다.

## IPCServer lifecycle state

IPCServer는 shutdown 중 활성 IPC connection이 새 mutating 명령을 dispatch하는 race를
막기 위해 명시적인 lifecycle state를 가진다.

| 상태 | 진입 시점 | IPC dispatch 정책 |
|------|-----------|------------------|
| `RUNNING` | `start()`가 Unix socket listener와 파일 권한 설정을 완료한 직후 | 모든 등록 명령을 정상 dispatch |
| `SHUTTING_DOWN` | `stop_accepting()` 진입 직후, listener `close()` 호출 전 | mutating 명령은 `SERVICE_UNAVAILABLE`로 거부, read-only 명령은 통과 |
| `DRAINING` | `_shutdown()`이 BrokerAdapter disconnect/DB close 같은 리소스 종료에 들어가기 직전, 또는 `stop()` facade가 drain을 시작하기 직전 | mutating/read-only를 포함한 모든 명령을 `SERVICE_UNAVAILABLE`로 거부 |
| `STOPPED` | `unlink_socket()` 종료 시점 | mutating/read-only를 포함한 모든 명령을 `SERVICE_UNAVAILABLE`로 거부 |

`SHUTTING_DOWN`에서 read-only 명령을 통과시키는 이유는 BotManager와 DB가 아직 살아
있는 초기 shutdown 구간의 운영 가시성을 보존하기 위해서다. 반대로 `DRAINING` 이후는
BrokerAdapter disconnect와 DB close가 시작되는 구간이므로 read-only도 closed resource
접근 위험이 있어 거부한다.

`stop_accepting()`은 새 연결 수락만 중지하고 소켓 파일을 유지한다. cold-path guard는
서버의 실행 잠금을 먼저 보고, 잠금이 없으면 살아 있는 PID와 소켓 파일(또는 시작 표식)을,
값이 CLI 자신의 PID이면 소켓의 응답을 본다([정본](../config/03-design-decisions.md#10-단일-active-runtime-정책)).
`unlink_socket()`은 BotManager/DB 종료 이후 lifecycle 마지막 단계에서만 호출되며, 그 뒤에도
잠금이 풀릴 때까지 guard는 거부한다.
잠금이 없을 때 PID 신호 확인(신호 0)이 권한 오류를 내면 PID가 살아 있는 것으로 본다.

상태는 앞으로만 바뀐다. 허용 전이는 `STOPPED`→`RUNNING`,
`RUNNING`→`SHUTTING_DOWN`·`DRAINING`·`STOPPED`, `SHUTTING_DOWN`→`DRAINING`·`STOPPED`,
`DRAINING`→`STOPPED`이다. 수명주기 메서드가 이 표에 없는 전이를 요구하면 상태를 바꾸지
않고 돌아간다. 이때 `start()`는 listener와 소켓 파일을 건드리지 않고(`STOPPED`가 아닐 때의
시작은 아무것도 하지 않는다), `stop_dispatching()`·`unlink_socket()`도 아무것도 하지 않는다.
따라서 `STOPPED`에서의 `stop()`은 그 경로의 소켓 파일을 지우지 않는다. `stop_accepting()`만은
상태와 관계없이 남은 listener가 있으면 닫는다.

`start()`는 소켓 경로에 파일이 있으면 바인드하기 전에 접속해 본다. 접속이 성공하거나 1초 안에
끝나지 않으면 파일을 지우지 않고 기동에 실패하고, 접속이 거부되거나 그 파일이 소켓이 아니면
낡은 파일로 보고 지운 뒤 바인드하며, 그 밖의 접속 오류이면 파일을 지우지 않고 기동에 실패한다.
`unlink_socket()`은 지금 그 경로의 파일이 `start()`가 바인드했을 때의 장치·inode와 같을 때만
지우고, 이 인스턴스가 바인드한 적이 없으면 지우지 않는다. 파일을 지우지 않을 때도 상태 전이는
지울 때와 같다.

## Handler taxonomy

`CommandRegistry`는 각 등록 명령을 `CommandSpec`으로 보관하며, `is_mutating` taxonomy를
명시한다. 이 taxonomy는 `SHUTTING_DOWN` 상태에서 mutating 명령만
`SERVICE_UNAVAILABLE`로 거부하기 위한 서버 측 계약이다.

- **mutating**: 서버 인메모리 상태, DB, 계좌/봇/예산/설정/결재/정산 상태를 변경하거나
  변경 이벤트를 발행하는 명령
- **read-only**: 서버가 보유한 live adapter를 통해 상태를 조회하지만 서버/DB 상태를
  변경하지 않는 명령

등록된 명령마다의 taxonomy(`is_mutating`)와 `required_services`, `audit_action`, 요청 모델과
그 필드는 `register_all_handlers()`의 등록이 정본이고, 생성 문서
[ipc-commands.md](../../architecture/generated/ipc-commands.md)에서 본다. 생성 문서의 CLI 경로
열은 CLI 계약에서 그 명령을 `ipc_command`로 가진 경로다(CLI가 옵션에 따라 보내는 다른 명령은 위
런타임 커맨드 절을 본다). 새 handler의
`is_mutating`은 위 정의로 정하고, 생성 문서는 `scripts/generate_ipc_commands.py`로 다시 만든다
(CI가 `--check`로 대조한다).

`broker.reconcile`은 CLI `--fix=False` 경로에서도 같은 IPC command를 사용하지만, 한 command
이름에 mutating/read-only 의미를 섞지 않고 일괄 mutating으로 분류한다. dry-run 전용
IPC command 분리는 별도 이슈 범위다.
가상 계좌에 대한 `broker.reconcile`은 브로커 조회 전에 `ACCOUNT_RECONCILE_NOT_APPLICABLE`로
거부된다([15-reconciliation.md](../broker-adapter/15-reconciliation.md)).

`account.delete`처럼 1.0 IPC 계약에서 제외되어 `CommandRegistry`에 등록되지 않는 명령은
taxonomy 대상이 아니다. `member.*` 10개(`member.update_scopes` + admin mutation 9개)는 모두
`register_all_handlers()`에 wiring되어 있으며, CLI는 서버 실행 중 runtime IPC로 위임하고 서버
정지 시 maintenance fallback으로 `MemberService`를 직접 생성한다(IPC-first + 서버 정지 fallback,
#2113).

`member.register` / `member.rotate_token` / `member.recover_token`의 발급 토큰과 `member.regenerate_recovery_key`의 새
recovery key는 사용자 표시용 result에만 담고 audit detail / audit_log / IPC error envelope /
server 로그 어디에도 노출하지 않는다. `member.reset_password`가 받는 recovery key와 새 패스워드도
result·audit detail·server 로그에 싣지 않는다. `member.reset_password` / `member.regenerate_recovery_key` / `member.recover_token`은
auth-exempt이므로 대상 master member_id를 client가 아니라 서버 handler에서 master-lookup으로
해석하고, audit의 member_id는 client actor(스푸핑 가능)가 아니라 handler가 고정한 sentinel 상수로
기록한다.

## 통신 프로토콜

### 전송 계층

- **Unix domain socket**: Config resolver가 정규화한 `runtime.socket_path`
  - 기본값: `<config_dir>/run/ante.sock`
  - `system.toml`에는 `runtime.socket_path = "run/ante.sock"`처럼 `config_dir` 기준 상대 경로를 기록한다.
- 서버 기동 시 소켓 생성, 종료 시 삭제
- 파일 시스템 권한으로 접근 제어 (소유자만 접근 가능, `0o600`)

CLI와 서버는 같은 `--config-dir` 또는 `ANTE_CONFIG_DIR`을 사용할 때 같은 socket을 본다.
CWD나 `db.path` parent에서 socket 위치를 파생하지 않는다.

### 메시지 형식

JSON 기반, 길이 접두사(length-prefixed) 프레이밍.

IPC 응답 envelope(`status:"ok"` + `result` / `status:"error"` + `error`) 형태의
normative SSOT는 [contracts/envelopes.md](../contracts/envelopes.md)다. 본 절은
요청 envelope 형태와 응답 envelope 의 IPC 측 적용 예시만 기술한다. 새 필드
추가/변경은 본 절이 아닌 SSOT 문서를 우선 갱신한다.

**요청**:
```json
{
  "id": "uuid-v4",
  "command": "system.halt",
  "args": {
    "reason": "긴급 중지"
  },
  "actor": "master"
}
```

| 필드 | 타입 | 설명 |
|------|------|------|
| `id` | `string` (UUID v4) | 요청 식별자. 응답의 `id`와 매칭 |
| `command` | `string` | IPC 커맨드 (`CommandRegistry` 키) |
| `args` | `dict` | 커맨드 파라미터. 모든 명령은 요청 모델을 가진다. `_dispatch`가 그 모델로 한 번 검증한다. 모르는 키와 정의역 밖 값은 핸들러를 부르지 않고 `VALIDATION_ERROR`로 거부한다 |
| `actor` | `string` | CLI에서 인증된 멤버 ID (감사 추적용). 인증 면제 recovery 커맨드는 `"unknown"` 또는 recovery 대상 member_id |

**응답 (성공)** — IPC success envelope의 적용 예시. envelope 형태 SSOT는
[contracts/envelopes.md — IPC success envelope](../contracts/envelopes.md#ipc-success-envelope):

```json
{
  "id": "uuid-v4",
  "status": "ok",
  "result": {
    "status": "halted", "accounts_changed": 1, "changed_at": "2026-01-01T00:00:00.123456Z", "accounts": [{"account_id": "main", "previous_status": "active", "status": "suspended", "changed": true}]
  }
}
```

`result` payload(위의 `system.halt`·`system.clear_halt` 예: `status`는 envelope의 `"ok"`와 다른 필드로 `"halted"`/`"halt_cleared"`, `accounts_changed`는 `changed`가 참인 항목 수, `changed_at`, `accounts`는 `AccountService.suspend_all`/`activate_all`의 반환.
`{"bot": ...}` 등)는 도메인 IPC 커맨드별 계약이며 envelope 형태가 아니다.

**응답 (실패)** — IPC error envelope의 적용 예시. envelope 형태 SSOT는
[contracts/envelopes.md — IPC error envelope](../contracts/envelopes.md#ipc-error-envelope):

```json
{
  "id": "uuid-v4",
  "status": "error",
  "error": {
    "code": "ACCOUNT_NOT_FOUND",
    "message": "계좌를 찾을 수 없습니다: qa-acct-01"
  }
}
```

`error.code` 값의 vocabulary(taxonomy, 도메인 prefix 규칙, 공통 코드 SSOT)는
[`docs/specs/contracts/error-taxonomy.md`](../contracts/error-taxonomy.md) SSOT에
lock 되어 있다. 본 절은 envelope 형태만 다루며 vocabulary는 재정의하지 않는다.
현재 사용되는 공통 코드(`UNKNOWN_COMMAND`, `SERVICE_UNAVAILABLE`,
`SERVICE_NOT_CONFIGURED`, `VALIDATION_ERROR`, `EXECUTION_ERROR`) 의 의미는 위 SSOT를 따른다. 현재
사용되는 공통 코드 일부는 아래 [에러 처리](#에러-처리) 표에 예시로 기록한다.

### 프레이밍

```
[4바이트 빅엔디안 길이][JSON 페이로드]
```

최대 메시지 크기: 1MB

### Signal connect 스트리밍 프로토콜

`signal.connect`는 표준 요청/응답 lockstep과 달리, 단일 `ante.sock` 위에서
connection-upgrade(hijack)로 long-lived 양방향 스트림을 운반하는 유일한 커맨드다.
신규 소켓/포트를 만들지 않고, outer wire 프레임(`[4바이트 빅엔디안 길이][UTF-8 JSON]`,
최대 1MB)을 그대로 재사용한다. inbound(`signal`/`query`/`ping`) · outbound
(`ack`/`result`/`fill`/`order_update`/`pong`/`error`/`closed`) JSON-Lines 메시지
vocab과 shape의 SSOT는 bot 모듈 스펙([bot/04-eventbus-integration.md](../bot/04-eventbus-integration.md),
[bot/03-design-decisions.md](../bot/03-design-decisions.md))이다. 본 절은 IPC 전송
계층의 3-phase·framing·timeout·종료 계약만 기술한다. `order_update` 프레임의
`status` vocab은 bot 스펙을 따르며, 주문 정정 v1(price-only, #2391)이 `modified`
status를 추가했다(전송 계층 framing/shape는 무변경 — `{type:"order_update", order_id,
status, reason}`).

#### 3-Phase 연결

| Phase | 방향 | 프레임 | 내용 |
|-------|------|--------|------|
| A — 핸드셰이크 요청 | client→daemon | 정확히 1 | 표준 요청 envelope. `{"id":"<uuid>","command":"signal.connect","args":{"key":"sk_..."},"actor":"<member_id>"}`. 키는 `args.key`에만. `_dispatch`를 통과해 lifecycle gate + `required_services`(`bot_manager`) + typed-exception→stable-code 변환을 재사용. `args`가 요청 모델을 통과하지 못하면 4-게이트 전에 `VALIDATION_ERROR` |
| B — 핸드셰이크 응답 | daemon→client | 정확히 1 | OK: `{"id":<same>,"status":"ok","result":{"bot_id":"<id>","account_id":"<id>"}}`. ERROR: `{"id":<same>,"status":"error","error":{"code":<CODE>,"message":<MSG>}}` 1프레임 후 close(Phase C 미진입). 핸들러가 반환하는 `_stream` 센티넬은 wire 전송 직전 strip되어 절대 노출되지 않음 |
| C — 스트림 바디 | 양방향 | 무제한 | OK 후에만 진입. 각 프레임 = 1 JSON-Lines 객체. RPC가 아니므로 `id` 상관관계 없음. 종료 = 어느 쪽이든 소켓 close(EOF), 또는 데몬이 보내는 단일 `{"type":"closed","reason":...}` 프레임 |

핸드셰이크 4-게이트(데몬-side, LIVE 상태)는 순서대로: ① signal key 검증
(`validate_signal_key` → None이면 `INVALID_SIGNAL_KEY`), ② 봇 존재
(`get_bot` → None이면 `BOT_NOT_FOUND`), ③ 봇 RUNNING(`BOT_NOT_RUNNING`),
④ 봇이 외부 시그널 수용(`BOT_NOT_ACCEPTING_SIGNALS`). 첫 프레임이 비-dict로
decode되면 `MALFORMED_REQUEST` 1프레임 후 close. 같은 봇에 이미 active session이
있으면 두 번째 핸드셰이크는 `BOT_SIGNAL_CHANNEL_BUSY`로 거부한다(본 릴리스는 bot_id당
단일 connect). 위 stable code들의 vocabulary SSOT는
[error-taxonomy.md](../contracts/error-taxonomy.md)다.

lifecycle gate는 일반 명령과 동일하게 적용된다. `signal.connect`는 `is_mutating=False`
이므로 `SHUTTING_DOWN`에서 핸드셰이크는 통과하지만, `DRAINING`/`STOPPED`는
`SERVICE_UNAVAILABLE`로 거부된다. 데몬 shutdown 시 활성 스트림은 DRAINING 전이에서
`{"type":"closed","reason":"draining"}`로 정리된다.

#### 1:1 framing 불변

- **모든 논리 JSON-Lines 메시지 = 정확히 1 length-prefixed 프레임.** 한 프레임에
  여러 메시지를 묶거나(batching) 이중 framing하지 않는다.
- **데몬은 프레임 내부 payload에 trailing `'\n'`(embedded newline)을 싣지 않는다.**
  `'\n'` 재부착은 CLI가 stdout으로 기록할 때만 수행한다. raw-newline 모드 전환은 없다.
- 프레임 단위 1MB 초과 시 데몬은 비치명 `{"type":"error","message":"result_too_large"}`로
  응답하고 스트림을 유지한다(close 아님).

#### Timeout 계약

- **핸드셰이크 응답(Phase B)에만** bounded 30s timeout을 적용한다
  (`asyncio.wait_for(decode, 30)`).
- **Phase C 스트림 바디 read에는 per-read timeout을 절대 적용하지 않는다.** idle
  스트림(무전송 대기)은 정상이며, liveness는 app-level `{ping→pong}` heartbeat로
  확인한다. 표준 `IPCClient.send`의 30s decode timeout 경로는 Phase C에 재사용하지
  않는다.

#### `closed.reason` 정규 vocab (SSOT)

데몬 주도 종료는 정확히 1개 `{"type":"closed","reason":<...>}` 프레임을 best-effort로
보낸 뒤 소켓을 닫는다. `reason`은 다음 단일 정규 집합으로 통일한다:
**`{rotated, deleted, bot_stopped, draining, lagged}`**.

| 트리거 | reason |
|--------|--------|
| signal key 회전(`bot.signal_key.rotate`) | `rotated` |
| 봇 삭제(`bot.remove`) | `deleted` |
| 봇이 RUNNING 이탈(stop/error/suspend 등 — 정밀 트리거 집합은 [bot/03-design-decisions.md](../bot/03-design-decisions.md) SSOT) | `bot_stopped` |
| 데몬 shutdown DRAINING 전이 | `draining` |
| out_queue overflow(느린 소비자) | `lagged` |

외부 소비자는 **알 수 없는 `reason`을 generic terminal close로 처리**해야 한다
(forward-compat). standalone `shutdown` reason은 없으며, 유일한 shutdown 트리거는
DRAINING 전이로 `draining`을 발화한다. teardown trigger 메커니즘의 정밀 계약은
[bot/03-design-decisions.md](../bot/03-design-decisions.md)를 따른다.

> coherence minor 해소: teardown 표의 `bot_stopped` 트리거 셀은 enumeration 권위를 bot/03으로 단일화("정밀 트리거 집합은 bot/03 SSOT")하여 03과의 비대칭을 제거했다. closed.reason vocab 집합 자체는 03/spec §6과 byte-identical.

## 컴포넌트 설계

### IPCServer

서버 프로세스에서 Unix socket을 열고, CLI 커맨드를 수신하여 서비스 계층으로 라우팅한다.

```
소스: src/ante/ipc/server.py
```

공개 메서드: `src/ante/ipc/server.py`의 `IPCServer`(시그니처와 설명은 소스의 독스트링이 정본이다).

### IPCClient

CLI 프로세스에서 서버의 Unix socket에 연결하여 커맨드를 전달하고 결과를 수신한다.

```
소스: src/ante/ipc/client.py
```

공개 메서드: `src/ante/ipc/client.py`의 `IPCClient`(시그니처와 설명은 소스의 독스트링이 정본이다).

### CommandRegistry

커맨드 문자열을 서비스 메서드에 매핑하는 라우팅 테이블.

```
소스: src/ante/ipc/registry.py
```

공개 메서드: `src/ante/ipc/registry.py`의 `CommandRegistry`(시그니처와 설명은 소스의 독스트링이 정본이다).

`CommandHandler` 시그니처와 `CommandSpec` 필드는 소스(`src/ante/ipc/registry.py`의 `CommandSpec`)가 정본이다.

### ServiceRegistry

서버의 서비스 인스턴스를 모아 놓은 컨테이너.

```
소스: src/ante/core/registry.py
```

정의: `ante.core.registry.ServiceRegistry` (코드가 정본이다).

- `audit_logger`: #1472: approval.cancel_invalid audit
- `notify_operator`: 운영자 알림 함수(제목, 문구). 데몬 조립이 error·system 알림 발행으로 채우고, None이면 알림 없이 로그만 남긴다

`audit_logger` 는 administrative mutation IPC (`approval.cancel_invalid`) 가
정상 환경에서 `audit_log` 테이블에 기록을 남기기 위한 optional 필드다.
테스트/legacy 환경에서는 `None` 이 허용되며, 핸들러는
`getattr(svc, "audit_logger", None)` 패턴으로 안전하게 분기한다 — `None` 일
때는 service 의 `history` append 가 fallback 추적 경로다.

## 에러 처리

`error.code` 값의 vocabulary와 분류(category, `EXECUTION_ERROR` 허용 범위,
`SERVICE_NOT_CONFIGURED` 의미, broker external code 분리, redaction)는
[`docs/specs/contracts/error-taxonomy.md`](../contracts/error-taxonomy.md) SSOT가
lock 한다. 본 절은 IPC server lifecycle/디스패치에서의 적용 예시만 기술한다.
특히 `_dispatch`는 에러 레지스트리로 코드를 정한다. 레지스트리에 없는 예외가
`EXECUTION_ERROR`로 접히는 것은 SSOT의
[`EXECUTION_ERROR` 허용 범위](../contracts/error-taxonomy.md#execution_error-허용-범위)를
따른다 — domain exception이 레지스트리 미등록으로 `EXECUTION_ERROR`로 접히는 것은
drift다.

| 상황 | 동작 |
|------|------|
| 서버 미기동 (소켓 없음·연결 거부) | 런타임 전용 커맨드는 `IPCClient`가 `ServerNotRunningError` 발생. CLI는 `"서버가 실행 중이 아닙니다. 'ante system start'로 시작하세요."` 출력 후 종료. member maintenance fallback 대상은 IPC 실패 전/후 직접 MemberService 경로로 전환 가능 |
| 타임아웃 (연결 30초, 응답 기본 30초 — `bot stop`은 4분, `bot remove`는 6분) | `IPCClient`가 `IPCTimeoutError` 발생. CLI는 `"서버 응답 시간 초과"` 출력 후 종료(비밀을 발급·재발급하는 명령 넷은 안내를 덧붙인다 — [envelopes.md](../contracts/envelopes.md)) |
| 그 밖의 연결 실패 (권한 거부 등) | 감싸지 않고 올려 명령의 미분류 예외 출구로 끝난다(기본 `EXECUTION_ERROR`. `rule update`·`strategy set-status`는 각각의 도메인 코드). 폴백 없음 |
| 서버 내부 에러 | 응답 `status: "error"` 반환. CLI는 `error.code` + `error.message` 출력 |
| 미등록 커맨드 | `_dispatch`에서 `UNKNOWN_COMMAND` 에러 응답 |
| 인자 검증 실패 | 모든 명령은 요청 모델을 가진다. 인자가 모델을 통과하지 못하면 핸들러를 부르지 않고 `VALIDATION_ERROR` 에러 응답. 메시지는 명령 이름과 필드 경로·검증 종류만 싣는다(`<명령> 인자 검증 실패: <필드 경로>(<검증 종류>), …`). 모르는 키의 이름은 필드 경로로 실리고(인쇄 가능하지 않은 문자는 이스케이프한다), 키 이름 외의 입력값은 싣지 않는다. 전체 응답이 메시지 최대 크기(1MB)를 넘게 되면 앞에서부터 들어가는 필드만 싣고 나머지는 `외 N건`으로 줄인다 |
| 뒤집힌 날짜 범위 (`broker.order_history`) | 요청 모델은 두 날짜의 형식만 본다. 순서는 핸들러가 브로커를 부르기 전에 빈 쪽을 기본 구간으로 채운 실효 구간으로 검사해 `INVALID_DATE_RANGE` 에러 응답을 낸다(#2736, #3057). |
| 킬 스위치의 일부 계좌 실패 (`system.halt`·`system.clear_halt`) | `ACCOUNT_SUSPEND_ALL_FAILED`·`ACCOUNT_ACTIVATE_ALL_FAILED` 에러 응답. 메시지는 실패한 계좌 id와 바뀐 계좌 수만 싣고 원인 예외의 문자열은 싣지 않는다. 성공 응답의 `accounts` 목록은 오지 않는다. 감사는 남는다([audit.md](../audit/audit.md#cliipc-기록-대상)) |
| 변경 명령의 성공 뒤 감사 기록 실패 | 핸들러의 성공 응답 그대로. 오류 로그와 운영자 알림([audit.md](../audit/audit.md#cliipc-기록-대상)) |
| shutdown 중 mutating 명령 | `SHUTTING_DOWN` 상태의 mutating 명령은 `SERVICE_UNAVAILABLE` 에러 응답 |
| 리소스 drain 중 dispatch | `DRAINING` 상태의 모든 명령은 `SERVICE_UNAVAILABLE` 에러 응답 |
| 서버 종료 후 dispatch | `STOPPED` 상태의 모든 명령은 `SERVICE_UNAVAILABLE` 에러 응답 |

## 보안 고려

- **소켓·runtime dir 파일 권한**: 소켓 파일은 생성 시 `0o600`(소유자만 읽기/쓰기), runtime
  디렉터리(`<config_dir>/run/`)는 `0o700`으로 생성·강제한다(umask에 의존하지 않으며, 기존
  디렉터리도 권한을 검증한다) — 로컬 머신의 다른 사용자 접근 차단
- **인증 이중화 불필요**: 일반 CLI는 이미 `ANTE_MEMBER_TOKEN`으로 인증 + Member scope 확인을 수행하므로, IPC 계층에서 재인증하지 않는다. IPC는 별도 permission vocabulary를 소유하지 않고 `actor` 필드로 감사 추적만 전달한다. `member reset-password`와 `member recover-token`처럼 인증 면제 recovery 커맨드는 토큰 대신 recovery key 또는 현재 패스워드를 서버 서비스가 검증한다
- **`signal.connect` 키 검증은 데몬-side**: 실질 인가는 signal key 검증이며,
  `validate_signal_key`를 데몬 핸들러에서 `svc.bot_manager` 경유로 수행한다. CLI
  `@require_auth`는 "CLI 명령 실행 여부"만 게이트한다. signal key(`sk_` 접두)는 audit
  detail / audit_log / IPC error envelope / `closed` 프레임 / 서버 로그 어디에도 노출하지
  않는다(핸드셰이크 실패 path도 키를 traceback에 싣지 않는다)
- **`signal.connect` cross-bot 누출 방지**: `ExternalSignalEvent`의 `account_id`/`bot_id`는
  항상 LIVE `bot.config`에서만 생성하며, 클라이언트가 보낸 `account_id`/`bot_id`는
  무시·override 불가다. 연결당 `SignalChannel`은 단일 `bot_id`에 바인딩되고,
  fill/order_update는 `event.bot_id == bot.bot_id` 필터로 자기 봇만 수신한다
- **`signal.connect` audit actor sentinel**: connect는 연결당 1회만 audit하며(per-signal
  audit 금지), audit의 member_id는 spoof 가능한 client-supplied `actor`가 아니라 sentinel
  `ipc`로 기록한다(`server.py`의 `actor` 기본값 정합, #2113). audit 기록은
  채널을 등록한 뒤 `audit_logger`가 구성된 경우에만 getattr-safe하게 1회 수행하고, 실패하면 등록을 뺀다
- **요청 크기 제한**: 메시지 최대 크기 1MB — 과도한 페이로드 차단
- **인자 검증 실패의 입력 비노출**: 요청 모델 검증 실패의 응답과 서버 로그에는 필드 경로와
  검증 종류만 실린다(로그 한 줄도 같은 메시지다). 모르는 키의 이름은 필드 경로로 실리고(인쇄 가능하지 않은 문자는 이스케이프한다),
  키 이름 외의 입력값은 싣지 않는다. 검증 실패는 경고 수준 한 줄로 남고 traceback을 남기지 않는다

> `signal.connect` 보안 불변(키 검증 daemon-side·키 비노출·account_id/bot_id LIVE-only·
> dir 0o700·actor sentinel audit)은 본 스펙의 계약이며 `src/ante/ipc/registry.py`의
> `_handle_signal_connect`와 `src/ante/ipc/server.py`에 반영되어 있다.

## 파일 구조

```
src/ante/ipc/
├── __init__.py
├── server.py       # IPCServer — asyncio Unix socket 서버
├── client.py       # IPCClient — CLI용 클라이언트
├── registry.py     # CommandRegistry (커맨드 → 서비스 라우팅)
├── requests.py     # IPCRequest — 요청 모델 기반 클래스와 명령별 요청 모델
└── protocol.py     # 메시지 직렬화/역직렬화, 프레이밍

src/ante/core/
└── registry.py     # ServiceRegistry (서비스 컨테이너)
```
