# data.go.kr 금융위원회_주식시세정보 API 레퍼런스

> 원본: 공공데이터 오픈API 활용가이드 — 금융위원회_주식시세정보 (PDF)
>
> 2026-12-17 명세 수정으로 서비스와 오퍼레이션 이름에 `_V3`가 붙고 경로가 바뀌었다. V3 경로와 아래 표본은 2026-12-20에 포털 승인 상세와 미리보기로 확인했다(#3710).

## 서비스 개요

| 항목 | 값 |
|------|-----|
| API명(영문) | `GetStockSecuritiesInfoService_V3` |
| API명(국문) | 금융위원회_주식시세정보 |
| 서비스 URL | `https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V3` |
| 구 서비스 URL | `https://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService` (HTTP 400과 `12`, 정확한 폐기일은 확인하지 못했다) |
| 인증 | serviceKey (공공데이터포털 인증키) |
| 인터페이스 | REST (GET) |
| 응답 형식 | XML (기본), JSON 선택 가능 |
| 데이터 갱신주기 | 일 1회 |
| 서비스 시작일 | 2021-11-16 |

## 상세기능 목록

| 번호 | 상세기능명(영문) | 상세기능명(국문) | Blind 사용 여부 |
|------|------------|------------|:-----------:|
| 1 | `getStockPriceInfo_V3` | 주식시세 | **O** (Phase 1 핵심) |
| 2 | `getPreemptiveRightCertificatePriceInfo` | 신주인수권증서시세 | X |
| 3 | `getSecuritiesPriceInfo` | 수익증권시세 | X (ETF 전략 도입 시 재검토) |
| 4 | `getPreemptiveRightSecuritiesPriceInfo` | 신주인수권증권시세 | X |

---

## 1. 주식시세 (`getStockPriceInfo_V3`) — Phase 1 핵심

### 엔드포인트

```
GET https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V3/getStockPriceInfo_V3
```

한도: 초당 30건(활용가이드), 일일 개발계정 10,000건·운영계정 100,000건(FAQ).

### 제약

| 항목 | 값 |
|------|-----|
| 초당 최대 트랜잭션 | 30 tps |
| 평균 응답 시간 | 500 ms |
| 최대 메시지 사이즈 | 4000 byte |

### 요청 파라미터

#### 필수 (항목구분 = 1)

| 파라미터 | 국문 | 크기 | 설명 | 샘플 |
|---------|------|:---:|------|------|
| `serviceKey` | 서비스키 | 400 | 공공데이터포털 인증키 | — |
| `numOfRows` | 한 페이지 결과 수 | 4 | 페이지당 행 수 | `1000` |
| `pageNo` | 페이지 번호 | 4 | 페이지 번호 | `1` |
| `resultType` | 결과형식 | 4 | `xml` 또는 `json` (기본: xml) | `json` |

#### 옵션 (항목구분 = 0) — 주요 필터

| 파라미터 | 국문 | 크기 | 설명 | 샘플 |
|---------|------|:---:|------|------|
| `basDt` | 기준일자 | 8 | 일치 검색 (YYYYMMDD) | `20220919` |
| `beginBasDt` | 기준일자 | 8 | 기준일자 >= 검색값 | `20220919` |
| `endBasDt` | 기준일자 | 8 | 기준일자 < 검색값 | `20220919` |
| `likeBasDt` | 기준일자 | 8 | 기준일자 LIKE 검색 | `20220919` |
| `likeSrtnCd` | 단축코드 | 9 | 단축코드 LIKE 검색 | `900110` |
| `isinCd` | ISIN코드 | 12 | ISIN코드 일치 검색 | `HK0000057197` |
| `likeIsinCd` | ISIN코드 | 12 | ISIN코드 LIKE 검색 | `HK0000057198` |
| `itmsNm` | 종목명 | 120 | 종목명 일치 검색 | `이스트아시아홀딩스` |
| `likeItmsNm` | 종목명 | 120 | 종목명 LIKE 검색 | `이스트아시아홀딩스` |
| `mrktCls` | 시장구분 | 40 | `KOSPI` / `KOSDAQ` / `KONEX` | `KOSDAQ` |

#### 옵션 — 범위 필터

| 파라미터 | 국문 | 크기 | 설명 |
|---------|------|:---:|------|
| `beginVs` / `endVs` | 대비 | 10 | 전일 대비 등락 범위 |
| `beginFltRt` / `endFltRt` | 등락률 | 11 | 등락률 범위 |
| `beginTrqu` / `endTrqu` | 거래량 | 12 | 거래량 범위 |
| `beginTrPrc` / `endTrPrc` | 거래대금 | 21 | 거래대금 범위 |
| `beginLstgStCnt` / `endLstgStCnt` | 상장주식수 | 15 | 상장주식수 범위 |
| `beginMrktTotAmt` / `endMrktTotAmt` | 시가총액 | 21 | 시가총액 범위 |

### 응답 필드

#### 헤더

| 필드 | 국문 | 설명 |
|------|------|------|
| `resultCode` | 결과코드 | `00` = 정상 |
| `resultMsg` | 결과메시지 | `NORMAL SERVICE.` |

#### 페이징

| 필드 | 국문 | 설명 |
|------|------|------|
| `numOfRows` | 한 페이지 결과 수 | 요청한 페이지 크기 |
| `pageNo` | 페이지 번호 | 현재 페이지 |
| `totalCount` | 전체 결과 수 | 전체 레코드 수 |

#### 데이터 (item)

| 필드 | 국문 | 크기 | 설명 | Ante 매핑 |
|------|------|:---:|------|----------|
| `basDt` | 기준일자 | 8 | YYYYMMDD | `timestamp` (OHLCV) / `date` (FUNDAMENTAL) |
| `srtnCd` | 단축코드 | 9 | 6자리 종목코드 | `symbol` |
| `isinCd` | ISIN코드 | 12 | 국제 고유번호 | 메타데이터 참조용 |
| `itmsNm` | 종목명 | 120 | 종목 명칭 | 메타데이터 참조용 |
| `mrktCtg` | 시장구분 | 40 | KOSPI/KOSDAQ/KONEX | 메타데이터 참조용 |
| `clpr` | 종가 | 12 | 정규시장 최종가격 | `close` (Float64) |
| `vs` | 대비 | 10 | 전일 대비 등락 | — (계산 가능) |
| `fltRt` | 등락률 | 11 | 전일 대비 등락 비율 | — (계산 가능) |
| `mkp` | 시가 | 12 | 정규시장 최초가격 | `open` (Float64) |
| `hipr` | 고가 | 12 | 하루 중 최고가 | `high` (Float64) |
| `lopr` | 저가 | 12 | 하루 중 최저가 | `low` (Float64) |
| `trqu` | 거래량 | 12 | 체결수량 누적합계 | `volume` (Int64) |
| `trPrc` | 거래대금 | 21 | 체결가격*체결수량 누적합계 | `amount` (Int64) |
| `lstgStCnt` | 상장주식수 | 15 | 종목 상장주식수 | `shares_listed` (Int64, FUNDAMENTAL) |
| `mrktTotAmt` | 시가총액 | 21 | 종가*상장주식수 | `market_cap` (Int64, FUNDAMENTAL) |

### 요청/응답 예제

**요청:**
```
GET /1160100/GetStockSecuritiesInfoService_V3/getStockPriceInfo_V3
    serviceKey=인증키  numOfRows=1  pageNo=1  resultType=json  basDt=20261217
```

**응답 (JSON, 2026-12-20 미리보기 표본):** 페이지 정보는 숫자, 종목 필드는 모두 문자열이다.
```json
{
  "response": {
    "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
    "body": {
      "numOfRows": 1, "pageNo": 1, "totalCount": 2879,
      "items": {"item": [
        {"basDt":"20261217","srtnCd":"900110","isinCd":"HK0000057197","itmsNm":"딥커머스","mrktCtg":"KOSDAQ","clpr":"3760","vs":"10","fltRt":".27","mkp":"3810","hipr":"3820","lopr":"3600","trqu":"9100","trPrc":"33657515","lstgStCnt":"11062278","mrktTotAmt":"41594165280"}
      ]}
    }
  }
}
```

**응답 (XML):**
```xml
<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<response>
  <header>
    <resultCode>00</resultCode>
    <resultMsg>NORMAL SERVICE.</resultMsg>
  </header>
  <body>
    <numOfRows>1</numOfRows>
    <pageNo>1</pageNo>
    <totalCount>1713576</totalCount>
    <items>
      <item>
        <basDt>20220919</basDt>
        <srtnCd>900110</srtnCd>
        <isinCd>HK0000057197</isinCd>
        <itmsNm>이스트아시아홀딩스</itmsNm>
        <mrktCtg>KOSDAQ</mrktCtg>
        <clpr>167</clpr>
        <vs>-8</vs>
        <fltRt>-4.57</fltRt>
        <mkp>173</mkp>
        <hipr>176</hipr>
        <lopr>167</lopr>
        <trqu>2788311</trqu>
        <trPrc>475708047</trPrc>
        <lstgStCnt>219932050</lstgStCnt>
        <mrktTotAmt>36728652350</mrktTotAmt>
      </item>
    </items>
  </body>
</response>
```

---

## Blind 수집 전략 메모

- **날짜별 전종목 조회** 방식 (`basDt` 파라미터) 사용
  - 1일 = ~2,400건 (KOSPI+KOSDAQ) → 약 3페이지 (numOfRows=1000)
  - 10년치(~2,450영업일) → ~7,350 API 호출 → 일일 한도(10,000건) 내
- 단일 호출로 OHLCV(6개) + 거래대금 + 시가총액 + 상장주식수 동시 확보
- `resultType=json` 사용 권장 (파싱 편의)
- 종목 필드 값은 **문자열**이므로 숫자 변환 필요(페이지 정보는 숫자)

---

## 에러 코드

오류 본문은 두 형식이다. 기존 형식은 `response.header`의 `resultCode`·`resultMsg`, 게이트웨이 형식은 `OpenAPI_ServiceResponse.cmmMsgHeader`의 `returnReasonCode`·`errMsg`·`returnAuthMsg`다. 두 형식 모두 숫자 코드가 문자열로 온다. 오류는 HTTP 200만이 아니라 4xx 상태로도 온다.

### 실측한 오류 (2026-12-20)

| 주소 | serviceKey | HTTP | returnReasonCode | errMsg | returnAuthMsg |
|---|---|---|---|---|---|
| 구 주소 | 생략 또는 테스트용 무효 값 | 400 | `"12"` | `NO_OPENAPI_SERVICE_ERROR` | 해당 오픈API 서비스가 없거나 폐기됨 |
| V3 | 생략 | 401 | `"20"` | `SERVICE_KEY_IS_NULL` | 서비스 접근거부 |
| V3 | 테스트용 무효 값 | 403 | `"30"` | `SERVICE_KEY_IS_NOT_REGISTERED_ERROR` | 등록되지 않은 서비스키 |

세 경우 모두 `application/json`이다. HTTP 403만으로 활용신청 미승인이라고 판단할 수 없다.

```json
{"OpenAPI_ServiceResponse":{"cmmMsgHeader":{"errMsg":"SERVICE_KEY_IS_NOT_REGISTERED_ERROR","returnAuthMsg":"등록되지 않은 서비스키","returnReasonCode":"30"}}}
```

### 포털 코드와 가이드 메시지

포털 상세 페이지의 「오픈API 에러코드 안내」의 코드와 활용가이드의 게이트웨이 메시지는 이름이 다르다. 코드가 같은 칸은 같은 오류다. `20`은 게이트웨이에서 누락(`SERVICE_KEY_IS_NULL`)과 권한(`PERMISSION_DENIED`·`SERVICE_ACCESS_DENIED_ERROR`)을 함께 쓴다. 실측하지 않은 행은 문서에 근거한다.

| 코드 | 포털 오류명 | 가이드 메시지 | 설명 |
|:---:|-------|------|------|
| 01 | APPLICATION_ERROR | — | 어플리케이션 에러 |
| 04 | — | — | HTTP 에러 |
| 05 | — | — | 서비스 연결 실패 |
| 10 | INVALID_REQUEST_PARAMETER_ERROR | — | 잘못된 요청 파라미터 |
| 12 | NO_OPENAPI_SERVICE_ERROR | `API not found` | 서비스 없거나 폐기됨 |
| 20 | SERVICE_ACCESS_DENIED_ERROR | — | 서비스 접근거부 |
| 22 | LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR | `API token quota exceeded` | 일일 요청 한도 초과 |
| 23 | — | `API rate limit exceeded` | 초당 요청 한도 초과 |
| 29 | — | — | IP 차단 |
| 30 | SERVICE_KEY_IS_NOT_REGISTERED_ERROR | — | 등록되지 않은 서비스키 |
| 31 | DEADLINE_HAS_EXPIRED_ERROR | — | 기한 만료된 서비스키 |
| 32 | UNREGISTERED_IP_ERROR | — | 등록되지 않은 IP |
| 99 | UNKNOWN_ERROR | `Unexpected error` | 기타 에러 |

코드와 짝짓지 않은 가이드 메시지: `Unauthorized`(인증 실패), `Forbidden`(접근 권한), `Error forwarding request to backend server`·`Error receiving response from backend server`(백엔드 일시 오류). Ante의 수집기는 이 메시지를 완전 일치로만 분류한다.
