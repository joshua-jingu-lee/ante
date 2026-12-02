# DataFeed 모듈 세부 설계 - 설계 결정

> 인덱스: [README.md](README.md) | 호환 문서: [data-feed.md](data-feed.md)

# 설계 결정

### 운영 모델 — DataStore 경유 저장

DataFeed는 `ante.data.store.ParquetStore.write()`를 호출하여 저장한다.
자체 Parquet 읽기/쓰기 구현(`store/parquet.py`)을 두지 않는다.

**쓰기 모드는 merge/dedup**이다. `write()`는 기존 월별 파티션과 새 데이터를 병합한 뒤
natural key 기준으로 중복을 제거하고 정렬한다.
이로써 **멱등성이 보장**되므로 장애 후 같은 범위를 다시 수집해도 중복 행이 누적되지 않는다.
값 정정이나 전체 재생성을 위한 true partition replace는 1.0 계약에 포함하지 않는다.

natural key는 data_type별로 결정된다:

| data_type | natural key | 근거 |
|-----------|-------------|------|
| `ohlcv` / `tick` | `timestamp` | 시점당 한 행 |
| `fundamental` | `(date, source)` | 다중 소스 공존 (아래 참조) |

`fundamental`은 **다중 소스가 같은 월 파티션을 공유**한다 — data.go.kr의 일별
`market_cap`/`shares_listed`와 DART의 분기 재무제표가 모두
`{data.path}/fundamental/{exchange}/{symbol}/{YYYY-MM}.parquet`에 기록된다.
DART date는 분기말일(3/31·6/30·9/30·12/31)이라 data.go.kr의 같은 거래일 일별 행과
date가 충돌할 수 있다. 따라서 natural key를 `date` 단독이 아닌 `(date, source)`로 두어
두 소스의 서로 다른(null-complementary) 행을 **모두 보존**한다. 병합은 컬럼 합집합 +
null-fill(schema-union) 방식이며, merge가 (방어적으로) 실패해도 기존 파티션을
덮어쓰지 않고 데이터 품질 경고(report `warnings`)로 표면화한다(데이터 무손실 우선).

