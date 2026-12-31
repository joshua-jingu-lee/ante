# Core 모듈 세부 설계

> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/core/` 를 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) 모듈 구성

## 개요

Core 모듈은 **모든 모듈이 공유하는 기반 인프라**를 제공한다.
시스템 전체에서 단일 인스턴스로 공유되며, 개별 도메인 모듈은 Core가 제공하는 계약에 따라 협력한다.

**주요 기능**:
- **Database**: SQLite WAL 모드 비동기 래퍼 — writer/reader 분리로 동시 읽기/쓰기 지원

> 시스템 로그(JSONL·Fingerprint 등)는 별도 모듈 스펙 [logging/README.md](../logging/README.md)에서 관리한다.

## Database 인터페이스

### 생성자

정의: `ante.core.database.Database` (코드가 정본이다).

`db_path`는 Config 스펙의 Ante instance/path contract에 따라 정규화된
canonical DB 경로이다. 기본값은 `<config_dir>/db/ante.db`이며, CWD 기준
`db/ante.db`를 Core에서 직접 조합하지 않는다.

### 퍼블릭 메서드

공개 메서드: `src/ante/core/database.py`의 `Database`(시그니처와 설명은 소스의 독스트링이 정본이다).

### SQLite PRAGMA 설정

연결 초기화의 PRAGMA: `src/ante/core/database.py`의 `Database._init_conn`(소스가 정본이다). 읽기 전용 연결은 `journal_mode`·`synchronous`를 설정하지 않는다(`Database._open_ro_conn`).

### 설계 근거

1. **Writer/Reader 분리**: 쓰기 작업은 writer 연결, 읽기 작업은 reader 연결을 사용하여 WAL 모드의 동시성 이점을 활용
2. **aiosqlite 래핑**: asyncio 기반 시스템에서 DB I/O가 이벤트 루프를 차단하지 않도록 비동기 래퍼 사용
3. **자동 커밋**: `execute()` 호출 시 자동 커밋으로 트랜잭션 관리 단순화

### 동시성·트랜잭션 invariant (#2365)

단일 writer 연결을 여러 asyncio 태스크가 공유한다(예: 체결 폴 태스크의 자동커밋
쓰기와 outbox publisher 태스크의 `Treasury` 정산 트랜잭션). `execute*()`의 implicit
BEGIN과 commit 사이 await 경계에서 태스크가 전환되면 트랜잭션 상태가 어긋나
정합성이 깨진다. Database는 다음 invariant로 이를 차단한다:

1. **writer 직렬화**: writer 쓰기 API(`execute`/`execute_fetch_one`/
   `execute_fetch_all`/`execute_script`)와 `transaction()`은 내부 `asyncio.Lock`으로
   **태스크 간 직렬화**된다. 한 태스크의 implicit BEGIN↔commit 사이에 다른 태스크가
   끼어들어 같은 connection에서 `BEGIN`을 실행하는 race(`cannot start a transaction
   within a transaction`)를 제거한다.
2. **트랜잭션 합류는 소유 태스크 한정**: `transaction()`은 진입한 태스크를 트랜잭션
   소유 태스크로 등록한다. **소유 태스크의** `execute*()`만 commit을 skip하고 같은
   트랜잭션에 합류한다. 다른 태스크의 writer 쓰기는 lock에서 대기해 독립 커밋되며,
   소유 태스크의 트랜잭션에 합류하지 않는다(rollback 시 무관한 쓰기 소실 방지).
3. **중첩 트랜잭션 금지**: 같은 태스크가 `transaction()`에 재진입하면 `RuntimeError`
   (`중첩 트랜잭션은 지원하지 않습니다`). 재진입 검사는 lock 획득 **전**에 수행한다
   (자기 자신이 보유한 lock 재획득 deadlock 방지). savepoint는 범위 밖이다.
4. **트랜잭션 블록 안 child task / `asyncio.gather` DB write 금지**: `transaction()`
   블록 안에서 별도 태스크(`asyncio.create_task`/`asyncio.gather`)로 DB write를 시작하고
   그 완료를 블록 안에서 await하면, child는 소유 태스크가 아니라 lock 대기에 빠지고
   owner는 child를 기다려 **교착**한다. 트랜잭션 본문의 모든 DB write는 소유 태스크가
   직접 순차 await로 수행한다.
5. **`execute_script`는 트랜잭션 밖 schema/lifecycle 전용**: `transaction()` 소유
   태스크가 부르면 `RuntimeError`다.
6. **cancellation-safety**: `transaction()` COMMIT/자동커밋 commit이 cancel돼도
   cleanup ROLLBACK을 무조건 시도해 implicit 트랜잭션 잔존을 막는다(다음 lock holder의
   `BEGIN` 보호). cleanup ROLLBACK은 `except` 진입 직후 suspension 없이 곧바로
   `await conn.execute("ROLLBACK")`에 도달한다 — asyncio cancellation은 suspension
   point에서만 전달되고 aiosqlite는 첫 suspension 이전 동기 구간에서 SQL을 worker
   FIFO에 enqueue하므로, ROLLBACK은 enqueue가 보장되고 worker FIFO 직렬성에 의해
   다음 SQL보다 먼저 settle된다. `asyncio.shield`는 사용하지 않는다.
   커밋을 맡기기 전에 취소된 쓰기는 하나도 남지 않고, 그 취소가 같은 연결의 다음
   쓰기를 실패시키지 않는다. 행을 돌려받는 쓰기는 실행, 행 받기, 커서 닫기를 DB
   스레드의 일 하나로 끝낸다. `ROLLBACK`은 열린 문장을 닫지 않기 때문이다.
   `execute_script`는 문장마다 커밋하므로 이 문장의 대상이 아니다.
   - **bounded known-limitation**: COMMIT을 기다리는 동안의 취소는 커밋됐는지를 호출자가
     알 수 없다. 그래서 메모리와 DB를 함께 바꾸는 예약과 예약의 해제와 가상 체결의
     반영과 정산은 `run_to_end`로 돌아 취소가 그 끝의 뒤에 든다(트랜잭션 안에서는 부르지
     않는다). 그 밖의 쓰기에는 이 모호성이 남는다.
7. **읽기는 최신 커밋을 본다**: reader 연결을 쓰는 `fetch_one`·`fetch_all`의 보장이다.
   커밋이 끝난 뒤 시작한 읽기는 겹치거나 취소되거나 실패한 다른 읽기와 무관하게 그
   커밋을 본다. 진행 중인 트랜잭션의 변경은 보지 못한다. `immutable=1` 연결은 예외다.

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조

## Canonical Exchange Vocabulary

> 이 절은 Ante 전역에서 `exchange`가 의미하는 **canonical vocabulary와 적용 범위의 계약 SSOT**다.
> 결정 배경·근거·소비자 영향은 ADR [D-016](../../decisions/D-016-canonical-exchange-vocabulary.md)에 정리되어 있으며,
> 본 절이 normative 계약 본문이다. ADR은 본 절을 링크하고 계약 본문을 중복 기재하지 않는다.

`exchange`는 instrument / account / data / strategy / backtest가 공유하는 식별 차원이다.
1.0 시점에 각 표면이 서로 다른 허용값 집합과 검증 동작을 갖고 있어 SSOT가 부재했고, 본 절이
그 단일 계약을 확정한다. **런타임 enforcement·코드 동작 변경은 본 절의 범위가 아니다**(후속 이슈
#1576/#1577(완료)/#1578/#1579로 위임). 본 절은 "무엇이 canonical이고 어느 경계에서 어떻게 거부되어야
하는지"의 계약만 정의한다.

### Canonical set

```
CanonicalExchange = {KRX, NYSE, NASDAQ, AMEX, TEST, US}
```

- canonical exchange 값은 **대문자 고정 집합**이다. 위 값이 신규 입력 검증 vocabulary 전체다.
- 대소문자 정규화·별칭(alias)·사용자 정의 exchange set은 1.0 비목표다. 입력은 위 리터럴과
  정확히 일치해야 한다.
- 코드 레벨 SSOT(상수 단일화)는 #1576의 범위다. 본 절은 값 집합 자체의 계약만 고정한다.

### Wildcard 정책

- `*`는 **실제 exchange가 아니다.** `StrategyMeta.exchange` 전용 wildcard로, "OHLCV만 있으면
  어떤 시장에서도 동작하는 범용 전략"을 의미한다.
- `*`가 허용되는 표면은 **`StrategyMeta.exchange` 단 하나**다.
- account / instrument / DataStore write·append·경로 해석(신규 경로 생성) / backtest
  `--exchange` override 등 다른 모든 신규 입력·경로 식별 경계에서 `*`는 거부된다(실제
  거래소 식별자·경로가 아니므로). 기존 경로 read 호환은 `*` 거부가 아니라 "Legacy
  out-of-vocabulary 호환 정책"이 규율한다(`*`는 저장된 legacy 경로가 될 수 없으므로
  read에 신규 입력 검증을 적용하지 않는다).

### Canonical-known vs 1.0 runtime/account-supported

canonical-known(=검증 vocabulary)과 1.0 시점 account preset이 실제 제공하는 exchange는 다르다.

| exchange | canonical-known | 1.0 account preset 제공 | 비고 |
|----------|-----------------|-------------------------|------|
| `KRX` | O | O | `kis-domestic` preset (`docs/specs/account/03-data-model.md`의 `BROKER_PRESETS` `kis-domestic` 항목, `exchange="KRX"`) |
| `TEST` | O | O | `test`, `mock` preset (`docs/specs/account/03-data-model.md`의 `BROKER_PRESETS` `test`, `mock` 항목, `exchange="TEST"`) |
| `NYSE` | O | X | canonical-known이나 1.0 account preset 미제공 |
| `NASDAQ` | O | X | canonical-known이나 1.0 account preset 미제공 |
| `AMEX` | O | X | canonical-known이나 1.0 account preset 미제공 |
| `US` | O | O | 미국 시장 전체를 이르는 값. `kis-overseas` preset(가상 모드만) |

canonical-known은 신규 입력이 거부되지 않아야 하는 vocabulary이고, account preset 제공 여부는
"1.0에서 실제 계좌를 만들 수 있는가"와 별개 차원이다. `NYSE/NASDAQ/AMEX`는 canonical vocabulary
이지만 account preset은 `KRX`,`TEST`,`US`만 제공한다. 전략과 계좌의 `exchange`는 글자까지 같아야 하므로
`NYSE`와 `NASDAQ`과 `AMEX`를 적은 전략은 `US` 계좌에 붙지 않는다.

이 둘은 **별개의 두 축**이다:
- **축 A — exchange-vocabulary 유효성**: 신규 입력 값이 어휘(`{KRX, NYSE, NASDAQ, AMEX, TEST, US}`)
  안인지로 판정한다. 어휘의 값은 어떤 표면에서도 "invalid exchange"로 거부되지 않는다.
  오직 non-canonical(예: `SAMPLE_INVALID_EXCHANGE`)만 invalid-exchange 거부 대상이다.
- **축 B — 1.0 운영/preset 가용성**: account preset은 `KRX`,`TEST`,`US`만 제공한다. 실제 시장에
  붙는 증권사 타입의 계좌를 프리셋과 다른 거래소(예: `kis-domestic`에 `NYSE`)로 만들면
  `ACCOUNT_BROKER_MISMATCH`로 거부하며([정본](../account/04-account-service.md#증권사-타입과의-짝)),
  이는 invalid-exchange 거부가 **아니다**.

**불변식**: 어떤 표면도 어휘의 값을 "invalid exchange"로 거부하지 않는다. 표면별
제약(1.0 preset 미제공, cold-path 409, read legacy 호환 등)은 exchange-vocabulary 유효성(축 A)과
구분되는 별개 축이다. (#1578 구현자는 이 불변식으로 자가검증한다: canonical 입력 `exchange="NYSE"`가
어휘의 오류(`InvalidExchangeError`)가 되면 축 A 위반이다.)

### exchange vs market vs source vs broker_type

`exchange`는 아래 차원들과 **별개**이며 서로 값을 섞지 않는다.

| 차원 | 값 예 | 의미 | exchange와의 관계 |
|------|-------|------|-------------------|
| `exchange` | `KRX`, `NYSE`, `NASDAQ`, `AMEX`, `TEST`, `US` | 거래소 (canonical vocabulary) | — |
| market / category | `KOSPI`, `KOSDAQ`, `KONEX` | KRX 내부 시장구분 | **거래소가 아니다.** `exchange=KRX`의 하위 market. exchange 자리에 올 수 없다 |
| `source` | `data_go_kr`, `dart`, `yahoo` | 데이터 출처 | exchange와 별개 차원. 검증·경로에서 교차하지 않는다 |
| `broker_type` | 등록된 브로커 타입([`BROKER_PRESETS`](../account/03-data-model.md#broker_presets)의 표) | 브로커 어댑터 종류 | exchange와 별개 차원. preset이 broker_type→exchange를 매핑할 뿐 동일하지 않다(`test`·`mock` → `TEST`) |

`KOSPI`/`KOSDAQ`/`KONEX`는 `exchange` 값이 아니라 KRX 내부 market/category다(`docs/specs/data-feed/04-schema.md`의 `market` 필드 참조). broker adapter market code(`KOSPI`/`KOSDAQ`) 정규화는 1.0 비목표다.

### Per-surface 허용/거부 + 검증·에러 계약 매트릭스

검증은 **표면별로 분리**된다. 같은 vocabulary라도 어느 경계에서 어떤 에러 계약으로 거부되는지는
표면마다 다르다.

**범위 불변식**: 본 절은 exchange-vocabulary 유효성 계약(어휘의 값 비거부 / `*` 규칙 /
legacy read 호환 / 에러 계층 409·422·non-zero / 축 A·B)을 정의한다. surface별 source 지원·
preset wiring·enforcement·구현 동작·정렬은 #1577(완료)/#1578에 위임되며 본 절에서 완전 명세하지
않는다. #1577(완료)/#1578 구현자는 본 절의 vocabulary 계약을 상위 기준으로 삼고 surface 동작을 그
아래에서 정렬한다. 따라서 아래 표의 각 행은 vocabulary 계약과 에러 계층까지만 계약화하며,
surface 운영/소스/핸들러 디테일은 후속 이슈 정렬 사안으로 표기한다.

| 표면 | canonical | `*` | non-canonical 신규 입력 거부 계약 | 비고 |
|------|-----------|-----|-----------------------------------|------|
| Instrument CLI `list`/`import` | 허용 | 거부 | non-zero exit + 구조화 error payload (`{status:"error", code, message}`) | #1577 완료 (`INSTRUMENT_INVALID_EXCHANGE`). **주 신규 입력 표면** (거부 코드는 `INSTRUMENT_INVALID_EXCHANGE`) |
| Instrument CLI `sync` | 허용 (vocabulary 측면은 동일: 어휘의 값만 유효, non-canonical 거부) | 거부 | non-zero exit + 구조화 error payload | **source-bound 표면.** 받는 거래소는 `KRX`와 `US`다. 어휘의 나머지 값은 `INSTRUMENT_SYNC_SOURCE_UNSUPPORTED`로 거부한다 |
| Account CLI preset (`account create` 등) | 어휘의 값은 invalid-exchange로 거부되지 않음 (축 A); preset 미제공 canonical 값은 축 B 제약 | 거부 | non-zero exit | 축 A: `*`/non-canonical은 거부. 축 B: canonical이지만 1.0 preset 미제공 값(`NYSE/NASDAQ/AMEX`)은 **preset/broker 가용성 제약**이지 invalid-exchange 거부가 아니다(별개 차원). 구체적 preset wiring(어떤 preset이 어떤 exchange를 자동 구성하는가)은 축 B canonical-known 표·축 B 정의를 상위 기준으로 삼아 **#1578에서 정렬**한다 — 본 행은 vocabulary 계약(축 A 비거부 / `*`·non-canonical 거부)만 명시한다 |
| AccountService (생성/검증) | 어휘의 값 허용 (축 A). 실제 시장에 붙는 증권사 타입은 프리셋의 거래소만 (축 B) | 거부 | 서비스 검증 에러 | `exchange`는 identity 필드(`docs/specs/account/03-data-model.md`의 「불변 필드 정책 (D-ACC-06)」). 어휘의 값은 어휘의 오류로 거부되지 않는다. 증권사 타입과 맞지 않는 거래소는 **축 B 제약**이며 `ACCOUNT_BROKER_MISMATCH`로 거부한다([정본](../account/04-account-service.md#증권사-타입과의-짝)) |
| Account CLI — `account create` (cold-path 계좌 생성) | — | — | **cold-path 차단 계층은 409** (계좌 생성은 cold-path 전용, `exchange` 포함 입력 무관) | 진입 가드의 구체 동작은 #1578에서 정렬한다 |
| Account CLI/IPC — structural/identity 변경 (`exchange` 등) | — | — | **structural/identity 변경 차단 계층은 409** | `exchange`는 생성 후 수정 불가 identity 필드(`docs/specs/account/03-data-model.md`의 「불변 필드 정책 (D-ACC-06)」)이므로 런타임 변경 시도는 cold-path 계층(409)에서 차단된다. structural 필드 집합·가드 구현은 #1578에서 정렬한다 |
| Account CLI/IPC — mutable-only (`name`/`timezone`/`trading_hours_start`/`trading_hours_end`) | — | — | (exchange 검증 범위 밖) | **409 아님 — 런타임 허용 계층.** mutable-only 업데이트는 정상 런타임 경로이며 cold-path 409로 차단되지 않는다. mutable 필드 집합의 구현 정렬은 #1578에 위임한다 |
| `feed inject --exchange` | 허용 | 거부 | non-zero exit + 구조화 error payload | 거부 코드는 `FEED_INJECT_INVALID_EXCHANGE`. 기본값 `KRX` |
| DataStore path API — `write`/`append`/신규 경로 생성 | 허용 | 거부 | 신규 경로 생성 시 non-canonical·`*` 거부 | feed/data CLI 옵션이 아니라 DataStore 메서드 인자 표면. `*`는 경로로 해석 불가. 거부의 구현 동작(예외 처리 방식 등)은 #1578에서 정렬하며, 본 행은 "신규 경로 생성 시 non-canonical·`*` 거부"의 vocabulary 계약만 명시한다 |
| DataStore path API — `read`(기존 경로, legacy out-of-vocab 포함) | 허용 | (입력 검증 미적용) | **거부하지 않음.** 신규 입력 검증을 기존 경로 read 인자에 적용하지 않는다 | "Legacy out-of-vocabulary 호환 정책" 절 우선. 이미 저장된 legacy 경로(예: `.../ohlcv/1d/LSE/...`)는 그대로 읽힌다 |
| `StrategyMeta.exchange` | 허용 | **허용** | validator 에러 | **`*` 유일 허용 표면** (`docs/specs/strategy/03-09-strategy-validator.md`) |
| Backtest `--exchange` override | (목표: canonical만) | (목표: 거부) | **현재 CLI/`src/ante/backtest/`에 미구현 — spec-vs-implementation gap** | #1578 정렬 대상(옵션 신설 포함). 기존 표면처럼 서술하지 않는다 |

판정 보조 노트:
- 시나리오 1(스펙만으로 `*` 허용 여부 판단): 위 표에서 `*` 허용은 `StrategyMeta.exchange`
  단 하나다. `Instrument.exchange`/`Account.exchange`/DataStore `write`·`append`·신규 경로
  생성은 모두 `*` 거부다(`*`는 실제 거래소 식별자·경로가 아니므로). DataStore `read`는
  신규 입력 검증을 적용하지 않으므로 `*` 거부 판정 대상이 아니다 — `*`는 저장된 legacy
  경로가 될 수 없고, 기존 경로 read 호환은 "Legacy out-of-vocabulary 호환 정책"이 규율한다.
- 시나리오 2(`SAMPLE_INVALID_EXCHANGE`가 신규 입력에서 거부되어야 하는가): Instrument CLI
  `list`/`import`(및 vocabulary 측면에서 동일한 `sync`) 행에 따라 non-canonical 신규 입력은
  non-zero exit + 구조화 error payload로 거부되어야 한다(enforcement는 #1577 완료). `sync`가
  받는 거래소는 `KRX`와 `US`이고 어휘의 나머지 값은 `INSTRUMENT_SYNC_SOURCE_UNSUPPORTED`로 거부한다.
- 시나리오 3(`KOSPI`는 exchange인가): "exchange vs market vs source vs broker_type" 절에 따라
  `KOSPI`는 exchange가 아니라 KRX 내부 market/category다.

### Legacy out-of-vocabulary 호환 정책

- 검증은 **신규 입력 경계에만** 적용한다.
- 기존 영속 row(SQLite) / 기존 Parquet path의 out-of-vocab `exchange` 값은 read에서 거부하지
  않는다. **자동 삭제·자동 마이그레이션하지 않는다**(에픽 #1561 비목표). 별도 마이그레이션
  결정이 내려지기 전까지 기존 데이터는 그대로 읽힌다.
- 즉 "out-of-vocab 값이 거부된다"는 새 데이터를 *쓰거나 입력으로 받을 때*만 적용되며, 이미
  저장된 데이터의 읽기 호환성은 깨지 않는다.
- 이 정책은 위 매트릭스의 **DataStore `read`(기존 경로, legacy 포함)** 행에 우선한다:
  DataStore에서 non-canonical·`*` 거부는 `write`/`append`/신규 경로 생성에만 적용되고,
  기존 경로(예: `.../ohlcv/1d/LSE/...`) read 인자에는 신규 입력 검증을 적용하지 않는다.
  `*`는 저장된 legacy 경로가 될 수 없으므로 경로 해석·write에서의 `*` 거부와도 충돌하지 않는다.

### 소비자 목록 + 후속 이슈 매핑

본 절은 계약 정의 + 영향 스펙 최소 포인터까지다. 실제 동작 정렬은 후속 이슈로 위임한다.

| 소비자 / 작업 | 후속 이슈 |
|---------------|-----------|
| 코드 레벨 SSOT 도입(canonical 상수 단일화) | #1576 |
| Instrument CLI enforcement(주 신규 입력 표면) | #1577 완료 (`INSTRUMENT_INVALID_EXCHANGE`) |
| account / data / backtest / strategy 경계면 정렬 + backtest `--exchange` 옵션 신설 | #1578 |
| 회귀 테스트 고정 | #1579 |
| 에픽 | #1561 |

## Canonical Symbol/Timeframe Vocabulary

> 이 절은 Ante 전역에서 OHLCV bar `timeframe`과 신규 입력 `symbol`이 의미하는
> **canonical vocabulary와 적용 범위의 계약 SSOT**다.
> 결정 배경·근거·소비자 영향은 ADR [D-017](../../decisions/D-017-canonical-symbol-timeframe-vocabulary.md)에 정리되어 있으며,
> 본 절이 normative 계약 본문이다. ADR은 본 절을 링크하고 계약 본문을 중복 기재하지 않는다.

OHLCV bar `timeframe`과 KRX `symbol`은 data / web-api / cli / strategy / backtest가
공유하는 식별 차원이다. 1.0 시점에 각 표면이 인라인 SSOT 표기(`ante.data.schemas.TIMEFRAMES`)나
분산된 normative 서술을 갖고 있어 단일 계약이 부재했고, 본 절이 그 계약을 확정한다.
**런타임 enforcement·코드 동작 변경은 본 절의 범위가 아니다**(코드 레벨 SSOT는 #1613,
표면별 enforcement는 #1603/#1604/#1605/#1606/#1611/#1594/#1614로 위임). 본 절은 "무엇이
canonical이고 어느 경계에서 어떻게 거부되어야 하는지"의 계약만 정의한다.

### Canonical timeframe set

```
CanonicalTimeframe = [1m, 5m, 15m, 1h, 1d]
```

- canonical OHLCV bar timeframe 값은 **고정 집합·고정 순서**다. 위 5종이 신규 입력 검증
  vocabulary 전체이며, 표기 순서(`1m → 5m → 15m → 1h → 1d`)는 순서 의존 소비자(예:
  `src/ante/cli/commands/data.py`의 iteration)를 위해 계약상 고정한다.
- 값은 위 리터럴과 **정확히 일치**해야 한다(exact-literal). alias(예: `1min`, `D`,
  `daily`)·대소문자 정규화·사용자 정의 timeframe set은 1.0 비목표다. 입력 정규화(no-alias·
  no-normalization)도 적용하지 않는다.
- 코드 레벨 SSOT(상수 단일화 — `TIMEFRAMES`/`_OHLCV_TIMEFRAMES` 등 산재 상수 정렬)는
  #1613의 범위다. 본 절은 값 집합·순서 자체의 계약만 고정한다.

### KRX symbol shape

- KRX symbol shape(`^[0-9]{6}$`)는 **resolved exchange == `KRX`인 신규 입력
  경계에만** 적용된다. 즉 신규 입력 symbol이 KRX exchange에 귀속될 때만 6자리
  ASCII digit(`^[0-9]{6}$`) 형태 계약을 적용한다.
- `US`의 종목의 꼴은 영문 대문자와 숫자의 토막을 점 하나로 이은 글(`^[A-Z0-9]+(\.[A-Z0-9]+)*$`)이다.
  [해외 종목 목록](../broker-adapter/09-kis-overseas-adapter.md#거래소와-종목)이 받는 증권사의
  표기에서 `/`를 점으로 바꾼 것과 같은 집합이다. 입력의 글자를 고치지 않는다.
- `NYSE`/`NASDAQ`/`AMEX`/`TEST`의 symbol format은 **본 SSOT가 제약하지 않는다** — 예:
  `exchange=NYSE`의 `AAPL`은 본 계약의 symbol-shape 사유로 거부되지 않는다.
- D-016 관계: `exchange` 자체의 canonical vocabulary는
  [`## Canonical Exchange Vocabulary`](#canonical-exchange-vocabulary)(D-016)가
  SSOT이고, 본 절은 그 중 **exchange가 `KRX`나 `US`인 경우의 symbol shape**만 계약한다.
