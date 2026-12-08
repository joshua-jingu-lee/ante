# Config 모듈 세부 설계 - 설계 결정

> 인덱스: [README.md](README.md) | 호환 문서: [config.md](config.md)

# 설계 결정

### 계층별 역할

#### 1. 정적 설정 — TOML 파일 (`<config_dir>/system.toml`)

시스템 인프라 수준의 설정으로, 변경 시 재시작 필요.

```toml
[system]
log_level = "INFO"
timezone = "Asia/Seoul"

[db]
path = "db/ante.db"
event_log_retention_days = 30

[data]
path = "data"

[runtime]
pid_path = "run/ante.pid"
socket_path = "run/ante.sock"

[logging]
directory = "logs"

[parquet]
compression = "snappy"

# [broker] 섹션의 계좌성 값은 Account 모델로 이관됨.
# broker.type → Account.broker_type
# broker.commission_rate → Account.buy_commission_rate
# broker.commission_rate + broker.sell_tax_rate → Account.sell_commission_rate
# broker.kis.* 또는 secrets.env의 KIS_* → Account.credentials JSON으로 암호화 저장.
# 상세 mapping은 docs/specs/account/08-config-migration.md를 따른다.
# 아래는 Account와 무관한 브로커 인프라 설정만 유지.
[broker]
base_url = "https://openapi.koreainvestment.com:9443"  # 실전
paper_base_url = "https://openapivts.koreainvestment.com:29443"  # 모의투자

[notification]
default_channel = "telegram"

[eventbus]
history_size = 1000  # 인메모리 링버퍼 크기
```

**근거**:
- Ante는 Python 3.13 표준 라이브러리 `tomllib`로 TOML을 파싱한다 — 외부 의존성 없음
- 사람이 읽기/편집 용이 (JSON보다 코멘트 지원, YAML보다 파싱 안정적)
- FreqTrade의 JSON 방식은 코멘트 불가, NautilusTrader의 YAML은 보안 이슈(arbitrary code execution) 가능

#### 2. 비밀값 — `.env` 파일 (`<config_dir>/secrets.env`)

API 키, 토큰 등 민감 정보. gitignore 대상.

```env
# 한국투자증권 API — legacy migration input 예시
# 이관 후에는 Account.credentials JSON으로 암호화 저장한다.
KIS_DEFAULT_APP_KEY=xxxxxxxx
KIS_DEFAULT_APP_SECRET=xxxxxxxx
KIS_DEFAULT_ACCOUNT_NO=12345678-01

# 복수 계좌 예시
KIS_PAPER01_APP_KEY=yyyyyyyy
KIS_PAPER01_APP_SECRET=yyyyyyyy
KIS_PAPER01_ACCOUNT_NO=50012345-01

# 텔레그램 알림
TELEGRAM_BOT_TOKEN=123456:ABC-DEF
TELEGRAM_CHAT_ID=987654321
```

**로딩 우선순위**: 환경변수 > `.env` 파일 > 기본값

**근거**:
- 비밀값을 설정 파일과 분리하여 git 커밋 시 노출 방지
- 환경변수 우선으로 systemd 배포 시 유연한 오버라이드
- 자체 구현한 경량 `.env` 파서 사용 (`KEY=VALUE` 형식, `#` 코멘트, 따옴표 제거 지원) — 외부 의존성 없음

#### 3. 동적 설정 — SQLite (`dynamic_config` 테이블)

런타임 변경이 필요한 설정. CLI/IPC로 CRUD, 변경 시 EventBus 알림.