이 표면화는 리포트 경고 유계화(`type` 버킷별 상한 절단, #2414)와 다음과 같이
상호작용한다 — 규범 SSOT는
[10-checkpoints-and-reports.md `경고 유계화`](10-checkpoints-and-reports.md#경고-유계화-bounded-warnings)다.

- **표면화 자체는 절단되지 않는다.** 발생 건수는 `summary.warnings_total` /
  `summary.warnings_by_type.store_merge`에 **전수 정확**하게 남는다. 절단되는
  것은 `warnings` 배열의 개별 항목(경로 등 상세)뿐이며, 그 상세도 로그로 남는다.
- **checkpoint 전진 게이트는 절단과 무관하다.** merge 실패의 미전진 판정은
  리포트 배열이 아니라 그 실행 단계의 drain 결과 전수에서 내려진다 — 상한을
  넘겨 배열에서 잘린 `store_merge`도 동일하게 미전진을 유발한다.

### 쓰기 소유권

DataFeed가 소유하는 데이터 영역:

> canonical symbol/timeframe 계약 SSOT: [core.md `## Canonical Symbol/Timeframe Vocabulary`](../core/core.md#canonical-symboltimeframe-vocabulary).
> 본 절의 `1d`·`1d 미만`·`분봉`/`일봉`·`timeframes = ["1d"]` 서술은 core.md 축 구분 표의
> **축 D(쓰기 소유권 분배, `data-pipeline/02-write-ownership.md`가 규율)** 서술이며 OHLCV bar
> timeframe vocabulary(축 A)를 재정의하지 않는다.

| 데이터 | 쓰기 방식 | 근거 |
|--------|----------|------|
| OHLCV 일봉 (`1d`) | merge/dedup | data.go.kr에서 완전한 일봉을 수집, 더 높은 신뢰도 |
| `fundamental` | merge/dedup | DART에서 재무제표 수집 |
| `flow` (Phase 2) | Phase 2에서 확정 | pykrx에서 수급 데이터 수집 |
| `event` (Phase 2) | Phase 2에서 확정 | DART에서 기업 이벤트 수집 |

분봉(`1m`, `5m` 등 1d 미만)과 틱 데이터는 Collector 소유이므로 DataFeed가 쓰지 않는다.
Collector는 반대로 1d 미만 타임프레임만 수집하며, 일봉 이상 데이터는 수신하더라도 폐기한다.

### 활성화 모델

코드는 `pip install ante`에 항상 포함되지만, `ante feed init`을 실행하기 전까지 비활성 상태이며 아무 동작도 하지 않는다.

**활성화 조건**: `{data.path}/.feed/config.toml`이 존재하면 활성 상태.

**API 키 없이도 init 가능**: init은 디렉토리와 config만 생성한다.
API 키가 없으면 수집 시작 시 해당 소스를 스킵하고 리포트에 기록한다.

### 저장소 구조

```
{data.path}/                             # Ante 데이터 저장소 (Config의 data.path)
├── .feed/                           # DataFeed 운영 데이터
│   ├── config.toml                      # 설정 (수집 대상, 스케줄, 가드, 라우팅)
│   ├── .env                             # API 키 저장 (ante feed config set으로 관리)
│   ├── instruments.parquet              # 종목 메타데이터 (symbol ↔ name ↔ exchange)
│   ├── dart_corp_codes.json             # DART 고유번호 매핑 (corp_code ↔ stock_code)
│   ├── lock                             # 수집이 실행하는 동안 OS 파일 잠금을 거는 파일 (동시 실행 방지, 진단용 PID)
│   ├── checkpoints/                     # 체크포인트 (소스별/데이터유형별)
│   └── reports/                         # 수집/품질 리포트 이력
│       └── {YYYY-MM-DDTHHMMSS}-{mode}.json  # started_at 초까지 포함(같은 날 rerun 보존)
│
├── ohlcv/                               # DataFeed → 1d만 소유
│   └── 1d/{exchange}/{symbol}/{YYYY-MM}.parquet
│
├── fundamental/                         # DataFeed 소유
│   └── {exchange}/{symbol}/{YYYY-MM}.parquet
│
├── flow/                                # Phase 2, DataFeed 소유
│   └── {exchange}/{symbol}/{YYYY-MM}.parquet
│
└── event/                               # Phase 2, DataFeed 소유
    └── {exchange}/{symbol}.parquet
```

계층 원칙은 DataStore와 같다. OHLCV는 **데이터 유형 > 해상도 > 거래소 > 심볼 > 시간 파티션**,
fundamental/flow/event는 **데이터 유형 > 거래소 > 심볼 > 시간 파티션** 순서다.

### 설정 관리 — FeedConfig

> 소스: `src/ante/feed/config.py`

설정 관리를 담당하는 `FeedConfig` 클래스. `ante feed init/config *` CLI의 백엔드.

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|----------|--------|------|
| `is_initialized` | — | bool | `config.toml` 존재 여부로 활성화 상태 확인 |
| `init` | — | list[str] | 피드 디렉토리 초기화 (config.toml, checkpoints/, reports/ 생성). 생성된 경로 목록 반환 |
| `load_api_keys` | — | dict[str, str \| None] | API 키 로드 (환경변수 > .env 파일 우선순위) |
| `set_api_key` | key: str, value: str | Path | .env에 키 저장(0600 임시 파일 + 원자 교체) |
| `list_api_keys` | — | list[dict[str, str]] | 마스킹된 키 목록 (앞3 + *** + 뒤3) |
| `check_api_keys` | — | list[dict[str, str \| bool]] | 키 존재 여부 확인 (유효성 검증은 스텁) |

**프로퍼티**: `feed_dir`, `env_path`, `config_path`

**공개 API** (`ante.feed.__init__`): `FeedConfig`, `FeedInjector`

### 설정 파일 형식

설정은 **설정 파일**, **API 키 파일**, **소스 상수**로 구성된다.

| 구분 | 위치 | 내용 |
|------|------|------|
| **설정 파일** | `{data.path}/.feed/config.toml` | 수집 대상, 스케줄, 방어 가드, 라우팅, 로그 레벨, 프로세스 우선순위 |
| **API 키** | `{data.path}/.feed/.env` | `ante feed config set`으로 관리. 환경변수가 설정되어 있으면 환경변수가 우선 |
| **소스 상수** | 각 소스 모듈에 하드코딩 | base_url, tps_limit, daily_limit 등 API 스펙 종속 값 |

**API 키 우선순위**: 환경변수 > `{data.path}/.feed/.env` 파일.
`ante feed config set`으로 `.env`에 저장하거나, 환경변수를 직접 설정한다.

> 소스별 API 상수(base_url, tps_limit 등)는 API 스펙에 종속된 값이므로 소스 모듈에 하드코딩한다.

**설정 파일** (`{data.path}/.feed/config.toml`):

```toml
[general]
log_level = "INFO"               # DEBUG, INFO, WARNING, ERROR (stdout 출력, 디버깅용)
nice_value = 10               # 프로세스 우선순위 (높을수록 양보, 0~19)

# 수집 스케줄
[schedule]
daily_at = "16:00"            # KST, 매일 이 시각에 daily 수집 시작
backfill_at = "01:00"         # KST, backfill 미완료 시 이 시각에 재개
backfill_since = "2015-01-01" # backfill 시작 기준일 (이 날짜 이후 데이터를 수집)

# 방어 가드 — 수집을 차단하는 조건
[guard]
blocked_days = []                                # 수집 차단 요일 (예: ["sat", "sun"])
blocked_hours = ["09:00-15:30"]                  # KST, 수집 차단 시간대
pause_during_trading = true                      # true면 blocked_hours 적용

# 소스 → 거래소 라우팅 (N:N)
[routing]
data_go_kr = ["krx"]
dart = ["krx"]
# Phase 2+
# pykrx = ["krx"]
# bloomberg = ["krx", "nasdaq", "nyse"]
# yahoo = ["nasdaq", "nyse"]

# 수집 대상 정의
# 디렉토리 구조:
# - OHLCV: {data.path}/ohlcv/{timeframe}/{exchange}/{symbol}/...
# - 기타: {data.path}/{data_type}/{exchange}/{symbol}/...

[ohlcv.krx]
timeframes = ["1d"]               # DataFeed가 수집하는 타임프레임 (일봉만)
symbols = "all"                   # "all" = 전종목, 또는 ["005930", "000660", ...]

[fundamental.krx]
symbols = "all"

# [flow.krx]                      # Phase 2
# symbols = "all"

# [event.krx]                     # Phase 2
# symbols = "all"
```

### 소스-거래소 관계 (N:N)

소스와 거래소는 **다대다 관계**다. 하나의 소스가 여러 거래소에 데이터를 공급할 수 있고, 하나의 거래소가 여러 소스에서 데이터를 받을 수 있다.

```
소스 (Source)              거래소 (Exchange)
┌────────────┐            ┌──────┐
│ data.go.kr │ ──────────→│ KRX  │
│ DART       │ ──────────→│      │
│ pykrx      │ ──────────→│      │
└────────────┘            └──────┘
┌────────────┐            ┌────────┐
│ bloomberg  │ ──────────→│ KRX    │
│            │ ──────────→│ NASDAQ │
│            │ ──────────→│ NYSE   │
└────────────┘            └────────┘
```

- 소스는 데이터를 추출만 하고 **저장 위치를 알 필요 없음**
- orchestrator가 `routing` 설정을 보고 적절한 거래소 경로로 라우팅
- 새 소스나 거래소 추가 시 `config.toml`의 routing만 수정