- 코드 레벨 SSOT(`_KRX_SYMBOL_PATTERN`/`_KRX_NUMERIC_SYMBOL_PATTERN` 등 산재 regex
  정렬)는 #1613의 범위다. 본 절은 신규 입력 형태 계약만 고정한다.

### symbol/timeframe 축 구분

`timeframe`·`symbol` 리터럴이 등장하는 위치는 아래 **여섯 축**으로 분리되며 서로
규율 SSOT가 다르다. 본 절(축 A의 OHLCV bar timeframe canonical set, 축 E의 KRX
symbol shape 신규 입력 형태)만 SSOT로 소유한다. 나머지 축은 각자의 스펙이 규율하며
본 계약이 값을 재정의하지 않는다.

| 축 | 대상 | 의미 | 규율 SSOT | 본 계약과의 관계 |
|----|------|------|-----------|------------------|
| **A** | OHLCV bar timeframe (`1m`/`5m`/`15m`/`1h`/`1d`) | 신규 입력 timeframe vocabulary | **본 절(`### Canonical timeframe set`)** | 본 계약 SSOT |
| **B** | subminute 파티셔닝 해상도 (`10s`/`30s`) | Parquet 일별 파티셔닝 단위 | `docs/specs/data-feed/04-schema.md` | 별개 축. timeframe vocabulary가 아니라 저장 파티셔닝 해상도. 본 계약 밖 |
| **C** | `tick` / `fundamental` data_type | OHLCV가 아닌 데이터 유형 | `docs/specs/data-pipeline/01·02·03` | 별개 축. timeframe이 아니라 data_type. 본 계약 밖 |
| **D** | write-ownership (`<1d`+`tick`=Collector / `1d`+`fundamental`=DataFeed) | 파티션 쓰기 소유자 | `docs/specs/data-pipeline/02-write-ownership.md` | 별개 축. 어느 모듈이 쓰는가의 소유권 분배이며 입력 vocabulary 계약이 아니다 |
| **E** | 신규 입력 strict ASCII 검증 vs legacy parquet path migration 판별 | 신규 입력 경계 vs 기존 경로 호환 | 신규 입력=본 절(`### KRX symbol shape`), legacy path migration 판별=`src/ante/data/store.py`(`\d` 보존) | 신규 입력 형태만 본 계약 SSOT. legacy 경로 판별 regex는 별개 축(아래 "Legacy 호환 정책") |
| **F** | fundamental cadence/periodicity (`quarterly`/`annual`) | 재무 데이터 주기 | — | **별개 축. 본 canonical OHLCV-timeframe 계약에 포함하지 않는다.** |

