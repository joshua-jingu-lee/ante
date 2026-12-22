# DataFeed 모듈 세부 설계 - 장애 대응

> 인덱스: [README.md](README.md)

# 장애 대응

### 재시도 전략

**Exponential Backoff + Full Jitter**

```
delay = random(0, min(cap, base * 2^attempt))
```

- 최대 재시도: 3~5회
- 초기 대기: 1~2초
- 최대 대기: 60초

**재시도 대상 분류** (data.go.kr은 분류된 본문이 상태보다 앞선다, [05](05-data-sources.md)):

| 분류 | 조건 | 행동 |
|------|------|------|
| 재시도 가능 | HTTP 408, 429, 500, 502, 503, 504, 연결 타임아웃 | backoff 후 재시도 |
| 재시도 불가 | HTTP 400, 401, 403, 404, 422 | 즉시 스킵, 실패 로그 |
| 조건부 재시도 | HTTP 200이지만 body 파싱 실패, 빈 응답 | 1회 재시도 후 data.go.kr은 그 날짜 실패, DART는 경고를 남기고 그 분기 중단(HALT) |
| API 레벨 에러 | data.go.kr 오류 코드, DART `status` ≠ `000` | 에러 코드별 분기 (§각 소스 에러 코드 참조) |
| 수집 중단 | 일일 한도 초과 (data.go.kr 코드 22, DART 코드 020) | 체크포인트 저장 후 즉시 종료 |
| CRITICAL | 인증·권한 실패 (data.go.kr은 [05](05-data-sources.md), DART 010/901) | 수집 전체 중단, CRITICAL 로그 |

### Rate Limiting

**Token Bucket 기반 제어** (DataFeed 자체 구현, APIGateway와 별도):

| API | 제한 | 설정 |
|-----|------|------|
| data.go.kr | 30 tps, 10,000건/일 | 토큰 충전: 25/초 (여유분 확보), 일일 카운터 |
| DART | 20,000건/일 | 일일 카운터, tps는 보수적으로 10/초 |

**일일 한도 추적**: 호출 수를 카운트하여 한도의 90% 도달 시 수집 중단, 다음 날 이어서.

### 데이터 검증 (4계층)

| 계층 | 검증 항목 | 실패 시 |
|------|---------|--------|
| 전송 | HTTP 상태 코드, Content-Length | 재시도 |
| 구문 | JSON 파싱, 인코딩 정상 | 재시도 → 스킵 |
| 스키마 | 필수 필드 존재, 타입 변환 가능 | 스킵 & 에러 로그 |
| 비즈니스 | low<=open/close<=high, volume>=0, 시계열 갭 | 경고 로그, 저장 |

이 표는 레코드 검증(`transform/validate.py`)이다. 소스 응답 자체의 모양은 다음 소절을 따른다.

### 응답 모양이 기대와 다를 때

아래 셋은 재시도하지 않거나(XML 오류 본문만 1회) 그 단위(DART 분기·data.go.kr 날짜)를 저장하지 않고 끝낸다. 과거 구간 수집(backfill)의 진행 기록(checkpoint)은 그 단위 앞에서 멈춘다. 매일 수집의 진행 기록은 [07-execution-modes.md](07-execution-modes.md)·[10-checkpoints-and-reports.md](10-checkpoints-and-reports.md)를 따른다.

1. **DART `status=000`인데 `list`가 `null`**: 목록 추출(`_extract_list`)이 소스 오류(`DARTError`)를 내고 재시도하지 않는다. 분기 수집(`_fetch_quarter`)이 이를 경고로 남기고 그 분기를 HALT로 끝낸다. backfill은 다음 분기를 계속 받지만 HALT 뒤에는 진행 기록을 올리지 않는다.
2. **중첩 모양이 다름**(키는 있지만 값의 타입이 다름): data.go.kr은 성공 상태의 응답 해석(`classify_response`·`_extract_page`)이 `AttributeError`·`ValueError`를 내고 재시도하지 않는다. 그 날짜가 실행 결과의 실패(`failures`)가 되고, backfill은 다음 날짜를 계속 받지만 진행 기록을 올리지 않는다. DART는 목록 항목에 필수 컬럼이 없으면 정규화(`_normalize_and_store`)가 `ValueError`를 낸다. 이 예외는 `_fetch_quarter`가 잡지 않으므로 그 실행의 DART 수집이 그 분기에서 끝나고 실행 결과의 실패로 남는다.
3. **data.go.kr이 HTTP 200에 XML 오류 본문을 줌**: 본문 해석 실패와 같다 — 코드 `99`로 1회 재시도한 뒤 그 날짜가 실패한다. 본문 안의 키 오류 코드는 읽지 않으므로 CRITICAL 중단이 되지 않고, backfill은 날짜마다 같은 실패를 되풀이한다. 같은 응답에서 키 검증(`ante feed config check`)은 `검증 불가 (응답 형식)`이다. 이 소스가 실제로 XML로 키 오류를 주는지는 추론이며 확인하지 않았다(#2906).

### 중복 제거

- 자연키: `{symbol}:{timestamp}` (OHLCV), `{symbol}:{date}` (Fundamental)
- 수집 전: 체크포인트로 이미 수집한 날짜 건너뛰기
- 저장 시: `ParquetStore.write()`가 파티션 단위로 중복 제거
- data.go.kr 페이지네이션 경계에서 동일 레코드 중복 반환 가능 — 쓰기 전 DataFrame 내 `unique(subset=["timestamp", "symbol"])` 처리

### 날짜/시간 처리

| 항목 | 규칙 |
|------|------|
| API 요청 | KST 기준 `YYYYMMDD` 형식 |
| 내부 저장 | UTC |
| 변환 | `YYYYMMDD` (KST) → `YYYY-MM-DD 00:00:00 UTC` (일봉이므로 시각은 00:00) |
| 타임존 | `Asia/Seoul` (UTC+9, 서머타임 없음) |
