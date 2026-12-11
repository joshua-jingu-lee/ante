# CLI 모듈 세부 설계 - 커맨드 상세

> 인덱스: [README.md](README.md)

# 커맨드 상세

## SSOT 원칙

이 문서는 Ante CLI의 **명령 시그니처, 실행 분류, 서버 실행 중 동작**에 대한 단일 출처(SSOT)다.
모듈별 문서는 도메인 동작과 예시를 설명할 수 있지만, CLI 옵션·인자·runtime/offline
분류가 이 문서와 충돌하면 이 문서를 우선한다.

전략 파일 경로와 등록된 전략 ID는 분리한다. 전략 파일은 `ante strategy submit <path>`와
`ante backtest run <strategy_path>`에서만 직접 받는다. 봇 생성은 등록된 전략 ID를
사용한다.

## 공개 명령 allowlist (인증 면제)

> 정책 SSOT: [D-015 default-deny 인증 게이트](../../decisions/D-015-default-deny-auth-gate.md)
> 게이트 책임 분리: [02-design-decisions.md — default-deny CLI 인증 게이트](02-design-decisions.md#default-deny-cli-인증-게이트)

CLI는 default-deny + allowlist 정책을 적용한다. 다음 명령만 `ANTE_MEMBER_TOKEN`
없이 실행할 수 있다. 그 외 모든 명령은 토큰이 없으면 자동으로 exit 1로 거부된다.

코드 인용: `_AUTH_EXEMPT_COMMAND_PATHS` 정의는 `src/ante/cli/middleware.py`의 `_AUTH_EXEMPT_COMMAND_PATHS`.
매칭은 leaf 이름이 아니라 전체 커맨드 경로 tuple 기준이다(`ante feed init`처럼
leaf 이름이 우연히 같은 명령은 면제 대상이 아니다).

| 명령 | 경로 tuple | 근거 |
|------|-----------|------|
| `ante --version` | — (옵션, 명령 아님) | `@click.version_option`(`src/ante/cli/main.py`)이 본 root 그룹에서 인증 단계 진입 전에 처리한다. 메타데이터 출력. |
| `ante init` | `("init",)` | 부트스트랩: 시스템 파일 골격, master 계정, test account를 1회 생성한다. 토큰 자체가 아직 발급되지 않은 상태. 재진입 가드(`init` 콜백이 파일·master 계정·테스트 계좌가 모두 있으면 `CliAlreadyInitializedError`로 거부하는 분기, 테스트 `test_state1_all_exist_rejects`)가 이미 init된 시스템에서 명령을 거부한다. |
| `ante member reset-password --recovery-key ...` | `("member", "reset-password")` | 패스워드 분실 복구. recovery key 자체가 인증 수단이다. 서버 측에서 recovery key 해시를 검증한 뒤 새 패스워드를 적용한다. |
| `ante member regenerate-recovery-key (--password-env\|--password-file)` | `("member", "regenerate-recovery-key")` | recovery key 재발급. 현재 패스워드 입력이 인증 수단이다(코드 invariant). |

**후보에서 제거**: `ante login` — CLI는 `ANTE_MEMBER_TOKEN` 환경변수 모델이며 별도
`login` 명령은 spec과 코드 모두에 존재하지 않는다(`grep -rn 'name="login"|@.*group.command.*login' src/ante/cli/` 결과 empty).
allowlist 후보에서 제거한다.

### 게이트-면제 메타 경로 (allowlist와 분리)

다음 경로는 공개 명령 allowlist와 별개로 인증 게이트가 적용되지 않는다. 명령 단위가
아니라 click 프레임워크 레벨에서 결정되므로 본 allowlist 표에 행을 추가할 필요가 없다.
정책 SSOT는 [02-design-decisions.md — 게이트-면제 메타 경로](02-design-decisions.md#default-deny-cli-인증-게이트)다.

| 메타 경로 | 적용 범위 | 사유 |
|----------|----------|------|
| `--help` | `ante --help`, `ante <cmd> --help`, `ante <cmd> <sub> --help` 등 모든 명령 단계 | root `--help`만 root 콜백 진입 전 처리되고, **nested `--help`는 부모 그룹 콜백이 먼저 실행된 뒤** 서브커맨드 단의 도움말이 출력된다(click 동작). 이 때문에 `authenticate_member(ctx)` 및 `AuthenticatedGroup` factory(#1404 적용)는 invocation에 `--help` 플래그가 있거나 `ctx.resilient_parsing == True`인 경우 인증 검사를 skip한다. 도움말은 명령 사용법 그 자체이며 인증 없이도 받을 수 있어야 Agent와 사람이 명령을 학습할 수 있다. 상세 정정 근거는 [02-design-decisions.md — `--help` 처리 시점](02-design-decisions.md#default-deny-cli-인증-게이트) 참조. |
| `--version` | `ante --version` | `@click.version_option`이 root 콜백 진입 전 처리. 메타데이터 출력. |
| resilient parsing | 자동완성 등 click이 `ctx.resilient_parsing=True`로 옵션을 시도 파싱하는 경로 | 부작용 없는 파싱이므로 인증 단계로 진입하지 않는다. `authenticate_member(ctx)`가 `ctx.resilient_parsing`을 확인해 즉시 return(`src/ante/cli/middleware.py`의 `authenticate_member`). |

`--help` / `--version` / resilient parsing은 신규 명령이 추가되어도 자동으로 동일하게
적용된다. 따라서 새 명령의 인증 여부 판단은 본 메타 경로와 무관하게 명령 자체의
의미("인증 없이 실행되어야 하는 부트스트랩/복구인가?")로만 답한다.

새 공개 명령 추가 시 다음 순서를 따른다:

1. 본 allowlist 표에 행 추가 (명령, 경로 tuple, 근거)
2. 코드의 `_AUTH_EXEMPT_COMMAND_PATHS`에 동일 tuple 등록
3. 인증 없이 호출되어도 안전한지 도메인별 invariant(예: `ante init`의 재진입 가드,
   `regenerate-recovery-key`의 현재 패스워드 요구) 검증

## 실행 분류 전수 표

| 분류 | 의미 | `CliCommandContract.execution` 값 |
|------|------|------|
| `offline` | 서버 프로세스와 무관하게 CLI가 직접 서비스/저장소를 생성해 실행한다. 서버 실행 중에도 live 상태를 바꾸지 않는다. | `"offline"` |
| `runtime IPC` | 서버 프로세스의 서비스 인스턴스, EventBus, 인메모리 상태, 외부 연결, 세션 상태가 필요하므로 IPC로 위임한다. | `"runtime_ipc"` |
| `runtime IPC + snapshot fallback` | 서버 실행 중에는 IPC로 live 상태를 조회하고, 서버 정지 중에는 DB에 저장된 persisted snapshot만 조회한다. | `"runtime_ipc"` |
| `runtime IPC + cold-path fallback` | 서버 실행 중에는 IPC로 live 상태를 변경하고, 서버 정지 중에는 정해진 persisted cleanup만 직접 수행한다. | `"runtime_ipc"` |
| `cold-path` | 서버 topology 또는 broker 초기화 입력을 바꾸므로 active Ante runtime이 없는 상태에서만 직접 DB를 수정한다. | `"cold_path"` |
| `external process` | 별도 프로세스 실행, OS signal, 장기 실행 파이프/스케줄러처럼 CLI 프로세스 경계를 넘는 작업이다. | `"long_running"` |
| `bootstrap/maintenance` | 초기화·복구 목적의 인증 면제 또는 서버 정지 fallback 경로다. | `"bootstrap"` |

| 커맨드 | 분류 | 실행 경계 |
|--------|------|-----------|
| `ante system start [--config-dir <path>]` | `external process` | `python -m ante.main` 실행 |
| `ante system stop` | `external process` | PID 기반 SIGTERM |
| `ante system status` | `offline` | canonical DB/PID 상태 조회 |
| `ante system halt` | `runtime IPC` | 서버 AccountService 전역 kill switch (모든 ACTIVE 계좌를 SUSPENDED로 전환). 일부 계좌가 실패하면 나머지를 모두 시도한 뒤 `ACCOUNT_SUSPEND_ALL_FAILED`로 끝난다(종료 코드 1) |
| `ante system clear-halt` | `runtime IPC` | 서버 AccountService 전역 kill switch 해제 (모든 SUSPENDED 계좌를 ACTIVE로 복구; 봇 자동 재시작 아님). 한 계좌가 실패하면 거기서 멈추고 `ACCOUNT_ACTIVATE_ALL_FAILED`로 끝난다(종료 코드 1) |
| `ante account list [--status <status>]` | `offline` | runtime-safe 조회 |
| `ante account info <account_id>` | `offline` | runtime-safe 조회 |
| `ante account credentials <account_id>` | `offline` | 마스킹 조회 |
| `ante account create --broker-type <type> --account-id <id> --name <name> --trading-mode virtual\|live ...` | `cold-path` | 서버 실행 중 차단 |
| `ante account set-credentials <account_id> ...` | `cold-path` | 서버 실행 중 차단 |
| `ante account delete <account_id> --yes` | `cold-path` | 서버 실행 중 차단 |
| `ante account repair-timezone <account_id> <new_timezone>` | `cold-path` | 서버 실행 중 차단 |
| `ante account suspend <account_id> --reason <reason>` | `runtime IPC` | 서버 AccountService + EventBus |
| `ante account activate <account_id>` | `runtime IPC` | 서버 AccountService + EventBus |
| `ante bot list [--account <account_id>]` | `runtime IPC + snapshot fallback` | 서버 BotManager live 조회 우선 |
| `ante bot info <bot_id>` | `runtime IPC + snapshot fallback` | 서버 BotManager live 조회 우선 |
| `ante bot status <bot_id>` | `runtime IPC` | live `BotManager.get_bot()` 조회. read-only. 응답 payload는 `{bot: ...}`(CLI `--format json`에서는 `data.bot`) |
| `ante bot positions <bot_id>` | `runtime IPC + snapshot fallback` | live 포지션 조회 우선 |
| `ante bot signal-key <bot_id>` | `runtime IPC + snapshot fallback` | live signal key 상태 조회 우선 |
| `ante bot create --name <name> --strategy <strategy_id> --id <bot_id> ...` | `runtime IPC` | 서버 BotManager 생성 |
| `ante bot start <bot_id>` | `runtime IPC` | `BotManager.start_bot()` 실행 task 생성. 계좌 프리셋의 필수 인증정보 사전 검증 + audit `bot.start` |
| `ante bot stop <bot_id>` | `runtime IPC` | `BotManager.stop_bot()` 실행 task 중지. audit `bot.stop` |
| `ante bot update <bot_id> ...` | `runtime IPC` | 중지 상태 봇 설정 수정 |
| `ante bot remove <bot_id> --yes` | `runtime IPC + cold-path fallback` | 실행 중이면 서버 BotManager 정리, 정지 중이면 persisted bot cleanup |
| `ante bot logs <bot_id> ...` | `offline` | 봇 로그 조회 |
| `ante bot signal-key <bot_id> --rotate` | `runtime IPC` | 기존 signal channel 무효화 |
| `ante trade list [--bot <bot_id>] [--strategy <strategy_id>] [--account <account_id>] [--from <date>] [--to <date>] [--limit N]` | `offline` | canonical DB 조회 |
| `ante trade info <trade_id>` | `offline` | canonical DB 조회 |
| `ante strategy validate <path>` | `offline` | AST 정적 검증 |
| `ante strategy submit <path>` | `offline` | 검증 + 로드 테스트 + StrategyRegistry 등록 |
| `ante strategy list` | `offline` | StrategyRegistry 조회 |
| `ante strategy info <name>` | `offline` | StrategyRegistry 조회 |
| `ante strategy performance <name> --account-id <account_id>` | `offline` | 성과 DB 집계 (account-scoped, semantic-required) |
| `ante strategy set-status <strategy_id> --status adopted\|archived` | `runtime IPC` | 전략 상태 변경 (보관만 — `adopted`는 거부, 채택은 결재) |
| `ante strategy summary <strategy_id> --period daily\|weekly\|monthly [--account <account_id>]` | `offline` | 전략 전체 거래의 기간별 절대 집계 (기본 모든 계좌, `--account`로 한 계좌, `trades.strategy_id`) |
| `ante treasury status --account <account_id>` | `offline` | persisted treasury 상태 조회 (`--account` 필수) |
| `ante treasury allocate <bot_id> <amount> --account <account_id>` | `runtime IPC` | 서버 TreasuryManager 캐시 갱신 |
| `ante treasury deallocate <bot_id> <amount> --account <account_id>` | `runtime IPC` | 서버 TreasuryManager 캐시 갱신 |
| `ante treasury transactions ...` | `offline` | 자금 거래 내역 조회 |
| `ante treasury budgets [--account <account_id>]` | `offline` | 봇별 예산 조회 |
| `ante treasury set-balance <amount> --account <account_id>` | `runtime IPC` | 계좌 총 잔고 수동 설정 |
| `ante treasury portfolio value/history [--account <account_id>]` | `offline` | 포트폴리오 가치 조회 |
| `ante treasury snapshot --account <account_id> ...` | `offline` | 일별 snapshot 조회 (`--account` 필수) |
| `ante rule list --account <account_id> [--scope global|strategy]` | `offline` | 적용되는 rule 조회 (`--account` 필수) |
| `ante rule info <rule_id> --account <account_id>` | `offline` | 적용되는 rule 조회 (`--account` 필수) |
| `ante rule update <rule_type> --account <account_id> ...` | `runtime IPC` | 계좌별 stored rule 수정 |
| `ante broker status --account <account_id>` | `runtime IPC` | 서버 BrokerAdapter live 상태 (`--account` 필수) |
| `ante broker balance --account <account_id>` | `runtime IPC` | 서버 BrokerAdapter live 조회 (`--account` 필수) |
| `ante broker positions --account <account_id>` | `runtime IPC` | 서버 BrokerAdapter live 조회 (`--account` 필수) |
| `ante broker order-history --account <account_id> [--from <날짜>] [--to <날짜>]` | `runtime IPC` | 서버 BrokerAdapter 주문/체결 이력 live 조회 (`--account` 필수, read-only) |
| `ante broker reconcile --account <account_id> [--fix]` | `runtime IPC` | 서버 PositionReconciler (`--account` 필수). 가상 계좌는 `ACCOUNT_RECONCILE_NOT_APPLICABLE`로 거부 |
| `ante data list/schema/storage/validate/info/delete ...` | `offline` | canonical data root 또는 명시 data path 대상 |
| `ante backtest run <strategy_path> ...` | `external process` | `python -m ante.backtest.runner` subprocess 격리 실행 (D-004) |
| `ante backtest history <strategy_name> [--limit N]` | `offline` | BacktestRunStore 조회 |
| `ante report schema/submit/list/view/performance ...` | `offline` | ReportStore/PerformanceFeedback 직접 호출 |
| `ante feed init/status/config/inject/run ...` | `offline` | canonical data root의 feed 작업 |
| `ante feed start [--data-path <path>]` | `external process` | 장기 실행 feed scheduler |
| `ante config get [key]` | `offline` | static/dynamic config 조회 |
| `ante config set <key> <value>` | `runtime IPC` | 서버 DynamicConfigService + EventBus. enum SSOT가 정의된 키(예 `system.log_level`)에 invalid 값 → `CONFIG_VALIDATION_ERROR` + `--format json` 시 `{status:"error",code,message}` envelope (exit 1, traceback 미노출). 계좌 규칙 key(`accounts.<account_id>.rules`) → `CONFIG_UNSUPPORTED_KEY`(exit 1, 메시지가 `ante rule update`를 안내) |
| `ante config history <key>` | `offline` | dynamic config history 조회 |
| `ante approval request/approve/reject/cancel/reopen ...` | `runtime IPC` | 서버 ApprovalService + Notification/EventBus |
| `ante approval list/info/review ...` | `offline` | approval 저장소 조회 |
| `ante approval audit-types [--status ...]` | `offline` | scope `approval:read`. legacy invalid-type row 식별 (#1472) |
| `ante approval cancel-invalid <id>` | `runtime IPC` | scope `approval:admin`. legacy invalid-type row administrative cleanup (#1472) |
| `ante init ...` | `bootstrap/maintenance` | 인스턴스 파일 + master/test account 생성 |
| `ante member list/info ...` | `offline` | member 조회 |
| `ante member list-invalid-roles` | `offline` | DB 직접 조회 (runtime IPC 우회; `service.initialize` 수반) |
| `ante member register --id <member_id> --type human|agent ...` | `runtime IPC` | 서버 실행 중 member/session/security 상태 변경 |
| `ante member set-emoji/suspend/reactivate/rotate-token ...` | `runtime IPC` | 서버 실행 중 member/session/security 상태 변경 |
| `ante member update-scopes <member_id> --scopes <csv>` | `runtime IPC` | master-only scope 변경 |
| `ante member revoke <member_id> --yes` | `runtime IPC` | 서버 실행 중 member/session/security 상태 변경 |
| `ante member reset-password --recovery-key <key> (--new-password-env <ENV>\|--new-password-file <PATH>)` | `runtime IPC` | 서버 실행 중 member/session/security 상태 변경 |
| `ante member regenerate-recovery-key (--password-env <ENV>\|--password-file <PATH>)` | `runtime IPC` | 서버 실행 중 member/session/security 상태 변경 |
| 동일 member mutation, 서버 정지 상태 | `bootstrap/maintenance` | recovery/비상 운영 fallback |
| `ante instrument list/search/sync/import ...` | `offline` | InstrumentService 및 외부 master data 작업 |
| `ante audit list ...` | `offline` | 감사 로그 조회 |
| `ante signal connect --key <sk_...>` | `external process` | signal key 기반 장기 실행 JSON Lines 채널 |
| `ante update [--check] [--version <version>] [--yes]` | `external process` | pip update + post-update migration |
| `ante notification` | — | public leaf command 없음 |

### `ante system` — 시스템 제어

```bash
ante system start                  # 시스템 시작
ante system stop                   # 시스템 정상 종료
ante system status                 # 시스템 상태 조회
ante system halt                   # 전역 거래 긴급 중지 (모든 ACTIVE 계좌를 SUSPENDED로 전환). 단일 계좌는 `account suspend <account_id>` 사용
ante system clear-halt             # 전역 정지 해제 (모든 SUSPENDED 계좌를 ACTIVE로 복구; 봇 자동 재시작 아님). 단일 계좌는 `account activate <account_id>` 사용
```

`ante system start`는 지금 실행 중인 인터프리터로 `python -m ante.main`을 띄운다. `ante system stop`은 PID 파일에서 읽은 PID에 SIGTERM을 보낸다.

### `ante account` — 계좌 관리

```bash
ante account list [--status active|suspended|deleted]  # 계좌 목록
ante account info <account_id>                # 계좌 상세 정보
ante account create \
  --broker-type <broker_type> \
  --account-id <account_id> \
  --name <name> \
  --trading-mode virtual|live \
  [--credential key=value ...] \
  [--credential-env key=ENV_NAME ...] \
  [--credential-file key=PATH ...] \
  [--broker-config key=value ...] \
  [--format json]                             # 계좌 등록 (cold-path 전용, 서버 정지 필요)
ante account credentials <account_id>         # 인증 정보 조회 (마스킹)
ante account set-credentials <account_id> \
  [--credential key=value ...] \
  [--credential-env key=ENV_NAME ...] \
  [--credential-file key=PATH ...] \
  [--format json]                             # 인증 정보 재설정 (cold-path 전용)
ante account suspend <account_id> --reason <사유>  # 계좌 거래 정지
ante account activate <account_id>            # 계좌 거래 재개
ante account delete <account_id> --yes        # 계좌 삭제 (cold-path 전용, 연결된 봇이 없을 때만)
ante account repair-timezone <account_id> <new_timezone>  # legacy invalid IANA timezone 행 복구 (cold-path 전용)
```

`account create/delete/set-credentials`는 계좌 topology 또는 브로커 초기화 입력을 바꾸므로
서버 실행 중에는 차단된다. 실행 전 active Ante runtime guard를 확인하고,
runtime이 살아 있으면 `ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER`로 종료한다.
1.0 정책상 동일 OS user/home server 기준으로 active runtime은 항상 단일이며,
`account.delete`는 IPC 런타임 커맨드가 아니므로 cold-path CLI에서 직접
`AccountService.delete()`를 호출한다.

#### Broker 책임 경계 — `BROKER_REGISTRY` vs `BrokerPreset`

`account create`의 broker 관련 입력 검증 책임은 두 SSOT로 분리된다.

| 책임 | SSOT | 위치 |
|------|------|------|
| `broker_type` 문자열 → `BrokerAdapter` 클래스 매핑 | `BROKER_REGISTRY` | `src/ante/broker/registry.py` |
| broker별 default 값 + `required_credentials` 목록 | `BrokerPreset` (dataclass) | `src/ante/account/models.py` |

- `--broker-type`의 enum 검증(미등록 broker_type 거부)은 `BROKER_REGISTRY`를 참조한다.
- credential key 검증(`--credential`/`--credential-env`/`--credential-file`로 전달된 key가
  `required_credentials`에 정의되어 있는지)은 `BrokerPreset.required_credentials`를 참조한다.
- 필수 credential 누락은 `ACCOUNT_MISSING_REQUIRED_CREDENTIAL`, 정의되지 않은 key는
  `ACCOUNT_UNKNOWN_CREDENTIAL_KEY`로 실패한다.

`BROKER_REGISTRY`는 broker preset 정보를 보유하지 않으며, broker preset 변경에 영향을 받지 않는다.

#### `--broker-config` 정책 (1.0 범위)

`BrokerPreset`에 `optional_broker_config` 필드를 신설하지 않는다. `--broker-config key=value`는
free-form pass-through로 받아 `Account.broker_config: dict[str, Any]`에 저장한다.
broker별 known optional key 검증은 broker adapter 초기화 시점으로 위임한다.

예: `kis-domestic`의 `is_paper`는 `--broker-config is_paper=true`로 전달한다.

**1.0 silent ignore trade-off**: 1.0에서 broker adapter가 unknown `broker_config` key를
거부하지 않고 silent ignore할 수 있다(예: KIS adapter는 `config.get("is_paper", ...)` 형태로
known key만 읽음). 사용자가 오타나 잘못된 key를 `--broker-config`로 넘겨도 검증되지 않는다.
이는 1.0 의도된 trade-off이며, [02-design-decisions.md — 비대화형 입력 계약](02-design-decisions.md#비대화형-입력-계약-cli-non-interactive-input-contract)에 위험으로 명시한다.
후속 이슈에서 `BrokerPreset.optional_broker_config` 모델과 `UNKNOWN_BROKER_CONFIG_KEY`
검증을 도입한다.

#### `account create` 입력 계약

| 옵션 | 필수/선택 | 설명 |
|------|----------|------|
| `--broker-type <broker_type>` | 필수 | `BROKER_REGISTRY` 등록 값 |
| `--account-id <account_id>` | 필수 | 신규 계좌 식별자 |
| `--name <name>` | 필수 | 표시 이름 |
| `--trading-mode virtual\|live` | 필수 | 거래 모드 |
| `--credential key=value` | 선택 (반복) | credential 직접 값 (테스트/로컬 편의용, 비권장) |
| `--credential-env key=ENV_NAME` | 선택 (반복) | credential 환경변수 참조 (권장) |
| `--credential-file key=PATH` | 선택 (반복) | credential 파일 참조 (권장) |
| `--broker-config key=value` | 선택 (반복) | broker-specific 설정 (free-form pass-through) |
| `--format json` | 선택 | 출력 포맷 |

**계약**:

- `BrokerPreset.required_credentials`를 모두 충족해야 한다. 누락 시
  `ACCOUNT_MISSING_REQUIRED_CREDENTIAL`로 실패한다.
- 정의되지 않은 credential key는 `ACCOUNT_UNKNOWN_CREDENTIAL_KEY`로 실패한다.
- 같은 credential key를 `--credential`/`--credential-env`/`--credential-file` 중 둘 이상
  채널로 중복 제공하면 `ACCOUNT_DUPLICATE_CREDENTIAL_KEY`로 실패한다.
- `--credential-env`이 참조한 환경변수가 설정되지 않으면 `ACCOUNT_CREDENTIAL_ENV_NOT_SET`,
  `--credential-file`이 가리키는 파일이 존재하지 않으면 `ACCOUNT_CREDENTIAL_FILE_NOT_FOUND`로
  실패한다.
- credential 값이 비었거나 공백만이면 채널별 코드로 실패한다(`--credential`:
  `ACCOUNT_MISSING_REQUIRED_CREDENTIAL` / `--credential-env`: `ACCOUNT_CREDENTIAL_ENV_NOT_SET` /
  `--credential-file`: `ACCOUNT_CREDENTIAL_FILE_NOT_FOUND`).
- prompt fallback은 없다. 누락 입력은 즉시 구조화된 에러로 종료한다.

#### `account set-credentials` 입력 계약

```bash
ante account set-credentials <account_id> \
  [--credential key=value ...] \
  [--credential-env key=ENV_NAME ...] \
  [--credential-file key=PATH ...] \
  [--format json]
```

**계약**:

- credential 옵션이 하나도 없으면 prompt하지 않고 `ACCOUNT_MISSING_REQUIRED_CREDENTIAL`로 실패한다.
- "재설정" 의미에 맞춰 대상 account의 `BrokerPreset.required_credentials`를 **모두**
  충족해야 한다(부분 갱신 허용 안 함).
- 그 외 검증 규칙(중복 key, env/file 해석 실패, unknown key)은 `account create`와 동일하다.

#### 위험 명령 — `--yes` 필수

다음 명령은 prompt confirm을 제거하고 `--yes` 없이는 실패한다.

```bash
ante account delete <account_id> --yes
ante bot remove <bot_id> --yes
ante member revoke <member_id> --yes
ante data delete <dataset_id> --yes
```

`--yes` 누락 시 `CLI_CONFIRMATION_REQUIRED`로 실패한다.

`ante update`의 `--check`/`--yes` 의미 분리는 [`ante update`](#ante-update--업데이트) 절을 참조한다.

#### `ante bot create`의 `--account` 생략 정책

```bash
ante bot create --name <name> --strategy <strategy_id> --id <bot_id> [--account <account_id>] ...
```

- active 계좌가 정확히 1개일 때만 `--account` 생략을 허용하고, 그 단일 active 계좌가 자동 선택된다.
- active 계좌가 0개 또는 2개 이상이면 prompt 없이 `BOT_MISSING_REQUIRED_ACCOUNT`로 실패한다.
- prompt 기반 계좌 선택 경로는 제거되었다.

#### `ante member reset-password` 입력 계약

```bash
ante member reset-password \
  --recovery-key <key> \
  (--new-password-env ENV_NAME | --new-password-file PATH)
```

JSON 출력이 필요하면 root 전역 옵션을 사용한다:
`ante --format json member reset-password ...`.

- `--new-password-env` 또는 `--new-password-file` 중 정확히 하나를 사용한다.
- 직접 `--new-password` 값 옵션은 shell history 노출 우려로 본 이슈에서 권장 채널에서 제외한다
  (env/file만 권장 채널로 확정).
- 두 옵션 모두 누락이면 `MEMBER_PASSWORD_ENV_NOT_SET` 또는 `MEMBER_PASSWORD_FILE_NOT_FOUND`
  가 아닌 `CLI_MISSING_REQUIRED_INPUT`(또는 도메인 specialize 코드)으로 실패한다.

#### `ante member regenerate-recovery-key` 입력 계약

```bash
ante member regenerate-recovery-key \
  (--password-env ENV_NAME | --password-file PATH)
```

JSON 출력이 필요하면 root 전역 옵션을 사용한다:
`ante --format json member regenerate-recovery-key ...`.

- `--password-env` 또는 `--password-file` 중 정확히 하나를 사용한다.
- prompt 기반 현재 패스워드 입력은 제거되었다.

### `ante bot` — 봇 관리

```bash
ante bot list [--account <account_id>]  # 봇 목록 (계좌별 필터링)
ante bot create --name <name> --strategy <strategy_id> --id <bot_id> [--account <account_id>] [--interval <초>]
ante bot update <bot_id> [--name <name>] [--strategy <strategy_id>] [--interval 10-3600] [--budget <float>] [--auto-restart|--no-auto-restart] [--max-restart-attempts 1-10] [--restart-cooldown-seconds 10-600] [--step-timeout-seconds 5-120] [--max-signals-per-step 1-200]  # 중지 상태 봇 설정 수정
ante bot start <bot_id>            # 봇 시작
ante bot stop <bot_id>             # 봇 중지
ante bot remove <bot_id> --yes     # 봇 삭제 (--yes 누락 시 CLI_CONFIRMATION_REQUIRED)
ante bot info <bot_id>             # 봇 상세 정보
ante bot status <bot_id>           # 봇 실행 상태 live 조회
ante bot positions <bot_id>        # 봇 현재 포지션
ante bot logs <bot_id> [--limit 1-100] [--offset N] [--from <날짜/시각>] [--to <날짜/시각>]  # 봇 실행 로그 조회
ante bot signal-key <bot_id> [--rotate]  # 외부 시그널 키 조회·갱신
```

`bot create`의 `--account` 생략 시 동작은 [위 절](#ante-bot-create의---account-생략-정책)을 따른다.
`--id`는 필수다 — 봇 ID는 영문·숫자·밑줄·하이픈 3~30자이고, 생략하거나 형식을 어기면 서버가 `VALIDATION_ERROR`로 거부한다(자동 생성하지 않는다, [bot/03-design-decisions.md](../bot/03-design-decisions.md)의 `create_bot`).

`bot create/start/stop`과 `bot signal-key --rotate`는 서버 BotManager의 인메모리
`_bots`, 실행 task, EventBus 구독, signal key 연결 상태를 바꾸므로 런타임 IPC 커맨드다.
`bot remove`는 서버 실행 중에는 IPC로 BotManager에 위임하고, 서버 정지 중에는
cold-path fallback으로 signal key, 전략 스냅샷, Treasury budget, `bots.status`만
정리한다. 서버 실행 중 `bot list/info/positions/signal-key` 조회는 IPC로
서버의 live 상태를 우선 조회한다. 서버가 정지된 상태에서는 DB의 persisted snapshot만
읽을 수 있으며, `bot remove` 외 직접 DB 수정으로 봇 상태를 바꾸는 경로는 허용하지 않는다.

`bot status`는 live-only 조회이며, snapshot
fallback이 없다 — 서버가 정지된 상태에서는 `BotManager`가 부재하므로 `status`는 호출할 수
없고, persisted 봇 메타데이터는 `bot list/info`로 조회한다.

`bot start/stop/status`는 런타임 IPC를 통해 서버 BotManager와 정렬된다.

- `ante bot start <bot_id>`: live
  `BotManager.get_bot(bot_id)`로 존재 확인 후, `account_service.get(bot.config.account_id)`로
  계좌 프리셋의 필수 인증정보 사전 검증. `BotManager.start_bot()` 호출 후 audit action `bot.start`를 기록한다.
  성공 응답 payload는 `{"bot": bot.get_info()}`다(IPC `result`에서는 최상위,
  CLI `--format json`에서는 `data.bot`). cold-path fallback은 없다.
- `ante bot stop <bot_id>`: live
  `BotManager.get_bot(bot_id)` 후 `BotManager.stop_bot()` 호출, audit action `bot.stop`을
  기록한다. 응답 payload는 `{"bot": bot.get_info()}`(위와 같이 CLI JSON에서는
  `data.bot`). cold-path fallback은 없다.
- `ante bot status <bot_id>`: read-only live
  `BotManager.get_bot(bot_id)` 조회. 응답 payload는 `{"bot": info}`(CLI JSON에서는
  `data.bot`)이며 가능한 경우
  `strategy_name`/`strategy_author_name`/`strategy_author_id`/
  `strategy` (`strategy_registry` 보유 시), `budget` (`treasury_manager` 보유 시),
  `positions` (`trade_service` 보유 시)를 보강한다. read-only audit 대상은 아니다.

세 명령 모두 `BotManager.get_bot()`이 `None`을 반환하면
stable error code `BOT_NOT_FOUND` (SSOT: `src/ante/bot/exceptions.py:BOT_NOT_FOUND_CODE`)
로 실패한다. `start`에서 계좌 프리셋의 필수 인증정보 누락은 stable error code
`BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED`로 실패한다. `start`/`stop`에서 `BotError`는
stable error code `BOT_STATE_CONFLICT`로 매핑한다. JSON 모드는
IPC error envelope에서 받은 `code`/`message`를 그대로 보존한다.

`--strategy`는 등록된 `strategy_id`다. 전략 파일 경로를 직접 넘기려면 먼저
`ante strategy submit <path>`로 등록해야 한다.

### `ante trade` — 거래 이력

```bash
ante trade list [--bot <bot_id>] [--strategy <strategy_id>] [--account <account_id>] [--from <날짜>] [--to <날짜>] [--limit N]
ante trade info <trade_id>         # 거래 상세
```

`trade list`의 `--from`/`--to`가 모두 지정되고 시작일(`--from`)이 종료일(`--to`)
이후이면(inverted date range) DB 접근 이전에 `INVALID_DATE_RANGE` 에러 코드와
exit code 1로 거부한다(빈 결과 반환 금지). 한쪽만 지정·둘 다 미지정·동일
날짜는 정상 처리한다.

`--from`/`--to`는 KST 달력 날짜다. `--from`은 시작일 KST `00:00:00`부터, `--to`는
종료일 KST 당일 끝(end-of-day, `23:59:59.999999` 포함)까지를 경계로 조회한다(저장은
UTC 그대로이고, 읽을 때 경계만 KST 하루를 UTC로 바꾼 값이다). 따라서 `--from 2026-06-12
--to 2026-06-12`처럼 같은 날짜를 지정하면 그 날(KST) 발생한 거래가 모두 포함된다.
포함 규칙(시작일의 첫 순간과 종료일의 마지막 순간을 포함)은 `treasury transactions`·`bot logs`·`audit list`의
날짜 필터와 같지만, 그 세 명령의 날짜는 UTC 하루로 해석된다. `treasury snapshot`·`treasury portfolio history`·`broker order-history`의
날짜는 이미 KST다. 출력의 `timestamp`는 저장값(UTC) 표기 그대로다.

대사 보정(`adjustment`) 행을 포함한 모든 거래 행은 `timestamp`를 UTC-aware
ISO 8601 isoformat(`YYYY-MM-DDTHH:MM:SS[.ffffff]+00:00`) 단일 포맷으로 저장하므로
(`trades.timestamp` invariant — [trade/03-05-sqlite-schema.md](../trade/03-05-sqlite-schema.md)),
`--from` 당일 경계에서 보정 행이 누락되지 않는다. 과거 공백 구분 포맷
(`YYYY-MM-DD HH:MM:SS`)으로 저장된 행은 마이그레이션 v005가 isoformat UTC로
정규화한 뒤 동일하게 조회된다(v005 적용 전제).

### `ante strategy` — 전략 관리

```bash
ante strategy validate <path>      # 전략 파일 정적 검증 (AST)
ante strategy submit <path>        # 검증 + 로드 테스트 + 전략 등록
ante strategy list [--status registered|adopted|archived] [--format text|json]  # 등록된 전략 목록
ante strategy info <name>          # 전략 상세 (메타데이터, 파라미터)
ante strategy set-status <strategy_id> --status adopted|archived  # 전략 상태 변경 (adopted는 거부)
ante strategy performance <name> --account-id <account_id>  # 전략 전체 성과 (계좌별, 모든 봇 집계, Agent 피드백용)
ante strategy summary <strategy_id> --period daily|weekly|monthly [--account <account_id>]  # 전략 기간별 성과 집계
```

`strategy submit`은 전략 파일을 `StrategyRegistry`에 등록하고 `strategy_id`를 생성한다.
이후 봇 생성은 이 `strategy_id`를 참조한다.
제출한 내용은 관리 사본으로 고정되며, 제출 뒤 원본 파일의 편집은 등록된 전략에 영향이 없다 — 바꾸려면 새 버전으로
제출한다([strategy/03-10](../strategy/03-10-strategy-registry.md#관리-사본)). 출력의 `filepath`는 제출한 원본 경로다.

`strategy set-status`는 서버가 켜져 있으면 IPC로, 꺼져 있으면 직접 `StrategyRegistry.update_status()`를 부른다.
`--status adopted`는 선택지로 받지만 두 경로 모두 대표 계정의 요청도 `STRATEGY_INVALID_STATUS_TRANSITION`과
exit code 1로 거부한다(전략이 없으면 `STRATEGY_NOT_FOUND`) — 전략의 채택은 리포트의 `strategy_adopt` 결재로만 한다
([strategy/03-10](../strategy/03-10-strategy-registry.md)). `--status archived`는 허용된 전이면 그대로 바꾸고, 허용되지 않은 전이(이미 보관된 전략 등)는 두 경로 모두 `STRATEGY_INVALID_STATUS_TRANSITION`과 exit code 1로 거부한다.

`strategy list`의 `--status` 값이 `StrategyStatus`의 값에 없으면 DB 접근 이전에
`STRATEGY_VALIDATION_ERROR` 에러 코드와 exit code 1로 거부한다.

`strategy info`는 전략의 `get_params()`가 Mapping이 아니거나 `get_risks()`가 리스트·튜플이
아니어도, 그 값이 내장 타입만으로 이루어져 있으면 text 모드는 성공한다. text 모드는 그 값이 비어 있지
않으면 `repr` 한 줄로 내고, JSON 출력은 전과 같다. 사용자 정의 객체(여러 줄을 내는
`__repr__`, 진릿값이 모호한 배열 등)는 이 보장 밖이다. 전략 파일을 로드·인스턴스화하거나 메타를 읽다 실패하면 그 키들을 빼고
성공하며 경고 로그 한 줄을 남긴다(파일이 없으면 로그 없이 뺀다).

`strategy summary`는 전략의 `trades.strategy_id`(거래 시점 전략 귀속 키)로
해당 전략의 **모든 거래**를 집계한다. 같은 전략을 여러 봇·여러 계좌에서
운용해도 (`--account`를 주지 않으면) 전체가 합산되며, 삭제된 봇의 과거 거래도 포함되고, 봇이 이후 다른
전략으로 바뀌어 발생시킨 거래는 오염되지 않는다. 지표는
`realized_pnl`/`trade_count`/`win_rate`의 **기간별 절대(absolute) 집계**다.
`strategy performance`(계좌별 portfolio-relative, `--account-id` semantic-required)는
단일 계좌다. 기간 요약(`report performance`·`strategy summary`)과 거래 목록(`trade list`)은
기본이 모든 계좌이고 `--account`로 한 계좌로 좁힌다. 모든 계좌로 낸 요약은 통화가 섞일 수
있다(다중 통화 운용 시 `realized_pnl`은 통화가 혼합된다). 없는 계좌는 빈 결과이고, 형식이 틀린 계좌 값은
`VALIDATION_ERROR`로 거부한다. `--bot`(`report performance`는 `--bot-id`)과 함께 주면 둘 다 맞는
거래만 센다. `trade list`의 JSON 행은 맨 끝에 `account_id`를 낸다. 응답에는 단일 `bot_id`가
포함되지 않는다(전략 전체 집계라 첫 봇만 가리키는 필드는 의미가 없다).
일별·주별(월요일 시작)·월별 묶음은 KST 달력 날짜 기준이다(`trade/03-04-performance-tracker.md`).

### `ante treasury` — 자금 관리

```bash
ante treasury status --account <account_id>      # 자금 현황 (계좌별 필터링)
ante treasury allocate <bot_id> <금액> --account <account_id>    # 봇에 자금 할당
ante treasury deallocate <bot_id> <금액> --account <account_id>  # 봇 자금 회수
ante treasury set-balance <amount> --account <account_id>        # 계좌 총 잔고 수동 설정
ante treasury budgets [--account <account_id>]                   # 봇별 예산 목록
ante treasury transactions [--account <account_id>] [--type allocate|deallocate|release|fill|bot_stopped_release] [--bot <bot_id>] [--from <날짜>] [--to <날짜>] [--limit 1-100] [--offset N]  # 자금 변동 이력

# 포트폴리오 가치·추이
ante treasury portfolio value [--account <account_id>]                                    # 총 자산 가치
ante treasury portfolio history [--account <account_id>] [--from <날짜>] [--to <날짜>]    # 기간별 자산 추이

# 일별 자산 스냅샷 조회
ante --format json treasury snapshot --account <account_id>                        # 최근 스냅샷
ante --format json treasury snapshot --from <날짜> --to <날짜> --account <account_id>  # 기간별 스냅샷
ante --format json treasury snapshot --date <날짜> --account <account_id>          # 특정일 스냅샷
```

`treasury snapshot`(`--from`/`--to` 중 하나 이상 지정 시)과 `treasury portfolio history`는 빈 쪽을
기본값(snapshot 시작 `2000-01-01`·끝 KST 오늘, history 시작 KST 오늘−30일·끝 KST 오늘)으로
채운 실효 구간의 시작일이 종료일 이후이면(inverted date range), 서비스 호출 이전에
`INVALID_DATE_RANGE` 에러 코드와 exit code 1로 거부한다(빈 결과 반환 금지; snapshot은
`--date`/`--from`/`--to` 배타 검증(`CLI_OPTION_CONFLICT`) 직후). 동일 날짜는 정상 처리한다.

> 스냅샷 스펙: [treasury/08-daily-asset-snapshots.md — 일별 자산 스냅샷](../treasury/08-daily-asset-snapshots.md)

### `ante rule` — 거래 룰 관리

```bash
ante rule list --account <account_id> [--scope global|strategy]  # 적용되는 계좌 룰 + 전략별 룰 목록
ante rule info <rule_id> --account <account_id>           # 룰 상세
ante rule update <rule_type> --account <account_id> [--enabled|--disabled] [--param key=value ...] [--params-json '{...}']  # 룰 설정 수정
```

`rule update`의 `--param`·`--params-json`에 `type`·`id`·`enabled`나 규칙이 읽지 않는 key가
있거나 `priority`가 정수가 아니면 저장하지 않고 거부한다(파라미터 검증 실패와 같은 오류 출구). 생략한 key는
저장된 값을 유지한다(병합 — 지우는 표현은 없고, 저장된 항목이 깨져 있으면 요청의 값으로 다시 쓴다).
같은 key를 `--param`과 `--params-json`에 함께 주면 `--param`의 값이 쓰인다(`--params-json`을 먼저 읽고
`--param`을 그 위에 덮는다). 상세:
[rule-engine/09-rule-management.md](../rule-engine/09-rule-management.md#stored-rules-vs-effective-rules).
`rule update`의 응답에는 저장 전에 버린 저장 항목을 알리는 `dropped_items`(위치와 유형 이름, 없으면 `[]`)가
늘 실린다. 모양: [rule-engine/09-rule-management.md — Static TOML seed](../rule-engine/09-rule-management.md#static-toml-seed).

`rule list`/`rule info` 는 `_create_rule_engine` → `RuleEngine.__init__`
의 `require_account_id` 를 경유하므로 `--account` 가 필수다. invalid
`account_id` ( `None`/빈 문자열/`default`/패턴 위반 )의 **목표
에러코드는 `VALIDATION_ERROR`** 이다(normative target). CLI 콜백
`except` 가 `InvalidAccountIdError` 를 미catch 하고
`AuthenticatedGroup.main` 이 non-Click `AccountError` 변환 경로를
미보유하는 **구조**이므로, 목표 도달 정렬·확정은 **#1635** 담당이다
(어느 표면이 drift 인지는 14-account-id-contract.md 결정표
`정렬 담당 split` 컬럼으로만 함의하며, 본 문서·결정표 어디서도 이
두 표면이 지금 무엇을 내는지는 단정하지 않는다 — 담당 split probe
책임). 목표 코드·정적 등재 상태·담당 split 의 SSOT 는 아래
[account-scoped 표면 참조](#account-scoped-account_id-입력-표면--14-account-id-contract-참조).

### `ante broker` — 증권사 연동

```bash
ante broker status --account <account_id>        # 증권사 연결 상태
ante broker balance --account <account_id>       # 실제 증권사 잔고 조회
ante broker positions --account <account_id>     # 실제 증권사 포지션 조회
ante broker order-history --account <account_id> [--from <날짜>] [--to <날짜>]  # 주문/체결 이력 조회
ante broker reconcile --account <account_id> [--fix]  # 시스템↔증권사 포지션 대사
```

모든 `broker` live 커맨드는 서버가 시작 시 생성한 BrokerAdapter를 통해 실행하는
런타임 IPC 커맨드다. CLI가 별도 adapter를 직접 생성하면 credentials 복호화, 연결
상태, rate limit, circuit breaker, audit 경로가 서버와 분리되므로 허용하지 않는다.
서버가 실행 중이 아닐 때의 직접 연결 폴백은 예외다. 서버가 거부하거나 응답하지
않으면 그 코드로 끝난다. 과거·공개 market data 조회는 `data`/`feed` 계열 커맨드로
다룬다. `broker order`와 `broker stream prices`는 일반 운영 CLI 범위가 아니며, 별도
maintenance/test 스펙 없이는 제공하지 않는다.

#### `broker order-history` — 주문/체결 이력 조회 (read-only)

`--from`/`--to`는 공개 표면 어휘인 ISO `YYYY-MM-DD`로 받는다(`validate_iso_date`
strict zero-padded 검증). 어댑터 경계가 요구하는 압축 `YYYYMMDD`로의 변환은
**어댑터 호출 직전 모든 경로**(런타임 IPC 핸들러 / 서버 정지 시 직접 연결 폴백)가
공유 헬퍼 하나(`ante.core.time.iso_to_kis_date`)를 통과해 수행한다. ISO 문자열이
변환 없이 어댑터에 도달하면 KIS 3개월 경계 판정(문자열 사전순 비교)이 조용히
어긋나므로, 변환 지점은 단일 chokepoint로 고정한다. 두 옵션 모두 생략 가능하며
생략 시 어댑터 기본 구간(최근 7일)을 따른다.

빈 쪽을 기본 구간(시작 KST 오늘−7일·끝 KST 오늘, `ante.core.time.default_order_history_range`)으로
채운 실효 구간의 시작일이 종료일 이후이면(inverted date range) 서비스/IPC 호출 이전에
`INVALID_DATE_RANGE` 에러 코드와 exit code 1로 거부한다(빈 결과 반환 금지). 채운 쪽의 메시지
라벨은 `기본 조회 시작일`·`기본 조회 종료일`이다. 둘 다 미지정·동일 날짜는 정상 처리한다. 채운
값은 이 검사에만 쓰고 어댑터에는 사용자가 준 값(미지정은 `None`)을 그대로 넘긴다. 두 값을 다
준 경우는 `audit list`/`trade list`/`report performance`와 같은 계약이지만, 그 셋은 한쪽 미지정을
열린 구간으로 두고 기본값을 채우지 않는다. 검사와 어댑터가 시계를 따로 읽으므로 KST 자정을
사이에 두면 둘의 「오늘」이 하루 어긋날 수 있다(조회 전용 known-limitation).

폴백 경계는 형제 명령과 같다. `IPC_SERVER_NOT_RUNNING`에서만 직접 연결로 내려가고,
`IPC_TIMEOUT`과 서버 error envelope은 폴백 없이 원본 코드/메시지로 노출한다.

출력은 BrokerAdapter가 정규화한 8키다: `order_id` / `symbol` / `side` /
`quantity` / `filled_quantity` / `price` / `status` / `timestamp`. 응답 payload는
항상 `{"orders": [...]}`(IPC `result`에서는 최상위, CLI `--format json`에서는
`data.orders`)이며, 빈 결과도 `{"orders": []}`로 통일한다.

다음은 어댑터 계약에서 비롯한 **알려진 한계**이며 본 명령이 해소하지 않는다.
CLI `--help`와 사람용 출력 헤더로 노출해 오독만 줄인다.

- 취소된 주문이 `status="pending"`으로 보인다. 조회 구분이 전체(`CCLD_DVSN="00"`)라
  취소·미체결 행이 함께 오는데 상태는 체결수량 기준 2값으로만 접힌다.
- 정정/취소 구분과 원주문 번호가 소실되어 정정 행을 원주문과 구별할 수 없다.
- 주문 시각이 소실된다. `timestamp`는 영업일(일자)까지다.
- `price`는 체결단가와 주문단가를 한 칸에 혼합한다(어느 쪽인지 표시 없음).
- `timestamp` 어휘가 어댑터마다 다르다(KIS는 `YYYYMMDD`, 그 외는 ISO).
- `broker_type`이 `test`인 계좌의 어댑터는 `--from`/`--to`를 무시한다.
- KIS 3개월 경계를 가로지르는 구간은 split 조회 없이 시작일 기준 단일 쿼리로
  처리되어 결과가 불완전할 수 있다(bounded known-limitation —
  [08-kis-domestic-adapter.md](../broker-adapter/08-kis-domestic-adapter.md#inquire-daily-ccld-tr-id-매핑-2349)).

### account-scoped `account_id` 입력 표면 — 14-account-id-contract 참조

account-scoped CLI 명령의 invalid `account_id`( `None`/빈 문자열/`default`/
패턴 위반 ) 거부 **에러코드 SSOT**(`InvalidAccountIdError.code =
"VALIDATION_ERROR"` 재사용 고정)와, `ante` CLI 명령 트리(`src/ante/cli/commands/`)에서 `account_id`를
입력받는 모든 Click 표면(positional `@click.argument("account_id")` +
`--account`/`--account-id` option)의 **전수 inventory·#1623 split 분류**는
다음 단일 SSOT가 보유한다(표 본체는 14-account-id-contract.md에만 둔다):

> [docs/specs/account/14-account-id-contract.md — invalid account_id 에러코드 SSOT (목표)](../account/14-account-id-contract.md#invalid-account_id-에러코드-ssot-목표--16231633)
> / [account-scoped CLI inventory 결정표](../account/14-account-id-contract.md#account-scoped-cli-inventory-결정표-ssot--16231633)

#1623 split A(#1634)/B(#1635)/C(#1636) 및 follow-up은 위 결정표를 참조하며,
본 03-commands 표의 account-scoped 행과 충돌하면 14-account-id-contract.md를
우선한다.

### `ante data` — 데이터 관리

모든 data 커맨드는 `@require_auth`를 적용해 인증을 요구한다. scope 경계는
명령의 동작이 read-only인지 mutating인지에 따라 다르다:

- read 전용(`list` / `info` / `schema` / `storage`, 그리고 `--fix` 없는
  `validate`)은 `@require_scope("data:read")` 만 요구한다.
- mutating 명령은 write 권한을 추가로 요구한다. `delete` 는
  `@require_scope("data:write")`. `validate --fix` 는 손상 파일을
  `.corrupted` 로 격리(rename)하는 mutating 경로이므로, 순수 검증의
  `@require_scope("data:read")` 데코레이터에 더해 명령 본문에서
  `enforce_scope(ctx, "data:write")` 로 write 권한을 조건부 검증한다(어떤
  파일 mutation보다 먼저 발화).

scope vocabulary(`src/ante/member/scopes.py` SSOT)는 flat frozenset으로
계층이 없다 — `data:write` 가 `data:read` 를 함의하지 않는다. 따라서
`validate --fix` 는 `data:read` 와 `data:write` 를 **모두** 보유한 토큰만
실행할 수 있다(검증 read + 격리 write). Human(master/admin) 멤버는 scope
제한 없이 모든 data 명령을 통과한다.

`--data-path`를 생략하면 Config resolver가 정규화한 `data.path`를 사용한다.
명시적 `--data-path`는 해당 커맨드의 작업 대상만 바꾸며 인스턴스 경계를 바꾸지 않는다.

```bash
ante data list [--symbol <종목>] [--timeframe <주기>] [--type ohlcv|fundamental] [--offset N] [--limit N] [--data-path <경로>] [--db-path <경로>] [--format text|json]  # 보유 데이터셋 목록 (종목명 병기, InstrumentService 연동) (scope: data:read)
ante data info <dataset_id> [--data-path <경로>] [--format text|json]  # 데이터셋 상세 조회 (scope: data:read)
ante data schema [--data-path <경로>]                             # OHLCV 데이터 스키마 조회 (scope: data:read)
ante data storage [--data-path <경로>]                            # 저장 용량 현황 (MB 단위, timeframe별) (scope: data:read)
ante data validate [--symbol <종목>] [--timeframe <주기>] [--fix] [--data-path <경로>]  # Parquet 파일 무결성 검증 (scope: data:read, --fix 시 data:write 추가)
ante data delete <dataset_id> [--type ohlcv|fundamental] --yes [--data-path <경로>] [--format text|json]  # 데이터셋 삭제 (위험 명령, --yes 필수) (scope: data:write)
```

### `ante backtest` — 백테스트

`--data-path`를 생략하면 canonical data root(`data.path`)에서 Parquet 데이터를 읽는다.

```bash
ante backtest run <strategy_path> --start <날짜> --end <날짜> [--symbols <종목,...>] [--balance <초기자금>] [--timeframe <주기>] [--exchange <거래소>] [--data-path <경로>] [--db-path <경로>]  # subprocess 격리 실행(D-004), 진행률 스트리밍 없음 (--exchange 기본 KRX)
ante backtest history <strategy_name> [--limit N] [--db-path <경로>]  # 전략별 백테스트 실행 이력
```

### `ante report` — 리포트

```bash
ante report schema                 # 리포트 제출 스키마 조회 (Agent용)
ante report submit <json_path> [--run <run_id>] [--db-path <경로>]  # 리포트 제출
ante report list [--status <상태>] [--limit N] [--offset N] [--db-path <경로>]  # 리포트 목록 조회
ante report view <report_id> [--db-path <경로>]        # 리포트 상세 조회
ante report performance [--period daily|monthly] [--bot-id <봇ID>] [--account <계좌ID>] [--start <날짜>] [--end <날짜>] [--year <연도>]  # 기간별 성과 집계
```

`report performance`의 기간 옵션은 `--period`별로 배타적이다. `--start`/`--end`는
`--period daily` 전용, `--year`는 `--period monthly` 전용이며 (`--period` 기본값은
`daily`), period와 맞지 않는 옵션을 함께 지정하면 DB 접근 이전에
`CLI_OPTION_CONFLICT` 에러 코드와 exit code 1로 거부한다(빈 집계 반환 금지).

추가로 `--period daily`에서 `--start`/`--end`가 모두 지정되고 시작일(`--start`)이
종료일(`--end`) 이후이면(inverted date range), 위 period-exclusive 검증 직후·DB
접근 이전에 `INVALID_DATE_RANGE` 에러 코드와 exit code 1로 거부한다(빈 집계 반환
금지). 검증 순서는 period-exclusive(`CLI_OPTION_CONFLICT`)가 먼저이므로
`--period monthly --start ... --end ...`는 여전히 `CLI_OPTION_CONFLICT`로
거부되며 `INVALID_DATE_RANGE`에 도달하지 않는다.

또한 `--year`는 `--period monthly` 전용의 양수(>0) calendar year다.
`--period monthly --year`에 `0` 또는 음수가 지정되면, 위 period-exclusive
검증 직후·DB 접근 이전에 `REPORT_VALIDATION_ERROR` 에러 코드와 exit code 1로
거부한다(빈 집계 반환 금지). 상한·미래연도는 검증하지 않는다(양수 여부만 검증).
검증 순서는 period-exclusive(`CLI_OPTION_CONFLICT`)가 먼저이므로
`--period daily --year 0`/`--year -1`은 여전히 `CLI_OPTION_CONFLICT`로 거부되며
(`--year`는 monthly 전용) `REPORT_VALIDATION_ERROR`에 도달하지 않는다.

`--start`/`--end`와 일별 `date`, `--year`와 월별 `year`/`month`는 KST 달력 기준이다
(`trade/03-04-performance-tracker.md`).

### `ante feed` — 데이터 피드 (DataFeed)

CLI 정의는 `src/ante/cli/commands/feed.py`에 있으며 `ante.cli.main`에서 서브커맨드로 등록된다.
모든 feed 커맨드는 `@require_auth`와 `@require_scope` 데코레이터로 인증/권한 검증을 수행한다.

```bash
ante feed init [data_path]               # 운영 디렉토리 초기화, 기본 config 생성. 생략 시 data.path 사용 (scope: data:write)
ante feed status [--data-path <경로>]     # 수집 상태 조회 (scope: data:read)
ante feed config set <KEY> <VALUE> [--data-path <경로>]       # API 키를 .feed/.env에 저장 (scope: data:write)
ante feed config list [--data-path <경로>]                    # 등록된 설정값 목록 (마스킹 표시) (scope: data:read)
ante feed config check [--data-path <경로>]                   # API 키 존재 여부 확인 (scope: data:read)
ante feed inject <path> --symbol <종목> [--timeframe <주기>] [--source <소스>] [--data-path <경로>]  # CSV 파일에서 데이터 주입 (scope: data:write)
ante feed run backfill [--since <날짜>] [--data-path <경로>]  # 과거 데이터 1회 수집 (scope: data:write)
ante feed run daily [--date <날짜>] [--data-path <경로>]      # 어제(또는 지정일) 데이터 1회 수집 (scope: data:write)
ante feed start [--data-path <경로>]                          # 내장 스케줄러로 backfill/daily 자동 실행하는 상주 프로세스 (scope: data:write)
```

`feed run backfill --since`와 `[schedule].backfill_since`(config TOML)는 모두
strict `YYYY-MM-DD`(zero-padded gregorian) 형식만 허용한다. basic ISO
(`20260510`)·ISO week date(`2026-W19-1`)·non-zero-padded(`2026-1-1`) 등
변형은 `CLI_INVALID_DATE` exit code 1로 거부한다. strict parse 통과 이후
effective 시작일이 오늘(`today`, KST)보다 미래이면 backfill 수집/체크포인트
접근 이전에 `INVALID_DATE_RANGE` 에러 코드와 exit code 1로 거부한다(체크포인트
resume·수집 진입 없이 단일 `{status:"error", code, message}` envelope만 출력).
`feed start` 상주 스케줄러도 동일한 두 코드 관측 시 "Backfill 완료" 메시지를
출력하지 않고 명시 오류를 echo/log한다. 기존 비날짜 `config_errors`(API 키
누락, lock 경합, rate-limit 등)의 CLI 출력·exit code·scheduler 완료 표시는
이 코드에 매핑되지 않으며 현행 동작을 유지한다.

> 상세: [data-feed/README.md](../data-feed/README.md)

### `ante config` — 설정 관리

```bash
ante config get [key]              # 설정 조회 (키 생략 시 전체 목록)
ante config set <key> <value>      # 동적 설정 변경
ante config history <key>          # 설정 변경 이력 조회
```

`config set`이 거부되면 다른 명령의 오류와 같이 `--format json`에서는 CLI error envelope을, text에서는 오류 줄(있으면 상세 줄)을 내며 traceback을 출력하지 않는다.

### `ante approval` — 승인 요청 관리

```bash
ante approval request --type <type> --title <title> [--body <text>] [--params <json>] [--reference-id <id>] [--expires-in 72h]  # 승인 요청 생성
ante approval list [--status <상태>] [--type <유형>] [--db-path <경로>] [--format text|json]  # 승인 요청 목록
ante approval info <approval_id> [--db-path <경로>] [--format text|json]  # 승인 요청 상세
ante approval review <approval_id> --result pass|warn|fail [--detail <text>] [--db-path <경로>] [--format text|json]  # 승인 요청 리뷰
ante approval cancel <approval_id>          # 승인 요청 취소
ante approval approve <approval_id>         # 승인 요청 승인
ante approval reject <approval_id>          # 승인 요청 거부
ante approval reopen <approval_id> [--body <text>] [--params <json>]  # 거절된 요청 재상신 (params/body 수정 가능)
ante approval audit-types [--status <상태>] [--db-path <경로>] [--format text|json]  # legacy invalid-type row 식별 (#1472, scope approval:read)
ante approval cancel-invalid <approval_id>    # legacy invalid-type row administrative cleanup (#1472, scope approval:admin)
```

### `ante init` — 시스템 초기 설정

설치 후 최초 1회 실행하는 **비대화형** 설정 커맨드. 인증 면제.
파일시스템 골격(`system.toml`·`secrets.env`·빈 DB·data/run/logs 디렉토리) 생성 + master 계정 + 가상 탐색용 테스트 계좌를 1회 생성한다.

```bash
ante init [--member-id owner] [--name Owner] [--dir <경로>]
```

**플래그:**

| 플래그 | 기본값 | 설명 |
|--------|--------|------|
| `--member-id` | `owner` | master 멤버 ID |
| `--name` | `Owner` | master 표시 이름 |
| `--dir` | `~/.config/ante/` | 설정 디렉토리 경로 |

**생성 산출물:**

인스턴스 파일/디렉토리와 DB 레코드 2개를 생성한다.

- 파일: `<dir>/system.toml`, `<dir>/secrets.env` (placeholder 주석), `<dir>/db/ante.db` (스키마 적용)
- 디렉토리: `<dir>/data/`, `<dir>/run/`, `<dir>/logs/`
- DB 레코드: master member 1개, default test account (`broker_type="test"`) 1개

`system.toml`에는 `system.log_level`·`system.timezone`과 `config_dir` 기준 상대 경로 `db.path = "db/ante.db"`,
`runtime.pid_path = "run/ante.pid"`, `runtime.socket_path = "run/ante.sock"`를 기록한다.
`data.path`·`logging.directory`는 기록하지 않는다 — 기본값(`data`·`logs`)이 `config_dir` 기준으로 풀린다.
디렉토리 `<dir>/data/`·`<dir>/run/`·`<dir>/logs/`는 설정을 읽지 않고 이 고정 이름으로 만들며, 이미 있는 디렉토리와 그 안의 파일·권한은 그대로 둔다.

1.0 정책상 `config_dir`은 데이터/설정 프로필 경계이며, 단일 active runtime
정책 하에서 동시 namespace로 사용하지 않는다.

**내부 실행 순서**: 1. 디렉토리 생성 → 2. master bootstrap → 3. test account 생성

**출력:**

패스워드·토큰·recovery key를 **자동 생성**하여 1회만 출력한다. 사용자는 입력하지 않는다.

**멱등성 (I4 — 파일 + master 레코드 기반 재진입):**

- 3개 파일 + master row + test account row가 **모두 존재**하면 거부 (`"init이 이미 완료된 상태입니다"`, exit code 1)
- 그 외 경로에서는 **누락된 것만** 생성. 즉:
  - 파일 누락 → 누락 파일 재생성
  - `data/`, `run/`, `logs/` 디렉토리 누락 → 거부되지 않은 실행에서 없는 디렉토리를 만든다 (디렉토리 누락만으로는 거부가 풀리지 않는다)
  - master row 없음 → master bootstrap 실행 (비밀값 즉시 출력하여 후속 단계 실패 시에도 복구 가능)
  - test account row 없음 → test account 생성

**옵셔널 도메인 입력 (Telegram / KIS 실계좌 / DataFeed):**

`ante init`은 이들을 다루지 않는다. 필요 시 다음 명령을 사용한다:

- KIS 실계좌: 서버 정지 상태에서 `ante account create --broker-type kis-domestic --account-id <id> --name <name> --trading-mode live` 등 [비대화형 시그니처](#ante-account--계좌-관리)로 실행
- Telegram: `<dir>/secrets.env` 직접 편집 (`TELEGRAM_BOT_TOKEN=`, `TELEGRAM_CHAT_ID=`)
- DataFeed API 키: `ante feed config set ANTE_DATAGOKR_API_KEY <key>` / `ANTE_DART_API_KEY`
  ([비대화형 입력 계약의 명시적 예외](02-design-decisions.md#비대화형-입력-계약-cli-non-interactive-input-contract))

**비범위:**

- stdin prompt: 없음 ([비대화형 입력 계약](02-design-decisions.md#비대화형-입력-계약-cli-non-interactive-input-contract))
- 시드 데이터 주입: 지원하지 않음 (PR #609 이후 관련 인프라 제거됨)

### `ante member` — 멤버(에이전트) 관리

> master 계정 생성은 `ante init`에 통합되었다. 별도 `ante member bootstrap` 명령은 제거됨(재설계 2026-04).

권한 모델 SSOT는 [02-design-decisions.md — Member admin mutation 권한 모델](02-design-decisions.md#인증-미들웨어)와
[../member/02-design-decisions.md — Member admin mutation 권한 모델](../member/02-design-decisions.md#권한-범위-scope)이다.
member admin mutation은 1.0 계약에서 **master-only**이며, agent token으로 호출하면
service layer `MemberService._assert_master`에서 거부되어 exit 1로 종료한다.
`member:admin` scope는 vocabulary에 정의되어 있으나 reserved (1.0 미사용)다.

```bash
ante member register --id <member_id> --type human|agent [--org <org>] [--name <name>] [--scopes <csv>]  # 멤버 등록 (master-only)
ante member list [--type human|agent] [--org <org>] [--status active|suspended|revoked]  # 멤버 목록 (scope: member:read)
ante member info <member_id>                            # 멤버 상세 (scope: member:read)
ante member list-invalid-roles [--format json]          # MemberRole enum 외 role 을 가진 legacy row 식별 (운영 cleanup; runbook 07 참조)
ante member suspend <member_id>                         # 멤버 일시 정지 (master-only)
ante member reactivate <member_id>                      # 멤버 재활성화 (master-only)
ante member revoke <member_id> --yes                    # 멤버 권한 영구 해제 (master-only, --yes 누락 시 CLI_CONFIRMATION_REQUIRED)
ante member rotate-token <member_id>                    # 인증 토큰 갱신 (master-only)
ante member set-emoji <member_id> <emoji>               # 멤버 이모지 설정 (master-only)
ante member update-scopes <member_id> --scopes <comma-separated scopes>  # 멤버 권한 범위 변경 (master-only)
ante member reset-password --recovery-key <key> (--new-password-env ENV_NAME | --new-password-file PATH)  # 비밀번호 초기화 (공개 명령 allowlist — recovery key가 인증 수단)
ante member regenerate-recovery-key (--password-env ENV_NAME | --password-file PATH)  # 복구 키 재발급 (공개 명령 allowlist — 현재 패스워드가 인증 수단)
```

> #1542 (결정 SSOT) 기준의 CLI 표면 가드 master-only 정렬은 #1543 완료
> (`require_master`가 `src/ante/cli/middleware.py`에 정의되고 member admin
> mutation CLI에 적용).

`member list/info`와 `member list-invalid-roles`는 오프라인 조회가 가능하다. 단,
`member list-invalid-roles`는 `MemberService.initialize()`로 schema migration DDL을
수반하므로 "read-only"가 아니다(runtime IPC는 우회한다). 그 외 member 상태·토큰·
패스워드·복구키 변경 커맨드는 서버 실행 중 IPC로 서버에 위임한다. 서버는
MemberService 실행 후 필요한 세션 무효화, 토큰 무효화, 감사 로그, member/security
알림을 같은 런타임 경로에서 처리한다. 같은 `config_dir`의 서버가 정지된 상태에서는
bootstrap/recovery 및 비상 revoke를 위해 직접 MemberService를 생성하는
maintenance fallback을 허용한다.

`member list-invalid-roles`는 `MemberRole` enum SSOT(`master`/`admin`/`default`)에
없는 `role` 값을 가진 legacy row를 두 카테고리(`actionable` / `legacy_revoked`)로
분리해 보여준다. 운영자는 `actionable` row를 `ante member revoke <member_id> --yes`로
cleanup한다. `token_hash`는 모든 출력 모드에서 표시되지 않으며, 토큰 존재 여부는
`has_token: bool`로만 노출된다. 자세한 절차는
[runbook 07](../../runbooks/archive/07-member-invalid-role-cleanup.md)에 정의되어 있다.

### `ante instrument` — 종목 관리

```bash
ante instrument list [--exchange <거래소>] [--type <유형>] [--listed-only] [--db-path <경로>]  # 종목 목록
ante instrument sync [--exchange <거래소>]                  # 공개 종목 마스터 파일로 종목 마스터 동기화
ante instrument search <query> [--limit N] [--listed-only] [--db-path <경로>]  # 종목 검색
ante instrument import <filepath> [--dry-run] [--db-path <경로>]  # CSV/JSON 종목 데이터 주입
```

> canonical exchange 계약 SSOT: [core.md `## Canonical Exchange Vocabulary`](../core/core.md#canonical-exchange-vocabulary).
> instrument는 canonical-only(`*` 거부) 주 신규 입력 표면이다. `list`/`sync`/`import`의
> non-canonical `--exchange` / import payload는 `INSTRUMENT_INVALID_EXCHANGE` 코드 + non-zero exit
> + 구조화 error payload로 거부된다 (#1577 완료). 거부 코드는 `INSTRUMENT_INVALID_EXCHANGE`다.

### `ante notification` — 알림 관리

`notification_history` 테이블 제거 후 public leaf command는 없다. 텔레그램 채팅방 자체가
발송 이력을 담당한다.

### `ante audit` — 감사 로그 조회

```bash
ante audit list [--member <member_id>] [--action <prefix>] [--from-date <날짜>] [--to-date <날짜>] [--limit N] [--offset N]
```

`audit list`의 `--from-date`/`--to-date`가 모두 지정되고 시작 날짜
(`--from-date`)가 종료 날짜(`--to-date`) 이후이면(inverted date range) DB 접근
이전에 `INVALID_DATE_RANGE` 에러 코드와 exit code 1로 거부한다(빈 결과 반환
금지). 한쪽만 지정·둘 다 미지정·동일 날짜는 정상 처리한다.

### `ante signal` — 외부 시그널 채널

```bash
ante signal connect --key <sk_...>   # 양방향 JSON Lines 시그널 채널 수립
```

### `ante update` — 업데이트

```bash
ante update [--check] [--version <version>] [--yes]
```

**옵션 의미 분리** (비대화형 입력 계약):

| 옵션 | 의미 | 누락/충돌 시 |
|------|------|--------------|
| `--check` | PyPI 버전 조회만 수행 (dry-run, 확인 불필요) | 단독 사용 가능 |
| `--yes` (`-y`) | 확인 우회 — `--check`이 아닌 모든 실제 업데이트 실행에 필수 | 미사용 + `--check` 미사용 → `CLI_CONFIRMATION_REQUIRED` |

- `--check`은 단순 조회이므로 `--yes` 영향 없음. `--check`과 `--yes`를 동시에 사용해도
  `--check`이 우선한다(충돌 정책: `--check` 우선).
- 게이트 평가 우선순위는 **`--check` → `--yes` confirmation(`CLI_CONFIRMATION_REQUIRED`) →
  server-running(`UPDATE_SERVER_RUNNING`) → 실제 update** 순서다. 즉 실제 update 호출은
  server 상태·side-effect 검사 이전에 `--yes` 누락을 먼저 거부한다(상세 normative 규칙은
  `02-design-decisions.md` "위험 명령 확인 방식" 참조).
- `--yes`를 준 실제 update 호출도 서버가 실행 중으로 판정되면 `UPDATE_SERVER_RUNNING`으로 거부한다.
  서버를 멈추거나 다시 띄우지 않는다 — 정지·재시작은 운영자가 서비스 관리자로 한다.
- 실제 업데이트는 지금 실행 중인 인터프리터의 `pip install --upgrade`로 패키지를 올린 뒤 업데이트 후 마이그레이션을 돈다.
- 마이그레이션이 실패하면 패키지를 이전 버전으로 되돌리기를 시도한다. 서버가 실행 중이거나
  실행 여부를 확인할 수 없으면 DB 백업을 복원하지 않고 `UPDATE_ROLLBACK_FAILED`로 끝난다.
  텍스트 출력에는 수동 복구 안내가 함께 나온다.
- 업데이트 명령이 백업 전에 DB 경로에 아무것도 없음(심볼릭 링크 포함)을 확인했으면 롤백은 백업에서
  복원하지 않고, 마이그레이션이 만든 DB 파일과 `-wal`·`-shm`을 지운다. 패키지를 되돌리고 지우기도
  성공하면 `UPDATE_MIGRATION_FAILED`, 아니면 `UPDATE_ROLLBACK_FAILED`로 끝난다. 서버가 실행 중이거나
  실행 여부를 확인할 수 없으면 지우지 않는다.
- 업데이트 명령이 DB를 백업하지 않았고 DB 경로에 아무것도 없음도 확인하지 못했으면(끊어진 심볼릭 링크 등)
  롤백은 DB를 복원하지도 지우지도 않고 — 같은 이름의 백업 파일이 남아 있어도 — `UPDATE_ROLLBACK_FAILED`로
  끝난다. 텍스트 출력의 수동 복구 안내는 DB 복사·삭제 줄 대신 DB를 복원하지 않았다는 한 줄을 낸다.
- prompt 기반 확인 경로(`click.confirm`)는 제거되었다. 모든 확인은 옵션으로 명시한다.
