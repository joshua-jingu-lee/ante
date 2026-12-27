# DataFeed 모듈 세부 설계 - CLI

> 인덱스: [README.md](README.md)

# CLI

Ante CLI의 `feed` 서브커맨드로 제공된다.
CLI 명령 시그니처의 SSOT는
[cli/03-commands.md](../cli/03-commands.md#ante-feed--데이터-피드-datafeed)다. 이 문서는
DataFeed 작업별 동작만 설명한다.

### `ante feed init [data_path]`

Ante 데이터 저장소에 DataFeed 운영 디렉토리를 초기화한다.
`data_path`를 생략하면 Config resolver가 정규화한 `data.path`를 사용한다.
명시적 `data_path` 또는 `--data-path`는 해당 feed 작업 대상만 바꾸며 Ante 인스턴스의
`config_dir` 자체를 바꾸지 않는다.

**동작:**
1. `{data_path}/.feed/` 디렉토리 생성
2. `{data_path}/.feed/config.toml` 기본 설정 파일 생성
3. `{data_path}/.feed/checkpoints/` 디렉토리 생성
4. `{data_path}/.feed/reports/` 디렉토리 생성
5. API 키 설정 안내 출력

**출력 예시:**
```
$ ante feed init /path/to/ante/data

Created /path/to/ante/data/.feed/config.toml
Created /path/to/ante/data/.feed/checkpoints/
Created /path/to/ante/data/.feed/reports/

──────────────────────────────────────────────────
API 키 설정이 필요합니다.

DataFeed은 공공 데이터 API를 통해 시세·재무 데이터를 수집합니다.
각 API를 사용하려면 해당 서비스에서 발급받은 인증키를 등록해야 합니다.

  ANTE_DATAGOKR_API_KEY  data.go.kr 공공데이터포털 서비스키
                          발급: https://www.data.go.kr → 마이페이지 → 인증키 발급

  ANTE_DART_API_KEY      금융감독원 DART OpenAPI 인증키
                          발급: https://opendart.fss.or.kr → 인증키 신청

설정:
  ante feed config set ANTE_DATAGOKR_API_KEY your_key_here
  ante feed config set ANTE_DART_API_KEY your_key_here

확인:
  ante feed config check

환경변수가 설정되어 있으면 .env 파일보다 우선합니다.
──────────────────────────────────────────────────
```

### `ante feed start`

내장 스케줄러로 backfill/daily를 자동 실행하는 상주 프로세스.

### `ante feed run backfill`

Backfill을 1회 실행 후 종료. 외부 스케줄러 또는 수동 실행용.

### `ante feed run daily`

Daily 수집을 1회 실행 후 종료.

### `ante feed status`

수집 상태 조회. 체크포인트 현황, 최근 리포트 요약.

### `ante feed config set <KEY> <VALUE>`

API 키 등 설정값을 `{data.path}/.feed/.env`에 저장한다.

**동작:**
1. `{data.path}/.feed/.env` 파일이 없으면 생성
2. 해당 KEY가 이미 존재하면 값을 덮어쓰기
3. 바뀐 내용을 같은 디렉터리의 `0600` 임시 파일에 쓰고 원자 교체한다 (소유자만 읽기/쓰기). 실패하면 기존 파일은 바뀌지 않는다

**사용 예시:**
```
$ ante feed config set ANTE_DATAGOKR_API_KEY abc123def456
Saved ANTE_DATAGOKR_API_KEY to /path/to/ante/data/.feed/.env

$ ante feed config set ANTE_DART_API_KEY xyz789
Saved ANTE_DART_API_KEY to /path/to/ante/data/.feed/.env
```

지원 키: `src/ante/feed/config.py`의 `API_KEYS`(소스가 정본이다).

**우선순위**: 환경변수 > `.feed/.env`. 환경변수가 설정되어 있으면 `.env` 값보다 우선한다.

### `ante feed config list`

등록된 설정값 목록을 마스킹하여 표시한다.

**동작:**
1. `.feed/.env` 및 환경변수에서 키 로드 (우선순위 적용)
2. 각 키의 값을 마스킹하여 출력 (앞 3자 + `***` + 뒤 3자)
3. 미설정 키는 `(미설정)`으로 표시

**출력 예시:**
```
$ ante feed config list

  ANTE_DATAGOKR_API_KEY  abc***456  (source: .env)
  ANTE_DART_API_KEY      xyz***789  (source: env)

$ ante feed config list

  ANTE_DATAGOKR_API_KEY  (미설정)
  ANTE_DART_API_KEY      abc***789  (source: .env)
```

### `ante feed config check`

등록된 API 키의 존재 여부와 유효성을 확인한다.

**동작:**
1. `.feed/.env` 및 환경변수에서 키 로드 (우선순위 적용)
2. 각 키의 존재 여부 확인
3. 키가 존재하면 해당 API에 경량 요청을 보내 유효성을 **3-state**로 검증한다:
   - `✓ 유효` — 키가 API에 수락됨 (DART `000`/`013`, data.go.kr `00` 등).
   - `✗ 인증 실패` — 인증 거부 (DART `010`/`011`/`012`, data.go.kr `30`/`31`과
     게이트웨이 `20`(누락·권한)).
   - `? 검증 불가 (네트워크)` — 네트워크 예외·타임아웃·HTTP 오류 상태(4xx·5xx,
     본문과 무관)로 검증을 완료하지 못함. offline 환경에서도 hang/실패 없이
     graceful하게 이 상태로 떨어진다. data.go.kr의 명시적 인증·권한 오류는 이
     규칙보다 앞선다(DART는 그대로).
   - `? 검증 불가 (응답 형식)` — 오류 상태가 아닌 응답의 본문이 JSON으로 해석되지
     않거나(인코딩 오류 포함) 최상위가 객체가 아니어서(빈 본문 포함) 검증을
     완료하지 못함. 실행 오류로 끝나지 않고 다른 키의 결과와 함께 보고된다.
4. 미설정 키는 검증을 생략한다 (`✗ 미설정`만 표시).

`--format json` 출력은 각 키에 대해 `set`/`source`에 더해 `valid`(`true`/
`false`/`null`)와 `detail`(인증 실패·검증 불가 사유, 그 외 `null`) 필드를
포함한다. 미설정 키의 `valid`는 `null`이다. 검증 불가의 `detail`은
`검증 불가 (네트워크): ` 또는 `검증 불가 (응답 형식): `으로 시작한다. 응답 형식의
사유는 `JSON이 아닌 응답` 또는 `객체가 아닌 응답: <타입 이름>`이며 응답 본문은
싣지 않는다. data.go.kr의 누락·미등록·만료·권한의 구분은 `detail`에만 싣는다.

객체이지만 기대한 키가 없거나 안쪽 모양이 다른 응답은 이 검사의 범위 밖이다
(#2906). 지금은 기대한 키가 없는 객체를 두 소스 모두 `✓ 유효`로 보고,
data.go.kr은 `response`나 `header`의 값이 객체가 아니면 실행 오류로 끝난다.

**출력 예시:**
```
$ ante feed config check

API Key Status
──────────────────────────────────────────────────
  ANTE_DATAGOKR_API_KEY  ✓ 설정됨 (source: .env)  ✓ 유효
  ANTE_DART_API_KEY      ✓ 설정됨 (source: env)   ✓ 유효
──────────────────────────────────────────────────

$ ante feed config check

API Key Status
──────────────────────────────────────────────────
  ANTE_DATAGOKR_API_KEY  ✗ 미설정
  ANTE_DART_API_KEY      ✓ 설정됨 (source: .env)  ✗ 인증 실패
──────────────────────────────────────────────────
설정: ante feed config set <KEY> <VALUE>

$ ante feed config check   # offline / 네트워크 불가

API Key Status
──────────────────────────────────────────────────
  ANTE_DATAGOKR_API_KEY  ✓ 설정됨 (source: .env)  ? 검증 불가 (네트워크)
  ANTE_DART_API_KEY      ✓ 설정됨 (source: env)   ? 검증 불가 (네트워크)
──────────────────────────────────────────────────
```

### `ante feed inject <path> --symbol <종목> [--exchange <거래소>] [--timeframe <주기>] [--source <소스>]`

외부 파일(CSV 등)에서 과거 데이터를 수동 주입한다. DataStore의 ParquetStore를 통해 저장하며, 쓰기 소유권 규칙을 따른다.

**동작:**
1. 타임프레임, 거래소, 종목의 차례로 확인한다. 파일을 읽기 전이다
   - 거래소(`--exchange`, 기본값 `KRX`)가 [어휘](../core/core.md#canonical-exchange-vocabulary)의 값이 아니면 `FEED_INJECT_INVALID_EXCHANGE`로 거부한다
   - 종목이 `KRX`에서 여섯 자리 숫자가 아니면 `FEED_INJECT_INVALID_SYMBOL`로 거부한다. `US`에서 [꼴](../core/core.md#krx-symbol-shape)이 다르면 같은 코드다. 다른 거래소에서는 비었거나, 앞뒤에 공백이 있거나, 화면에 찍히지 않는 문자가 들었거나, 이름이 255바이트를 넘거나, 저장소가 경로로 받지 않는 값을 같은 코드로 거부한다
2. CSV 파일 로드
3. Normalizer로 스키마 정규화 (YahooNormalizer, DefaultNormalizer 등 `--source`에 따라 선택)
4. 4계층 검증 (validate.py)
5. ParquetStore.write()로 그 거래소의 경로에 저장

옵션: [CLI 레퍼런스의 `ante feed inject`](../../../guide/cli.md#ante-feed-inject) (코드에서 생성된다).

**한계:** `data list`, `data info`, `data validate`, `data delete`와 보존 정리는 봉을 `KRX`의 것만 다룬다. 다른 거래소에 주입한 봉은 `data storage`의 용량에는 든다. 잘못 넣은 봉은 같은 시각의 봉을 다시 주입하면 덮이고, 통째로 지우려면 텍스트 출력의 `Written to`에 나온 디렉터리를 지운다.

**출력 예시:**
```
$ ante feed inject samsung_2024.csv --symbol 005930

Loaded 245 rows from samsung_2024.csv
Normalized: source=external, schema=OHLCV
Validated: 245 rows passed
Written to ohlcv/1d/KRX/005930/

Injected 245 rows for 005930 (1d)
```
