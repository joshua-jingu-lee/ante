# Broker Adapter 모듈 세부 설계 - KISOverseasAdapter — 해외주식 전용 (1.1 범위)

> 인덱스: [README.md](README.md)

# KISOverseasAdapter — 해외주식 전용 (1.1 범위)

> **1.1 범위**: 이 문서에서는 확장 포인트만 정의한다. 구현체는 1.1에서 작성한다.

KISBaseAdapter를 상속하여 해외주식 전용 로직을 구현할 예정이다. 구현할 때 따를 결정은 [D-024](../../decisions/D-024-kis-overseas-account.md)에 있다. 어댑터에 닿는 것은 다음과 같다.

- 주문에 넣을 거래소 코드는 어댑터가 증권사의 종목 마스터에서 찾는다.
- 지정가만 받고 시장가와 스탑은 거부한다.
- 증권사의 봉 조회를 그대로 내준다.
- 유지관리자의 실제 계좌 점검이 통과하기 전에는 실전 계좌로 열 수 없게 둔다.

아래 표는 D-024보다 먼저 쓴 요약이고, API의 값은 실제 응답으로 확인하지 않았다. 호가 단위와 모의투자 TR은 조사([Discussion #3803](https://github.com/joshua-jingu-lee/ante/discussions/3803)의 1절)와 다르며 실제 응답으로 고친다.

### 국내/해외 분리 요약

| 항목 | KISDomesticAdapter | KISOverseasAdapter |
|------|-------------------|-------------------|
| API 경로 | `/uapi/domestic-stock/v1/` | `/uapi/overseas-stock/v1/` |
| TR ID 매핑 | `TTTC0012U` (매수) 등 | `TTTT1002U` (매수) 등, **거래소별** |
| 주문 파라미터 | `ORD_DVSN`, `PDNO` (6자리) | `OVRS_EXCG_CD`, `TR_CRCY_CD`, 티커 |
| 잔고 조회 | 원화 단일 | 통화별 분리 (`wcrc_frcr_dvsn_cd`) |
| 시세 조회 | `fid_cond_mrkt_div_code: "J"` | `EXCD: "NAS"` 등 |
| 심볼 정규화 | 6자리 숫자 (`005930`) | 영문 티커 (`AAPL`) |
| 호가 단위 | 가격대별 (100/500/1000원) | $0.01 고정 |
| 모의투자 TR | `T` → `V` 접두사 | `T` → `V` 접두사 (동일 규칙) |
