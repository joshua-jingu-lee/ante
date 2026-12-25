# DataFeed 모듈 세부 설계 - 데이터 소스

> 인덱스: [README.md](README.md)

# 데이터 소스

### data.go.kr — Phase 1 주력

`getStockPriceInfo_V3` 단일 호출로 OHLCV + 거래대금 + 시가총액 + 상장주식수를 동시 확보.

> API 레퍼런스: [docs/references/external-apis/data-go-kr-stock-price-api.md](../../references/external-apis/data-go-kr-stock-price-api.md)

| 제약 | 값 |
|------|-----|
| 일일 호출 한도 | 10,000건 |
| 초당 트랜잭션 | 30 tps |
| 평균 응답 시간 | 500ms |
| 데이터 갱신 | 영업일 D+1, 오후 1시 이후 |
| 서비스 시작일 | 2021-11-16 (이전 데이터는 API에서 제공하지 않을 수 있음) |
| 수집 방식 | 날짜별 전종목 조회 (`basDt` 파라미터) |

**요청 규격:**
- 엔드포인트: `GET /1160100/GetStockSecuritiesInfoService_V3/getStockPriceInfo_V3`
- 필수 파라미터: `serviceKey`, `numOfRows=1000`, `pageNo`, `resultType=json`
- 날짜 필터: `basDt=YYYYMMDD` (일치 검색)

**응답 필드 → Ante 매핑:**

| API 필드 | 국문 | Ante 매핑 | 대상 스키마 |
|----------|------|----------|-----------|
| `basDt` | 기준일자 | `timestamp` / `date` | OHLCV / FUNDAMENTAL |
| `srtnCd` | 단축코드 | `symbol` | 공통 |
| `mkp` | 시가 | `open` (Float64) | OHLCV |
| `hipr` | 고가 | `high` (Float64) | OHLCV |
| `lopr` | 저가 | `low` (Float64) | OHLCV |
| `clpr` | 종가 | `close` (Float64) | OHLCV |
| `trqu` | 거래량 | `volume` (Int64) | OHLCV |
| `trPrc` | 거래대금 | `amount` (Int64) | OHLCV |
| `lstgStCnt` | 상장주식수 | `shares_listed` (Int64) | FUNDAMENTAL |
| `mrktTotAmt` | 시가총액 | `market_cap` (Int64) | FUNDAMENTAL |
| `itmsNm` | 종목명 | `name` | INSTRUMENTS |
| `mrktCtg` | 시장구분 | `market` | INSTRUMENTS |

> 숫자 타입 변환은 DataGoKrNormalizer가 맡는다.

**에러 응답 처리**: HTTP 상태와 본문을 함께 해석하며 오류 상태에서도 본문을 먼저 읽는다. 본문은 두 형식이다 — `response.header`(`resultCode`·`resultMsg`)와 게이트웨이의 `OpenAPI_ServiceResponse.cmmMsgHeader`(`returnReasonCode`·`errMsg`·`returnAuthMsg`). 분류 표에 있는 오류 코드가 HTTP 상태보다 앞서고, 오류 상태의 `00`은 성공이 아니다. 한도는 일일 한도(`22`)와 속도 제한(`23`)으로 나뉜다. 판정의 정본은 `data_go_kr.py`의 분류 표다.

**에러 코드:**

| 코드 | 메시지 | 행동 |
|:---:|-------|------|
| 00 | NORMAL SERVICE | 정상 |
| 10 | INVALID_REQUEST_PARAMETER_ERROR | 재시도 불가, 파라미터 점검 |
| 12 | NO_OPENAPI_SERVICE_ERROR | 재시도 불가, 서비스 폐기 확인. 구 주소의 400과 함께 온다 |
| 22 | LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR | 일일 한도 초과 → 수집 중단. HTTP 429보다 앞선다 |
| 23 | API rate limit exceeded | 속도 제한, 백오프 재시도 |
| 30 | SERVICE_KEY_IS_NOT_REGISTERED_ERROR | 재시도 불가, 키 확인 → CRITICAL |
| 31 | DEADLINE_HAS_EXPIRED_ERROR | 키 갱신 필요 → CRITICAL |
| 99 | UNKNOWN_ERROR | 1회 재시도 후 스킵 |