테이블 정의: [`dynamic_config`](../../architecture/generated/db-schema.md#dynamic_config) (코드의 DDL에서 생성된다).

- `dynamic_config.value`: JSON 직렬화
- `dynamic_config.category`: 분류 (예: 'rule', 'fund', 'notification')

**저장 대상**:

*계좌별 룰 (RuleEngine이 런타임 재로드)*:

| 키 | 카테고리 | 설명 | 예시 값 |
|----|---------|------|--------|
| `accounts.{account_id}.rules` | rule | 계좌별 리스크 룰 리스트. 런타임 룰 변경의 SSOT | `[{"type":"daily_loss_limit","enabled":true,"max_daily_loss_percent":0.03}]` |

계좌별 룰은 per-rule key로 나누지 않는다. `ante rule update <rule_type> --account <account_id>`는
해당 rule만 수정하더라도 `accounts.{account_id}.rules` 리스트 전체를 갱신하고,
`ConfigChangedEvent(category="rule", key="accounts.{account_id}.rules")`를 발행한다.
정적 TOML의 `accounts.{account_id}.rules`는 초기 seed/fallback으로만 사용한다.
`ante config set`(IPC `config.set`)은 `accounts.<account_id>.rules` 형태의 key를 category와 무관하게
`CONFIG_UNSUPPORTED_KEY`로 거부하고 `ante rule update`를 안내한다. 계좌별 룰은 `rule update`로만 쓴다.
`accounts.<account_id>.strategy_rules` 형태의 key도 category와 무관하게 `CONFIG_UNSUPPORTED_KEY`로 거부한다.
전략별 룰은 `rule_change` 결재로만 쓴다.
다른 key의 `config set` 동작은 바뀌지 않는다.

*전략별 룰 (RuleEngine이 참조)*:

| 키 | 카테고리 | 설명 | 예시 값 |
|----|---------|------|--------|
| `accounts.{account_id}.strategy_rules` | strategy_rule | 그 계좌의 전략별 룰(전략 ID → 룰 리스트의 사전). 승인된 `rule_change` 결재가 쓰고, 서버 기동 때와 변경 때 그 계좌의 RuleEngine이 읽는다. 봇 정지·재시작과 무관하게 남는다([rule-engine 09](../rule-engine/09-rule-management.md#전략별-룰)) | `{"momentum_v1.0.0":[{"type":"position_size","enabled":true,"max_position_percent":0.1}]}` |

정적 TOML의 `rules.strategy.*`와 옛 `rules.strategy.{strategy_id}` 동적 설정 행은 서버가 읽지 않는다.

*자금 관리 (Treasury가 참조)*:

| 키 | 카테고리 | 설명 | 예시 값 |
|----|---------|------|--------|
| `treasury.bot_{id}.allocation` | treasury | 봇별 자금 할당 한도. 봇이 사용 가능한 최대 자금 | `5000000` |

*알림 (NotificationAdapter가 참조)*:

| 키 | 카테고리 | 설명 | 예시 값 |
|----|---------|------|--------|
| `notification.telegram_enabled` | notification | 텔레그램 알림 발송 활성화 여부. `false`이면 CRITICAL 외 알림을 발송하지 않음 | `"true"` |
| `notification.min_level` | notification | 최소 발송 레벨. 허용 값: `critical`, `error`, `warning`, `info` | `"info"` |
| `notification.quiet_hours` | notification | `HH:MM-HH:MM` 형식의 알림 무음 시간대. 이 시간에는 CRITICAL 외 알림을 발송하지 않음. 시각은 호스트의 시간대와 무관하게 한국 시간(KST)으로 판정하고, 막힌 알림은 나중에 보내지 않음 | `"23:00-07:00"` |

`notification.enabled`는 사용하지 않는다. 1.0의 알림 채널은 Telegram 단일 채널이므로
런타임 토글 키는 `notification.telegram_enabled`로 고정한다.
`notification.telegram_level`, `notification.fill_alert`, `notification.on_fill`,
`notification.daily_report` 같은 세부 알림 정책 키는 1.0 계약에 포함하지 않는다.
채널 토글, 최소 레벨, 무음 시간대만 표준 설정으로 둔다.
`notification.quiet_hours`는 값이 없거나 빈 문자열이면 비활성화된다. 잘못된 형식도
무음 시간대 비활성으로 처리하고, 알림 서비스는 경고 로그만 남긴다.
NotificationService는 시작 시 세 키를 읽고, 이후
`ConfigChangedEvent(key="notification.telegram_enabled")`와
`ConfigChangedEvent(key="notification.min_level")`,
`ConfigChangedEvent(key="notification.quiet_hours")`를 구독하여 재시작 없이 반영한다.
CRITICAL 알림은 `telegram_enabled=false`, `min_level`, `quiet_hours`를 모두 우회한다.

> **참고 — 킬 스위치(Trading State)**는 `dynamic_config`와 별도 `system_state`
> 테이블에 포함하지 않는다. 거래 가능 상태의 SSOT는 Account 모듈의
> `Account.status`이며, 값은 `ACTIVE` / `SUSPENDED` / `DELETED`다.
> `ante system halt`는 모든 ACTIVE 계좌를 SUSPENDED로 전환하는 편의 명령이고,
> `ante system clear-halt`는 모든 SUSPENDED 계좌를 ACTIVE로 복구한다 (계좌 상태만 복구하며 봇을 자동 재시작하지 않는다).
> 상태 변경 이벤트는 `TradingStateChangedEvent`가 아니라
> `AccountSuspendedEvent` / `AccountActivatedEvent`를 사용한다.

### 동적 설정 변경 알림 흐름

```
WebAPI -> DynamicConfigService.update(key, value)
  -> SQLite UPDATE
  -> EventBus.publish(ConfigChangedEvent(key=..., old=..., new=...))
  -> 해당 모듈 핸들러가 설정 갱신
```

**근거**:
- 재시작 없이 즉시 반영 — 운영 중 룰 변경, 자금 재배분 등에 필수
- SQLite에 저장하므로 재시작 후에도 유지
- EventBus 알림으로 모듈이 능동적으로 반영 (폴링 불필요)

### 1.0 단일 active runtime 정책

Ante 1.0은 동일 OS user/home server 기준으로 **단일 active runtime server만**
공식 지원한다. `config_dir`은 데이터/설정 프로필 경계이지 동시 namespace가 아니다.
즉, 서로 다른 `config_dir`을 사용해도 같은 호스트에서 두 개의 Ante runtime을
동시에 실행하는 구성은 1.0의 보증 범위 밖이다.

이 정책은 cold-path CLI 명령(`ante account create/delete/set-credentials`)의
차단 기준에 직접 영향을 준다. CLI는 "active Ante runtime guard"로 서버 실행
여부를 판정하며, runtime이 살아 있으면 `ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER`로
종료한다. 같은 OS user에서 다중 runtime이 필요하다면 별도 인스턴스 분리/스케줄링은
1.x 후속 결정 사항으로 분리한다.

`runtime.pid_path` / `runtime.socket_path` 도입에 따라 legacy cwd-relative
`db/ante.pid` 경로의 read-fallback은 두지 않는다 (#1157). canonical PID 파일이
부재하면 server는 "running" 판정을 받지 않으며, 기존 환경에서 업그레이드는
`ante system stop` 후 PR을 적용하는 흐름을 표준 시나리오로 한다. 서버가 끝날 때의
정리는 canonical PID 파일의 값이 자기 PID일 때만 canonical을 지우고 legacy 파일이
잔존하면 함께 best-effort로 unlink한다. 값이 다르거나 읽을 수 없으면 둘 다 지우지 않는다.
`ante system stop`이 PID가 죽은 것을 확인한 뒤 하는 정리는 canonical과 legacy를 함께 지운다.

서버 프로세스는 설정 검증(`Config.validate()`)을 아래의 실행 잠금보다 먼저 하며, 검증이 실패하면 잠금 파일·시작 표식·
PID 파일을 만들지 않고 소켓에 접속하지 않은 채 `ConfigError`(종료 코드 1)로 끝난다(다른 서버가 잠금을 쥐고 있어도 같다).
서버 프로세스는 시작 표식·PID 파일을 쓰고 DB를 열기 전에, PID 파일 이름에 `.lock`을 붙인
파일(기본 `run/ante.pid.lock`)에 배타 OS 파일 잠금을 걸고 끝날 때까지 쥔다. 다른 프로세스가
그 잠금을 쥐고 있으면 「시스템이 이미 실행 중입니다」를 로그에 남기고 종료 코드 1로 끝나며,
시작 표식·PID 파일·소켓을 건드리지 않는다. 잠금을 잡은 직후 소켓 경로에 접속해 보고, 접속이
성공하거나 1초 안에 끝나지 않으면 같은 문구·종료 코드 1로 끝난다(잠금이 없는 이전 버전의
서버와 겹칠 때). 잠금 파일을 만들거나 잠그지 못해도 기동하지 않고 종료 코드 1로 끝난다.
잠금 파일 경로의 마지막 구성 요소가 링크이면 따라가지 않고 같은 실패로 끝나며 링크 너머에 파일을
만들지 않는다(상위 디렉터리의 링크는 따라간다, 하드 링크는 막지 않는다).
시작 표식·PID 파일 경로의 마지막 구성 요소가 링크이면 따라가지 않고 쓰지 않으며 같은 실패(종료 코드 1)로
끝난다. 링크 너머에 쓰거나 파일을 만들지 않는다(상위 디렉터리의 링크는 따라간다, 하드 링크는 막지 않는다).
이 거부는 실행 잠금을 잡은 뒤에 일어나며, 끝날 때 잠금은 풀린다. 거부된 시작 표식의 링크는 지우지 않는다.
PID 파일이 링크로 거부되면 끝날 때의 정리는 위의 규칙(값이 자기 PID일 때만 지운다)을 따른다.
잠금 파일은 지우지 않는다. 이 잠금이 막는 것은 같은 PID 파일 경로를 쓰는 둘째 기동이다.
`deploy/ante.service`는 그대로이며, 거부된 서비스는 `RestartSec`마다 다시 시도하다가 앞선
서버가 끝나면 이어받는다.

### Ante instance/path contract

Ante 인스턴스의 루트는 `config_dir`이다. `system.toml`이 있는 디렉토리와
`config_dir`은 같은 경계이며, 서버 프로세스·CLI·IPC·migration은
같은 `config_dir`을 공유할 때 같은 Ante 인스턴스를 바라본다.

**경로 해석 규칙**:

1. `system.toml` 안의 상대 경로는 모두 `config_dir` 기준으로 해석한다.
2. 호출 시점의 CWD는 인스턴스 경계나 정적 설정 경로의 기준이 아니다.
3. `ante init`은 `db.path`·`runtime.pid_path`·`runtime.socket_path`만 상대 경로로 기록하고 `data.path`·`logging.directory`는 기록하지 않는다 — 기록하지 않은 키는 기본값이 `config_dir` 기준으로 풀린다. resolver가 절대 경로로 정규화한다.
4. 명시적 CLI override(`--db-path`, `--data-path`)는 해당 커맨드의 작업 대상만 바꾸며, 인스턴스 인증 DB나 서버 프로세스 경계를 바꾸지 않는다. 인스턴스를 바꾸려면 `--config-dir` 또는 `ANTE_CONFIG_DIR`을 사용한다.

**Canonical resource table**:

| 리소스 | 설정 키/위치 | 기본값 | 정규화 결과 |
|---|---|---|---|
| Instance root | `config_dir` | `~/.config/ante/` | `config_dir` 자체 |
| 정적 설정 | `<config_dir>/system.toml` | — | `<config_dir>/system.toml` |
| 비밀값 | `<config_dir>/secrets.env` | — | `<config_dir>/secrets.env` |
| Canonical DB | `db.path` | `db/ante.db` | `<config_dir>/db/ante.db` |
| Data root | `data.path` | `data` | `<config_dir>/data` |
| PID file | `runtime.pid_path` | `run/ante.pid` | `<config_dir>/run/ante.pid` |
| IPC socket | `runtime.socket_path` | `run/ante.sock` | `<config_dir>/run/ante.sock` |
| System logs | `logging.directory` | `logs` | `<config_dir>/logs` |
| Strategy dir | `strategy.dir` | `strategies` | `<config_dir>/strategies` |
| DataFeed workspace | derived from `data.path` | `.feed/` | `<config_dir>/data/.feed/` |

`db.path`는 서버 DB, CLI 인증 DB, CLI 작업 DB의 기본값, migration DB, EventHistoryStore,
AuditLogger가 공유하는 canonical DB이다. 예외적으로 다른 DB를 볼 수 있는 명령은
`--db-path` 같은 명시적 작업 DB override 계약을 가져야 한다.

`data.path`는 ParquetStore와 DataFeed가 공유하는 canonical data root이다.
과거 `parquet.base_path`는 읽지 않는다 — `data.path`로 이관되지 않으며 경고도 없다.
`validate()`가 타입만 검사한다.

서버는 데이터 루트·전략 디렉터리·로그 디렉터리를 `Config.data_root()`·`strategy_dir()`·`log_dir()`로
얻는다. 세 접근자는 `resolve_path()`와 같은 규칙으로 위 표의 키를 푼다(절대 경로면 그 경로).
`ante data`·`ante feed`·`ante backtest`의 데이터 루트, `ante update`가 마이그레이션에 넘기는 데이터 루트,
`ante bot remove`의 서버 없는 경로가 정리하는 전략 디렉터리도 같은 값이다. 전략 디렉터리에는 봇의 실행
스냅샷(`.running/`)만 쓰인다. 실행 중인 전략이 읽을 수 있는 파일의 범위(`strategy/file_access.py`의
`STRATEGIES_ROOT`)는 이 키를 따르지 않고 서버의 작업 디렉터리 기준 `strategies`이므로, 작업 디렉터리가
`config_dir`과 다르면 두 디렉터리가 갈린다.

서버는 기동 때 로그를 설정한 직후, 데이터 루트를 만들기 전에 한 번 옛 자리를 본다. `data.path`의 값(기본값
포함)이 상대 경로이고, 작업 디렉터리 기준의 옛 자리와 `data_root()`가 다른 경로이며, 옛 자리가 항목이 하나
이상 있는 디렉터리이고, `data_root()`가 없거나 빈 디렉터리일 때만 WARNING 한 줄에 두 경로와
`[data] path`에 옛 자리의 절대 경로를 적는 방법을 남긴다. 판정 중의 파일 시스템 오류는 건너뛰고, 경고는
기동을 막지 않는다. 새 자리에 항목이 하나라도 생기면 다음 기동부터 경고가 뜨지 않는다.

### Config 클래스

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|----------|--------|------|
| `load` (classmethod) | config_dir: Path \| None | Config | 설정 파일 로드 및 인스턴스 생성. config_dir이 None이면 `resolve_config_dir()`로 자동 탐색 |
| `get` | key: str, default: Any | Any | 정적 설정 조회. 점(.) 구분자로 중첩 접근 |
| `resolve_path` | key: str, default: str \| None = None | Path | path-like 정적 설정을 `config_dir` 기준의 절대 경로로 정규화 |
| `data_root` · `strategy_dir` · `log_dir` | — | Path | `data.path`·`strategy.dir`·`logging.directory`를 `resolve_path`로 푼 값 (기본 `data`·`strategies`·`logs`) |
| `secret` | key: str | str | 비밀값 조회. 환경변수 우선, 없으면 .env. 미존재 시 ConfigError |
| `validate` | — | None | 경로·주기 설정의 타입·값 검증 (Fail-fast) |

### resolve_config_dir()

설정 디렉토리를 탐색하는 유틸리티 함수.

| 파라미터 | 타입 | 설명 |
|----------|------|------|
| `override` | `Path \| None` | 명시적 지정 시 우선 사용 |

**탐색 우선순위**: override 인자 > `ANTE_CONFIG_DIR` 환경변수 > `~/.config/ante/` > `./config/`

**설계 포인트**:

1. **정적 설정은 점(.) 구분자로 중첩 접근** — `config.get("db.path")` → TOML의 `[db]` 섹션 내 `path` 키. path-like 설정을 사용할 때는 raw 문자열을 직접 조합하지 않고 `resolve_path()` 계열 resolver를 거친다.
2. **비밀값은 별도 메서드 (`secret()`)** — 호출부에서 비밀값임을 명시적으로 표현, 로깅 시 실수 방지, 미존재 시 즉시 예외
3. **동적 설정은 Config 클래스에 포함하지 않음** — `DynamicConfigService`가 별도로 CRUD + EventBus 알림 담당

구현: `src/ante/config/config.py` 참조

### DynamicConfigService

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|----------|--------|------|
| `initialize` | — | None | 스키마 생성 |
| `get` | key: str, default: Any = None | Any | 동적 설정 값 조회 (JSON 역직렬화). default가 None이고 키 미존재 시 ConfigError |
| `read` | key: str | StoredValue | 저장값을 세 갈래로 조회: 행 없음 `absent`, 값 `value`(`value` 필드에 값), JSON으로 해석할 수 없거나 비유한 수가 든 값 `unreadable`. 조회 자체의 오류는 그대로 낸다 |
| `set` | key: str, value: Any, category: str, changed_by: str = "system" | None | 동적 설정 값 변경 + ConfigChangedEvent 발행. changed_by로 변경 주체 기록 |
| `delete` | key: str | bool | 동적 설정 삭제. 삭제 성공 시 True, 미존재 시 False |
| `get_all` | — | list[dict[str, Any]] | 모든 동적 설정 조회 (key, value, category, updated_at) |
| `get_by_category` | category: str | dict[str, Any] | 카테고리별 모든 설정 조회 |
| `register_default` | key: str, value: Any, category: str | None | 기본 설정값 등록. 해당 키가 이미 존재하면 무시 |
| `exists` | key: str | bool | 설정 존재 여부 확인 |
| `get_history` | key: str, limit: int = 50 | list[dict[str, Any]] | 설정 변경 이력 조회 |
| `cleanup_history` | retention_days: int = 90 | int | 오래된 변경 이력 정리. 삭제된 건수 반환 |

구현: `src/ante/config/dynamic.py` 참조

### 설정 유효성 검증

**접근 방식**: 로드 시점에 검증 (Fail-fast)

`Config.validate()`는 시스템 시작 시 호출되며, 경로 설정 `db.path`·`data.path`·`runtime.pid_path`·`runtime.socket_path`·`parquet.base_path`의 값이 문자열이 아니면 `Invalid type for <키>: expected str`로 보고한다. 키가 없으면 기본값을 쓰므로 오류가 아니다(`ante init`이 만드는 `system.toml`에는 `[data]`가 없다). `runtime.pid_path`가 빈 문자열이면 `Invalid value for runtime.pid_path: expected non-empty str`로 보고한다(빈 값은 설정 디렉터리 자체로 풀려 실행 잠금 파일이 설정 디렉터리 바깥에 생기기 때문이다). 그 밖의 경로 설정의 빈 문자열과 경로의 존재·종류·쓰기 권한은 검사하지 않는다. 검증 실패 시 모든 에러를 수집하여 `ConfigError`로 일괄 보고한다.

`treasury.sync_interval_seconds`가 불리언이 아닌 유한한 양수(정수·실수)가 아니면 같은 `ConfigError`로 시작을 멈춘다. 키가 없으면 기본값 `300`이다.

`readiness.self_healing_interval_seconds`·`readiness.self_healing_backoff_base_seconds`·`readiness.self_healing_backoff_max_seconds`도 같은 규칙이다. 키가 없으면 기본값 `60`·`5`·`60`이다. `readiness.self_healing_max_attempts_per_burst`는 불리언이 아닌 양의 정수가 아니면 같은 `ConfigError`로 시작을 멈춘다. 키가 없으면 기본값 `5`다.

`reconcile.interval_seconds`는 대사가 켜져 있을 때만 같은 규칙으로 검사한다. `[reconcile]`이 표가 아니면 빈 표로 보고, `reconcile.enabled`는 값의 참거짓으로 판정하며 키가 없으면 켜짐이다(문자열 `"false"`도 켜짐). 키가 없으면 기본값 `1800`이다.

**근거**:
- 시작 시 검증으로 런타임 에러 방지
- Pydantic Settings 도입은 현재 불필요 (설정 항목이 적고, 의존성 추가 대비 이점 부족)
- 향후 설정 항목이 크게 늘어나면 Pydantic 전환 검토

### 기본값 전략

| 키 | 기본값 |
|----|--------|
| `system.log_level` | `"INFO"` |
| `system.timezone` | `"Asia/Seoul"` |
| `db.path` | `"db/ante.db"` |
| `db.event_log_retention_days` | `30` |
| `data.path` | `"data"` |
| `runtime.pid_path` | `"run/ante.pid"` |
| `runtime.socket_path` | `"run/ante.sock"` |
| `logging.directory` | `"logs"` |
| `parquet.compression` | `"snappy"` |
| `eventbus.history_size` | `1000` |
| `member.token_ttl_days` | `90` |
| `instrument.default_exchange` | `"KRX"` |
| `instrument.cache_ttl_seconds` | `3600` |
| `broker.commission_rate` | legacy source. Account `buy_commission_rate` 및 `sell_commission_rate` 산정에 사용 |
| `broker.sell_tax_rate` | legacy source. Account `sell_commission_rate` 산정에 합산 |
| `broker.retry.max_retries_order` | `3` |
| `broker.retry.max_retries_query` | `2` |
| `broker.retry.max_retries_auth` | `2` |
| `broker.retry.backoff_base_seconds` | `1.0` |
| `broker.circuit_breaker.failure_threshold` | `5` |
| `broker.circuit_breaker.recovery_timeout` | `60` |
| `broker.timeout.order` | `10` |
| `broker.timeout.query` | `5` |
| `broker.timeout.auth` | `10` |
| `treasury.sync_interval_seconds` | `300` |
| `readiness.self_healing_interval_seconds` | `60` |
| `readiness.self_healing_backoff_base_seconds` | `5` |
| `readiness.self_healing_backoff_max_seconds` | `60` |
| `readiness.self_healing_max_attempts_per_burst` | `5` |
| `notification.telegram_enabled` | `"true"` |
| `notification.min_level` | `"info"` |

- TOML에 없는 항목은 기본값에서 가져옴
- 우선순위: TOML > DEFAULTS
- `system.toml`이 아예 없어도 기본값으로 시스템 시작 가능 (비밀값 제외)
- `notification.quiet_hours`는 기본값을 시드하지 않는다. 키가 없거나 값이 비어 있으면 무음 시간대 비활성으로 해석한다.

구현: `src/ante/config/defaults.py` 참조

## §3 환경변수 (logging 관련)

| 환경변수 | 값 | 용도 | 기본값 |
|---|---|---|---|
| `ANTE_ENV` | `production` / `staging` / `test` | JSONL 로그 레코드의 `env` 필드로 주입되어 환경 식별 | `production` |
| `ANTE_LOG_JSONL` | `1` / 미설정 | JSONL 파일 핸들러 활성화 게이트. 미설정 시 stdout 평문 핸들러만 동작 | 미설정 |

Ante는 위 두 값을 프로세스 환경 변수에서만 읽고 `secrets.env`(§2)에서 찾지 않는다.

**세부 스펙**: [docs/specs/logging/](../logging/) (JSON 스키마, 핸들러 구성, 회전 정책, Fingerprint 규칙 등)