(D-016 `### exchange vs market vs source vs broker_type` 절과 동형 구조: 같은 리터럴이라도
어느 축의 값인지에 따라 규율 SSOT가 다르며 값을 섞지 않는다.)

### Per-surface 허용/거부 + 검증·에러 계약 매트릭스

검증은 **표면별로 분리**된다. 같은 vocabulary라도 어느 경계에서 어떤 에러 계약으로
거부되는지는 표면마다 다르다.

**범위 불변식**: 본 절은 OHLCV bar timeframe·`KRX`와 `US`의 symbol vocabulary 유효성 계약
(canonical set·고정 순서·exact-literal / 종목의 꼴 / legacy read 호환)을 정의한다.
surface별 enforcement·에러코드·구현 동작·정렬은 아래 후속 이슈에 위임되며 본 절에서
완전 명세하지 않는다. 후속 이슈 구현자는 본 절의 vocabulary 계약을 상위 기준으로
삼고 surface 동작을 그 아래에서 정렬한다. 따라서 아래 표의 각 행은 vocabulary 계약과
거부 경계까지만 계약화하며, surface 운영/핸들러 디테일은 후속 이슈 정렬 사안으로
표기한다.

| 표면 | OHLCV timeframe 허용 | non-canonical 거부 계약 | 비고 |
|------|----------------------|--------------------------|------|
| Backtest run CLI | `{1m,5m,15m,1h,1d}` | non-zero exit + 구조화 error payload | enforcement·에러코드는 **#1603 정렬 사안**. 본 행은 vocabulary 계약만 명시. `KRX`와 `US`의 종목의 꼴은 `--symbols`와 전략이 적은 종목에 모두 건다 |
| Backtest programmatic API | `{1m,5m,15m,1h,1d}` | 검증 에러 | enforcement·에러 계층은 **#1604 정렬 사안**. 종목의 꼴은 위와 같다 |
| `data validate` CLI | `{1m,5m,15m,1h,1d}` | non-zero exit + 구조화 error payload | enforcement·에러코드는 **#1605 정렬 사안** |
| `feed inject` | `{1m,5m,15m,1h,1d}` | 거부 (구조화 error) | enforcement·에러 계층은 **#1606 정렬 사안** |
| Instrument import 종목 | **exchange=KRX일 때** `^[0-9]{6}$`, **exchange=US일 때** `US`의 꼴 (축 E 신규 입력); `NYSE`/`NASDAQ`/`AMEX`/`TEST`는 symbol-shape 미적용 | non-zero exit + 구조화 error payload | symbol shape enforcement는 **#1611 정렬 사안**. ingress = `src/ante/cli/commands/instrument.py` import handler |
| `feed inject` 종목 | **exchange=KRX일 때** `^[0-9]{6}$`, **exchange=US일 때** `US`의 꼴; 나머지 exchange는 symbol-shape 미적용 | non-zero exit + 구조화 error payload | 거부 코드는 `FEED_INJECT_INVALID_SYMBOL`. 비-KRX exchange에서 거부하는 값은 [`feed inject`](../data-feed/06-cli.md)가 정한다 |
| Data dataset `timeframe` filter | `{1m,5m,15m,1h,1d}` | `data list`가 `DATA_INVALID_FILTER`로 거부 | `symbol`은 별개 축 — datasets 조회는 `symbol`을 별도 vocabulary 거부하지 않고 **exact-match 필터로만** 처리한다(매칭 데이터 미존재 시 **빈 목록**, legacy out-of-vocab symbol dir(`ohlcv/<tf>/KRX/<sym>`)이 저장돼 있으면 그 dataset을 반환 — 아래 "Legacy out-of-vocabulary 호환 정책"과 정합). `symbol` vocabulary 거부 자체는 **#1594 아님**, exchange-aware symbol SSOT 후속(#1613 코드 SSOT 체인) **정렬 사안** |
| Live DataCollector write·경로 생성 | **OHLCV `{1m,5m,15m,1h}`만** (`1d`는 write-ownership상 DataFeed 소유라 제외, `tick`은 별도 data_type라 제외) | enforcement 구현 (#1614 완료, `src/ante/data/collector.py:_is_valid_ingress`) | ingress enforcement는 `_is_valid_ingress`가 `is_valid_timeframe`(#1613), `timeframe != "1d"` write-ownership guard, `is_krx_symbol`(#1613) 검사로 구현 (#1614 완료, #1613 derive). 본 행은 "Collector write vocabulary는 OHLCV `{1m,5m,15m,1h}`로 한정(축 D상 `1d`·축 C상 `tick` 제외)" 경계만 명시 |

판정 보조 노트:
- 시나리오 1(OHLCV timeframe canonical 여부): 위 `### Canonical timeframe set`의
  `{1m,5m,15m,1h,1d}` 5종만 canonical이며, alias·정규화 없이 exact-literal 일치만
  허용된다.
- 시나리오 2(`10s`/`30s`가 canonical timeframe인가): "symbol/timeframe 축 구분"
  표 축 B에 따라 `10s`/`30s`는 timeframe vocabulary가 아니라 subminute 파티셔닝
  해상도(`data-feed/04-schema.md` 규율)다.
- 시나리오 3(`quarterly`/`annual`이 canonical timeframe인가): 축 F에 따라 fundamental
  cadence는 OHLCV bar timeframe과 별개 축이며, 본 canonical 계약에 포함하지 않는다.
- 시나리오 4(Collector가 `1d`를 쓰는가): 축 D(write-ownership, `data-pipeline/02`
  규율)에 따라 `1d`는 DataFeed 소유이며 Collector write vocabulary는 OHLCV
  `{1m,5m,15m,1h}`로 한정된다.

### Legacy out-of-vocabulary 호환 정책

- 검증은 **신규 입력 경계에만** 적용한다.
- 기존 영속 Parquet path / SQLite row의 out-of-vocab timeframe·symbol 값은 read에서
  거부하지 않는다. **자동 삭제·자동 마이그레이션하지 않는다**. 별도 마이그레이션
  결정이 내려지기 전까지 기존 데이터는 그대로 읽힌다.
- 즉 "out-of-vocab 값이 거부된다"는 새 데이터를 *쓰거나 입력으로 받을 때*만 적용되며,
  이미 저장된 데이터의 읽기 호환성은 깨지 않는다.
- 신규 입력 strict ASCII 검증(축 E)과 legacy parquet path migration 판별은 **별개 축**이다.
  `src/ante/data/store.py`의 path migration 판별 regex(`\d`)는 기존 경로를 식별하기
  위한 것이며, 신규 입력 검증(`^[0-9]{6}$`)으로 대체·강화되지 않는다(legacy 무손상 보존).

### 소비자 목록 + 후속 이슈 매핑

본 절은 계약 정의 + 영향 스펙 최소 포인터까지다. 실제 동작 정렬은 후속 이슈로 위임한다.

| 소비자 / 작업 | 위치 (코드 변경 없음, 본 이슈 범위 밖) | 후속 이슈 |
|---------------|----------------------------------------|-----------|
| 코드 레벨 SSOT 도입(`ante.core.market_data_vocab` 신설, `TIMEFRAMES`/KRX regex 소비자 위임) | `src/ante/data/schemas.py:56` `TIMEFRAMES`, `src/ante/data/__init__.py:22,41` re-export + `__all__` | #1613 |
| `DEFAULT_RETENTION` timeframe dict keys (보존 정책 dict 키 — 독립 소비자 행) | `src/ante/data/retention.py:13` `_OHLCV_TIMEFRAMES`, `:37` `DEFAULT_RETENTION` timeframe dict keys | #1613 (코드 SSOT). 보존 기간 값 자체는 retention 정책 고유 (`src/ante/data/retention.py`의 `RetentionPolicy.DEFAULT_RETENTION`) |
| Backtest run CLI timeframe enforcement | (#1603 범위) | #1603 |
| Backtest programmatic API timeframe enforcement | (#1604 범위) | #1604 |
| `data validate` CLI timeframe enforcement | `src/ante/cli/commands/data.py:27,35` `TIMEFRAMES` 순서 의존 iteration | #1605 |
| `feed inject` timeframe enforcement | (#1606 범위) | #1606 |
| Instrument import KRX symbol shape enforcement (primary 소비자 — exchange=KRX 행 symbol 검증 경계) | `src/ante/cli/commands/instrument.py` import handler (`instrument_import`, import row 검증 루프 — 현재 `is_canonical(exchange)`로 exchange만 검증하고 KRX symbol shape는 미검증; #1611이 exchange=KRX 행에 symbol shape 검증 추가 대상) | #1611 |
| legacy parquet path migration KRX 판별 (축 E legacy 판별 — 신규 입력 검증과 별개 축) | `src/ante/data/store.py:34` `_KRX_SYMBOL_PATTERN`(`^\d{6}$`) + `:74` `migrate_parquet_paths` | **축 E legacy 판별 — #1611 enforcement 대상 아님** (store.py legacy 호환 무손상 보존, "Legacy out-of-vocabulary 호환 정책" 규율) |
| RuleEngine OrderRequestEvent KRX numeric preflight (#1299 기존 동작) | `src/ante/rule/engine.py:55` `_KRX_NUMERIC_SYMBOL_PATTERN`(`^[0-9]{6}$`) OrderRequestEvent preflight | **#1299 기존 동작 — 본 SSOT 도입으로 동작 불변, #1611 아님** |
| Data dataset `timeframe` filter | `src/ante/data/datasets.py` timeframe validation | #1594 |
| Data dataset `symbol` filter (exact-match·미거부 — 독립 행) | `src/ante/data/datasets.py` datasets `symbol` query (datasets 조회는 `symbol`을 별도 vocabulary 거부하지 않고 exact-match 필터로만 처리 — 미매칭 시 빈 목록, legacy out-of-vocab symbol dir이 저장돼 있으면 그 dataset 반환; **#1594 아님**, Legacy 호환 정책과 정합) | **#1613 코드 SSOT 체인** (exchange-aware symbol SSOT 후속 정렬 사안) |
| **Live DataCollector write·경로 생성** (OHLCV `{1m,5m,15m,1h}`만, `1d`·`tick` 제외 — 독립 행) | `src/ante/data/collector.py:61-150` `DataCollector.start/add_data/_collect_loop/_flush` live write | **#1614** (Depends on #1613) |

## 시계

`src/ante/core/clock.py`는 지금 시각을 읽는 통로다(#2768).

공개 함수: `src/ante/core/clock.py`(설명은 소스의 독스트링이 정본이다).

- 현재 시계는 프로세스에 하나인 모듈 수준 값이다. 기본값은 `src/`의 유일한 구현인 `SystemClock`이다. 모듈 함수가 호출 시점에 위임하므로 `from ante.core.clock import now`로 가져와도 교체가 먹는다.
- 시계를 바꾸는 것은 테스트와 테스트 하네스다. `tests/conftest.py`의 `pytest_runtest_teardown` 훅은 테스트의 정리가 모두 끝난 뒤(모든 conftest의 함수 범위 픽스처가 정리된 뒤) 현재 시계가 `SystemClock`이 아니면 되돌리고 그 테스트를 실패시킨다. module·session 범위의 픽스처가 시계를 바꾸면 그 범위의 첫 테스트가 실패한다. 테스트의 대역은 `tests/conftest.py`의 `ManualClock`(고정 시각과 단조 값, `advance(seconds)`)과 그것을 `use_clock`으로 싣는 `manual_clock` 픽스처다(시각은 `indirect` 파라미터).
- `set_clock`·`use_clock`은 프로세스에 하나인 현재 시계를 바꾸므로 한 테스트의 한 호출 스택 안에서 쓴다. 중첩하면 안쪽부터 되돌린다(LIFO). 태스크나 스레드를 가로질러 겹쳐 쓰는 것은 계약 밖이다.
- **금지 린트**: `pyproject.toml`의 `[tool.ruff.lint.flake8-tidy-imports.banned-api]`가 직접 시계 호출(`datetime.datetime.now`·`utcnow`·`today`, `datetime.date.today`, `time.time`·`time_ns`·`monotonic`·`monotonic_ns`·`perf_counter`·`perf_counter_ns`·`localtime`·`gmtime`·`ctime`·`strftime`)과 `ante.core.clock.set_clock`·`use_clock`을 금지 목록으로 둔다. `clock.py`는 per-file-ignores로 뺀다.
- `TID251`은 일반 린트의 `[tool.ruff.lint] select`와 래칫(`scripts/check_lint_ratchet.py`의 `--select`) 양쪽에 있다. 일반 `ruff check`는 `src/`의 직접 시계 호출과 `set_clock`·`use_clock` 호출에 실패하고, `noqa`로 끈 줄은 래칫이 `--ignore-noqa`로 잡는다(기준선 `scripts/lint_baseline.json`에 `TID251` 키가 없어 한 건이라도 나오면 exit 1). `clock.py`의 예외는 per-file-ignores라 래칫에서도 유지된다. `src/` 밖(테스트·`scripts/`·e2e 하네스 등)은 per-file-ignores의 `"!src/**"`로 이 규칙을 적용하지 않는다. `src/`의 호출 자리는 모두 이 모듈로 옮겼다(`trade/fill_outbox.py`의 `loop.time()`은 `monotonic()`으로). 이벤트의 `timestamp` 기본값도 이 모듈의 `now(UTC)`를 이벤트를 만들 때 읽는다.
- 린트가 보지 못하는 것: 인스턴스 메서드 `loop.time()`, SQL의 `datetime('now')`·`CURRENT_TIMESTAMP`, `getattr`·서브클래스·`importlib`·`__import__("time").time()`을 거친 호출, 인스턴스를 거친 호출(`datetime.fromtimestamp(0).now()`). `time.clock_gettime`·`clock_gettime_ns`와, 목록에 있는 `time_ns`·`monotonic_ns`·`perf_counter_ns` 밖의 `_ns` 계열(`process_time_ns`·`thread_time_ns`)은 금지 목록에 없다.
- 알려진 한계: 표준 라이브러리의 핸들러가 안에서 읽는 시계는 주입되지 않는다. `core/log/handlers.py`의 `DateNamedTimedRotatingFileHandler`는 파일 이름과 `doRollover`에서 이 모듈의 시계를 읽지만, 상속한 `TimedRotatingFileHandler`의 `__init__`·`shouldRollover`는 `time.time()`을 읽는다. 그래서 회전의 판정은 실제 시계를 따른다.
- 알려진 한계: `instrument/service.py`는 단조 값 `0.0`을 「캐시를 불러온 적 없음」 표시로 쓴다. 단조 값이 0에서 시작하는 시계를 주입하면 캐시가 늘 만료로 보인다.

## 계좌의 하루

일일 보고, 일별 자산 스냅샷, 일일 손실 한도, 주문의 제출일과 만료, 체결 이력의 조회 기간과 행의 날짜, 늦은 체결의 감시 창, 성과의 집계, `trade list`·`treasury snapshot`·`treasury portfolio history`의 하루는 아래가 정하는 시간대의 달력 날짜다([D-024](../../decisions/D-024-kis-overseas-account.md)의 3). 시작은 그 날짜의 현지 자정이고(포함), 끝은 다음 날짜의 현지 자정이다(제외). 그래서 서머타임이 바뀌는 날은 23시간이나 25시간일 수 있다.

하루의 시간대는 `src/ante/account/timezone.py`의 `day_zone`이 정한다. 실제 시장에 붙는 증권사 타입(프리셋의 거래소가 `TEST`가 아닌 타입)은 [프리셋](../account/03-data-model.md#broker_presets)의 `timezone`이고, 그 밖(가짜 증권사, 프리셋에 없는 옛 타입)은 계좌에 저장된 `timezone`이다. 그래서 어긋난 채 저장된 계좌도 하루는 그 증권사 타입의 시간대로 센다. 거래 시간의 룰은 저장된 `timezone`으로 판정한다. DB의 행에서 읽는 집계와 조회(삭제한 계좌 포함)도 같은 정의로 푼다.

공개 함수: `src/ante/core/time.py`의 `account_zone`·`market_zone`·`local_date`·`stored_date`·`day_bounds`·`day_first`·`day_last`·`business_date`(설명은 소스의 독스트링이 정본이다).

- 가짜 증권사와 프리셋에 없는 타입은 저장된 값이 IANA 이름이 아니면 한국 시각의 하루로 센다. 그 시간대의 자료를 읽지 못해도 그렇다. 파일을 열지 못했거나 중간이 잘린 일부의 꼴에서만 그때 경고를 남긴다(프로세스에서 이름마다 한 번).
- 실제 시장의 타입은 시간대의 자료를 읽지 못하면 그 계좌의 [거래 준비](../account/02-design-decisions.md#d-acc-09-runtime-readiness-축은-accountstatus와-직교한다)가 되지 않는다. 프리셋의 시간대가 `Asia/Seoul`이면 자료 없이도 한국 시각으로 센다. 알려진 한계: 읽지 못하는 해외의 실전 계좌는 체결의 폴과 취소가 회복까지 미뤄지고 알림이 난다.
- 날짜로 거르는 조회와 집계는 거기에 드는 계좌의 시간대를 읽지 못하면 `ACCOUNT_TIMEZONE_UNREADABLE`로 끝난다. 들지 않는 계좌는 묻지 않는다. 드는지는 날짜를 뺀 조건으로 정하므로 그 기간에 거래가 없는 계좌도 든다.
- 여러 계좌를 묶는 집계와 거래 목록은 거래마다 그 계좌의 하루로 센다.
- 계좌의 행이 없는 거래는 계좌의 모델이 생기기 전의 국내의 것이다(행은 지워지지 않는다. 삭제는 상태다). 한국 시각의 하루로 세고, 조회마다 경고(`ACCOUNT_ROW_MISSING_FOR_DAY`)를 한 줄 남긴다.
- 집계와 조회는 저장된 시각을 읽을 때의 하루의 시간대로 센다. 그래서 `timezone`을 고쳐 하루의 시간대가 바뀐 계좌는 고친 앞의 거래도 새 하루로 세고, 이미 남은 스냅샷의 날짜와 다를 수 있다.
- 계좌의 `timezone`을 고쳐 하루의 시간대가 바뀌어도 이미 남은 스냅샷의 날짜는 고치지 않는다. 그 행은 그때의 하루의 값이다. 같은 날짜의 보고가 다시 돌면 그 행을 덮는다. 대가: 고친 뒤 첫 하루의 일일 손실 한도의 분모가 하루 앞의 행일 수 있다. 고친 뒤 첫 보고의 `daily_pnl`은 두 기준의 사이의 체결이 섞인 값일 수 있다(표시의 값이고 한도는 읽지 않는다). 주문의 제출일도 고치지 않는다. 추적되는 주문은 실전 계좌의 것이고 실제 시장의 타입의 하루는 바뀌지 않는다.

## 금액의 표시

금액의 글을 만드는 규칙은 `src/ante/core/money.py`의 `money`와 `plain_money`다. 계좌의 금액을 이 규칙으로 보이는 글의 단위와 소수 자리는 그 계좌의 시장의 통화를 따르고, 그 통화는 [거래 행의 통화](../trade/03-01-trade-record.md#traderecord-필드)와 같은 정의에서 온다.

- 원화는 정수 뒤에 `원`을 붙이고, 달러는 앞에 `$`를 붙여 소수 둘째 자리까지 보인다. 둘 다 천 단위의 쉼표가 있고, 달러의 음의 부호는 `$`의 앞이다. 그 밖의 통화는 정수 뒤에 코드를 붙인다.
- `plain_money`를 지나는 자리에서 단위가 없으면 원화다. 원화가 아니면 `money`와 같은 글이다.
- `broker balance`의 text는 응답의 `currency`를 따르고, 그 키가 없으면 원화로 읽는다.
- 글의 금액은 반올림한 값이다. 1달러가 안 되는 가격도 둘째 자리까지다. JSON의 숫자는 이 규칙으로 반올림하지 않는다.
- 여러 계좌를 묶는 조회는 통화가 다른 금액을 더하지 않는다. 예외: 통화가 원화가 아닌데 거래가 `KRW`로 적힌 옛 행(가짜 증권사와 프리셋에 없는 옛 타입의 계좌)은 일, 주, 월의 요약에서 원화의 행에 든다.
- 이 규칙 밖의 자리: 백테스트의 글, 스톱지정가의 감시 알림, 룰의 거부 사유, `reserve_amount_invalid`의 사유, `trade list`의 text, `treasury budgets`와 `treasury transactions`와 `treasury portfolio history`와 기간 요약(`report performance`, `strategy summary`)의 표, `treasury budgets`의 예약의 줄, `test` 증권사의 자금 부족의 글.

## Logging 연계

시스템 로그 인프라는 별도 모듈 스펙 [logging/README.md](../logging/README.md)로 분리되어 있다. Core는 시스템 초기화 순서상 로깅 설정(`setup_logging`)을 Database 이전 단계에서 수행한다.

**요약**:
- 이중 핸들러 — stdout 평문(사람) + 파일 JSONL(자동 분석)
- `ANTE_LOG_JSONL=1` 환경변수 게이트로 점진 도입
- `ANTE_ENV`로 환경 식별 (`production` / `staging` / `test`)
- 이벤트 로그([eventbus](../eventbus/eventbus.md))·감사 로그([audit](../audit/audit.md))와 완전 분리

## 시스템 초기화 순서

모듈 간 의존 관계에 따라 다음 순서로 초기화한다:

```
1. Config.load() + Config.validate()      # 정적 설정 로드 + 검증
2. Instance path resolver 확정             # config_dir 기준 DB/data/PID/socket/logs 경로 정규화
3. Logging 초기화                          # logging.directory 참조
4. Database 초기화                         # db.path 참조, SQLite 연결, WAL 모드 설정
5. EventBus 초기화                         # EventHistoryStore 동반
6. DynamicConfigService 초기화             # DB + EventBus 주입, 이어서 ParquetStore 생성(data.path — 디렉터리는 17단계)
7. DB 마이그레이션 적용                    # 뒤 단계가 쓰는 스키마
8. NotificationService 구독                # EventBus + 알림 어댑터, 기동 중 알림은 큐에 쌓는다
9. 서비스 초기화                           # AuditLogger, MemberService, InstrumentService
10. AccountService 초기화                  # DB + EventBus 주입, 기존 Account 로드
11. Trade 모듈 + TradeService 초기화       # StrategyRegistry, PositionHistory, TradeRecorder, OrderTracker, FillApplier, PerformanceTracker
12. TreasuryManager 초기화                 # 계좌별 Treasury 생성, 11단계의 OrderTracker 주입
13. RuleEngineManager 초기화               # 계좌별 RuleEngine 생성 (AccountService + Treasury + Trade 주입)
14. BotManager 초기화                      # EventBus + StrategySnapshot, 컨텍스트 팩토리는 15단계에서 주입
15. APIGateway 초기화                      # 브로커 연결, 컨텍스트 팩토리 주입, 잔고 동기화 시작, 체결 복구·대사 스케줄러
16. BotManager.restore_bots()              # 삭제되지 않은 봇을 created로 복원 (시작하지 않음), 이어서 대사가 쉴 까닭이 있는 계좌만 대사 한 번(trade/03-07)
17. 피드 초기화                            # 데이터 디렉터리 생성, Data Pipeline(6단계의 ParquetStore, APIGateway가 있을 때 DataCollector), BacktestService, ReportStore
18. 승인 서비스 초기화                     # ApprovalService + 만료 스케줄러
19. Telegram 명령 수신기 시작              # 승인 서비스 초기화 뒤, 필요한 서비스 주입
20. IPC 서버 시작                          # CommandRegistry + ServiceRegistry 주입
21. 쌓인 알림 전송 시작                    # IPC 서버가 뜬 뒤 백그라운드로 전송 (순서는 notification.md의 전달 규칙)
```

봇 복원(16단계)은 APIGateway·컨텍스트 팩토리가 준비된 뒤, 승인·알림 수신기·IPC가 요청을 받기 전에 돈다. IPC보다 먼저 복원해야 복원 전의 틈에 같은 id의 `bot create`가 DB의 옛 행을 덮지 않는다. 복원은 봇을 시작하지 않는다 — 서버 재시작 뒤 봇은 사람이나 Agent가 `bot start`로 시작한다.

NotificationService는 계좌·거래·APIGateway 초기화보다 먼저 구독해, 그 단계들이 내는 기동 실패 알림(브로커 연결 실패·잔고 동기화 실패 등)을 받는다. 기동 중에는 전송을 기다리지 않고 쌓기만 하므로, 텔레그램이 응답하지 않아도 IPC 서버가 늦게 뜨지 않는다.

계좌 topology는 10~15단계에서 서버 시작 시점의 DB 상태를 기준으로 고정된다.
계좌 생성/삭제/credentials·broker_config·commission 변경은 cold-path 전용이며, 서버 실행 중
hot-add/hot-remove를 수행하지 않는다.

## 이벤트 버스 연동 (EventBus Integration)

계좌의 이벤트와 구독자: [account/05-eventbus-integration.md](../account/05-eventbus-integration.md).

## 알림 이벤트 정의 (Notification Events)

### 1. 계좌 상태 변경 (계좌별 킬 스위치)

> 소스: `src/ante/account/service.py` — AccountService

**트리거**: 계좌 거래 상태가 변경될 때 (ACTIVE ↔ SUSPENDED)

**데이터 수집**:
- `account_id` → 대상 계좌
- `old_status`, `new_status` → 상태 전환 정보
- `reason` → 변경 사유 (일일 손실 한도 초과, 사용자 요청 등)

**발행 메시지**:

```
level: critical
title: 계좌 상태 변경
category: system

계좌: {account_id}
{old_status} → *{new_status}*
사유: {reason}
```

### 2. 시스템 시작

> 소스: `src/ante/main.py` — _run()

**트리거**: Ante 시스템 초기화가 완료되고 종료 시그널 대기 상태에 진입할 때

**데이터 수집**: 없음 (고정 메시지)

**발행 메시지**:

```
level: info
title: 시스템 시작
category: system

Ante 시스템이 시작되었습니다.
```

### 3. 시스템 종료

> 소스: `src/ante/main.py` — _shutdown()

**트리거**: 종료 시그널(SIGTERM/SIGINT)을 수신하여 시스템 종료 절차가 시작될 때

**데이터 수집**: 없음 (고정 메시지)

**발행 메시지**:

```
level: info
title: 시스템 종료
category: system

Ante 시스템이 종료됩니다.
```

## 텔레그램 시스템 명령 응답

**`/halt` 응답 메시지 — 결과 분기:**

| 조건 | 응답 |
|------|------|
| 성공 | 아래 메시지 |
| 이미 전체 정지됨 (DB에 기록되지 않은 정지가 없음) | `이미 거래가 중지된 상태입니다.` |

```
🚨 전체 거래가 중지되었습니다.
사유: {reason}
해제하려면 /clear_halt 를 입력하세요.
```

**`/clear_halt` 응답 메시지 — 결과 분기:**

| 조건 | 응답 |
|------|------|
| 성공 | `TelegramCommandReceiver._cmd_clear_halt`의 성공 문구 |
| 이미 전체 활성 | `이미 거래가 활성 상태입니다.` |