**서비스키 이중 인코딩 방지**: 디코딩된(원본) 키를 사용하고 라이브러리의 자동 인코딩에 맡긴다.

### DART OpenAPI — 재무제표

> API 레퍼런스: [docs/references/external-apis/dart-openapi.md](../../references/external-apis/dart-openapi.md)

| 제약 | 값 |
|------|-----|
| 인증 | API 인증키 (`crtfc_key`, 40자리) |
| 일일 호출 한도 | 20,000건 |
| 응답 형식 | JSON / XML 선택 가능 |
| 데이터 범위 | 2015년 이후 (XBRL 의무 공시 이후) |
| 선행 작업 | 고유번호(corp_code) 매핑 파일 다운로드 필수 → `{data.path}/.feed/dart_corp_codes.json`에 캐싱 |

**사용 API:**

| API | 엔드포인트 | 용도 | Phase |
|-----|----------|------|:-----:|
| 고유번호 | `corpCode.xml` | corp_code ↔ stock_code 매핑 (ZIP 바이너리 응답) | 1 |
| 공시검색 | `list.json` | 보고서별 접수일자(`rcept_dt`) 조회. Phase 1은 부르지 않는다 — 접수일은 `fnlttMultiAcnt` 응답 각 행의 `rcept_no` 앞 8자리 | 2 |
| 다중회사 주요계정 | `fnlttMultiAcnt.json` | 순이익, 자본총계 등 (최대 **100개 회사**씩 묶어 호출) | 1 |
| 단일회사 전체 재무제표 | `fnlttSinglAcntAll.json` | 상세 계정과목 (필요 시) | 2 |
| 단일회사 주요 재무지표 | `fnlttSinglIndx.json` | ROE, 부채비율 등 (**2023 3Q 이후**만 제공) | 2 |

**보고서 코드 (`reprt_code`):**

| 코드 | 보고서 |
|:---:|--------|
| `11013` | 1분기보고서 |
| `11012` | 반기보고서 |
| `11014` | 3분기보고서 |
| `11011` | 사업보고서 (연간) |

**연결/개별 재무제표 구분 (`fs_div`):**
- `CFS`: 연결재무제표 (우선 사용)
- `OFS`: 개별재무제표 (연결이 없는 경우 대체)

**수집 순서:**
1. 고유번호 ZIP 다운로드 → `stock_code` 비어있는 비상장사 필터링 → corp_code ↔ stock_code 매핑 테이블 구축
2. 다중회사 주요계정(`fnlttMultiAcnt`) → 100개씩 묶어 순이익, 자본총계, 매출액, 부채총계 수집. 각 행의 접수번호 `rcept_no` 앞 8자리(`YYYYMMDD`)가 접수일이며, 정규화가 이를 `available_date`로 채운다 (look-ahead bias 방지)

**추출 대상 계정 (`account_nm`):**

| 계정명 | 재무제표 구분 (`sj_div`) | 용도 |
|--------|:---:|------|
| 당기순이익 | IS (손익계산서) | PER, EPS 계산 |
| 자본총계 | BS (재무상태표) | PBR, BPS 계산 |
| 매출액 | IS (손익계산서) | `revenue` (FUNDAMENTAL 스키마) |
| 부채총계 | BS (재무상태표) | `debt_to_equity` 계산 |

**벌크 수집 산출:**

| 방식 | 산출 | 소요 |
|------|------|------|
| 단일회사 API | ~2,400종목 × 11년 × 4분기 = **105,600건** | ~6일 (20,000건/일) |
| 다중회사 API (100개 묶음) | 105,600 / 100 = **1,056건** | **1일 완료 가능** |

> 다중회사 API 사용 시 응답 크기가 커질 수 있으므로 타임아웃에 주의한다.

**PER/PBR/EPS/BPS/ROE/부채비율 계산** (data.go.kr 시가총액·상장주식수 + DART 재무제표):
```
PER = 시가총액 / 당기순이익
PBR = 시가총액 / 자본총계
EPS = 당기순이익 / 상장주식수
BPS = 자본총계 / 상장주식수
ROE = 당기순이익 / 자본총계
부채비율 = 부채총계 / 자본총계
```

> point-in-time 원칙: 분기 재무를 공시 전의 일별 행에 쓰지 않으려고, DART 행의 `date`가 아니라 아래 「지표 계산 규칙」의 결합 키로 일별 행에 결합한다. 결합 키에 쓰는 `available_date`는 DART 정규화가 접수번호 `rcept_no`로 채우는 열이다.

**지표 계산 규칙:**

- 계산기는 `source`가 `data_go_kr`인 행(이하 일별 행)의 `market_cap`(시가총액)·`shares_listed`(상장주식수)와 `source`가 `dart`인 행(이하 분기 행)의 `net_income`(당기순이익)·`total_equity`(자본총계)·`total_debt`(부채총계)를 as-of 결합해 위 지표를 계산하고, 계산한 지표를 일별 행에 기록한다.
- 일별 행마다, 결합 키가 그 행의 `date` 이하(같은 날 포함)인 분기 행 가운데 결합 키가 가장 늦은 행 하나의 `net_income`·`total_equity`·`total_debt`를 계산에 쓴다. 그 행에서 null인 값을 다른 분기 행의 값으로 채우지 않는다.
- 계산기는 일별 행을 다시 쓸 때 `FUNDAMENTAL_SCHEMA`(`ante.data.schemas`)에 있는 열만 남긴다. 그래서 결합에 쓴 분기 행의 `net_income`이 계산한 지표와 함께 일별 행에 그대로 기록되고, `total_equity`·`total_debt`는 일별 행에 기록되지 않는다. 다시 쓴 일별 행 가운데 결합한 분기 행이 없거나 그 행의 `net_income`이 null인 행은 `net_income`이 null이다. fundamental의 natural key는 `(date, source)`라([04-schema.md](04-schema.md)) `date`가 같은 일별 행과 분기 행은 서로 다른 행으로 남는다.
- 분기 행의 결합 키는 `available_date`다. `available_date`가 null이거나 열이 없으면 `date`에 일수를 더한 날이며, 일수는 `date`의 월이 3·6·9월이면 45일, 12월이면 90일이다. 이 둘로 결합 키가 정해지지 않는 분기 행은 결합하지 않는다.
- 알려진 한계(#2627): 분기 행의 `date`는 사업연도(`bsns_year`)와 `reprt_code`마다 고정된 달(3·6·9·12월)로 정한 말일이라, 12월 결산이 아닌 회사의 실제 회계기간의 끝과 다를 수 있다. `available_date`가 없으면 결합 키도 이 `date`로 정해진다.
- TTM(최근 4분기 합산)이나 연환산을 하지 않는다.
- 분모가 0이거나 null이면 그 지표는 null이다.

**에러 코드:**

| 코드 | 메시지 | 행동 |
|:---:|-------|------|
| `000` | 정상 | — |
| `010` | 등록되지 않은 키 | 재시도 불가 → CRITICAL |
| `013` | 조회된 데이터 없음 | 정상 처리 (해당 기간 데이터 없음) |
| `020` | 요청 제한 초과 | 일일 한도 → 수집 중단 |
| `021` | 조회 가능 회사 개수 초과 | 배치 크기 100 초과 → 구현 버그 |
| `100` | 부적절한 필드 값 | 재시도 불가, 파라미터 점검 |
| `800` | 시스템 점검 중 | 재시도 가능, backoff |
| `900` | 정의되지 않은 오류 | 1회 재시도 후 스킵 |
| `901` | 개인정보 보유기간 만료 | 계정 재인증 필요 → CRITICAL |

### pykrx — 백업 / Phase 2

| 역할 | 설명 |
|------|------|
| 백업 | data.go.kr 장애 시 OHLCV 대체 수집 |
| Phase 2 전용 | 수급(투자자별 매매, 공매도), 외국인 지분 — 대안 없음 |

> 비공식 스크래핑이므로 주 소스로 의존하지 않는다.
