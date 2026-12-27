# Treasury 모듈 세부 설계 - 일별 자산 스냅샷 (Daily Asset Snapshot)

> 인덱스: [README.md](README.md)

# 일별 자산 스냅샷 (Daily Asset Snapshot)

### 배경

자금 관리 화면 T-1(총 자산·당일 손익)과 T-2(자산 추이 차트)를 지원하려면 일별 자산 평가액의 시계열 데이터가 필요하다. 현재 `treasury_state`는 최신 상태를 덮어쓰기(`ON CONFLICT DO UPDATE`)하므로 과거 이력이 보존되지 않는다. 거래 기록만으로는 미실현 손익 변동(보유 종목 시세 변화)을 복원할 수 없어, 별도의 일별 스냅샷이 필요하다.

### 데이터 정의

테이블 정의: [`treasury_daily_snapshots`](../../architecture/generated/db-schema.md#treasury_daily_snapshots) (코드의 DDL에서 생성된다).

- `treasury_daily_snapshots.snapshot_date`: ISO 날짜 (YYYY-MM-DD, [계좌의 하루](../core/core.md#계좌의-하루)의 날짜)
- `treasury_daily_snapshots.total_asset`: ante_eval_amount + unallocated
- `treasury_daily_snapshots.ante_eval_amount`: Ante 관리 종목 평가액. 실전은 아래 「실전의 평가액」이 고른 값
- `treasury_daily_snapshots.ante_purchase_amount`: Ante 관리 종목 매입액. 고른 평가액과 같은 쪽의 값
- `treasury_daily_snapshots.unallocated`: 미할당 현금([03 「미할당의 산식」](03-treasury-model.md#미할당의-산식-3092) — 실전은 D+2 예수금에서 봇들의 가용·예약의 합을 뺀 값)
- `treasury_daily_snapshots.account_balance`: 계좌 예수금(실전은 D+2 예수금 기준, 판단 불가인 동안은 Treasury가 맞춘 값)
- `treasury_daily_snapshots.total_allocated`: 봇 할당 합계
- `treasury_daily_snapshots.bot_count`: 활성 봇 수
- `treasury_daily_snapshots.daily_pnl`: 당일 손익
- `treasury_daily_snapshots.daily_return`: 당일 수익률
- `treasury_daily_snapshots.net_trade_amount`: 당일 순매수금액
- `treasury_daily_snapshots.unrealized_pnl`: 미실현 손익

### 실전의 평가액 (#3955)

실전 계좌의 스냅샷은 `ante_eval_amount`의 후보마다 지금의 `unallocated`를 더해, 그 합이 가장 작은 양수인 쪽을 고른다. 가상 계좌는 지금의 값을 그대로 적는다. 짝은 [04 「온전한 짝과 총 노출의 입력」](04-treasury-interface.md#자산-평가-동기화-계약)이 정한다.

| 후보 | 있는 때 |
|---|---|
| 지금의 보유 평가액에서 외부 평가액을 뺀 값 | 늘 |
| 짝의 보유 평가액에서 외부 평가액을 뺀 값 | 짝이 있을 때 |
| Ante의 포지션만의 평가액 | 짝이 끝까지 오지 않은 보유의 것일 때 |

- Ante의 포지션만의 평가액은 종목마다 한 번 센다. 받은 종목은 그 종목의 받은 행의 평가액을 모두 더하고, 받지 못한 종목은 모든 봇의 내부 수량의 합에 마지막으로 받은 동기화 시세(없으면 평단)를 곱한다. 그 시세는 종목을 가진 동안 남기고, 포지션이 없어지면 다음 동기화가 지운다. 메모리에만 있어 서버를 다시 띄우면 다시 받을 때까지 평단이다. 매입액도 같은 단위로 센다.
- 짝이 있는데 양수인 후보가 없으면 지금의 값을 적는다.
- 이 프로세스에 짝이 없으면 후보는 지금의 값 하나이고, 합이 양수가 아니면 그날의 행을 쓰지 않고 경고 로그를 남긴다. 그날은 이력에 없고, 그날의 성과 필드는 남지 않는다.
- 낡은 값에 기한을 두지 않는다. 잔고의 요청이 이어서 실패한 날의 행은 마지막으로 받은 값이다.
- 다음 날의 일일 손실 한도는 고른 `total_asset`을 분모로 쓴다. 매수의 정정에도 같다.
- 성과 필드는 일일 보고가 요약에서 셈한 값 그대로라, 고른 값이 요약과 다른 날에는 같은 행의 평가액과 맞지 않을 수 있다.
- 알려진 한계: 서버를 띄운 뒤 짝이 없는 채 스냅샷의 시각이 오고 합이 양수이면, 저장돼 있던 값이 서로 다른 동기화의 것이거나 끝까지 오지 않은 보유의 것이어도 그대로 적는다.
- 알려진 한계: 보유가 끝까지 오지 않았고 Ante의 포지션만의 평가액과 `unallocated`의 합이 양수가 아니면, 받지 못한 외부 보유가 든 값이 `total_asset`에 남을 수 있다.
- 알려진 한계: 보유가 끝까지 오지 않은 날이나 보유의 요청이 실패한 날이 이어지면, 거래가 없어도 요약의 평가액과 고른 평가액의 차이가 이어지는 날마다 `daily_pnl`에 되풀이해 적힐 수 있다. `daily_return`도 그 값에서 셈한다.

### 스냅샷 생성 시점

Account 모듈의 `trading_hours_end` + 여유 시간(30분)을 기준으로 한다.

스냅샷 시각, 그 시각에 서버가 꺼져 있던 날의 한계는 일일 보고와 같다 — [trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각).

`snapshot_date`는 보고 날짜, 곧 마감 시각의 날짜다. 스냅샷 시각이 자정을 넘어도 전날 행에 쓴다.

스냅샷 시각이 자정을 넘는 계좌(23:59 마감)에서는 그 행의 자산 값(`ante_eval_amount`·`total_asset` 등)과 `daily_pnl`·`daily_return`이 실행 시각의 값으로 계산되어, 자정부터 실행 시각까지의 체결이 그 행의 `daily_pnl`에 잡히고 다음 날 행에서 반대 부호로 빠진다 — 알려진 한계, [07 「일별 성과 산식」](../trade/07-notification-events.md#일별-성과-산식).

```
DailyReportScheduler (Trade, account.trading_hours_end + 30min)
  → DailyReportEvent 발행 (성과 필드 포함: daily_pnl, daily_return, net_trade_amount, unrealized_pnl)
    → Treasury 구독 (priority 80)
      → get_summary() 호출 (자산 현황만)
      → 성과 필드는 이벤트에서 그대로 수신
      → treasury_daily_snapshots UPSERT (INSERT OR REPLACE) — 동일 날짜는 항상 덮어쓰기
```

### 동일 날짜 중복 방지

**원칙: 하나의 계좌에 대해 같은 날짜의 스냅샷은 반드시 1행만 존재한다.**

- `PRIMARY KEY (account_id, snapshot_date)`로 DB 레벨에서 유니크 보장
- `take_snapshot`은 **INSERT OR REPLACE** — 동일 날짜에 이미 스냅샷이 존재하면 최신 데이터로 덮어쓰기
- 스케줄러 재시작, 수동 재실행, 이벤트 중복 수신 등 어떤 경우에도 2행이 생기지 않음
- 덮어쓰기를 통해 늦은 체결 반영, 데이터 보정 등 상황에서도 최신 상태가 유지됨

### 일별 성과 필드

**Treasury는 성과 필드를 직접 계산하지 않는다.** DailyReportEvent에 포함된 값을 그대로 저장한다.

- 산식 정의 및 산출 주체: [trade/07-notification-events.md — DailyReportScheduler 일별 성과 산식](../trade/07-notification-events.md#일별-성과-산식)
- 수익률 기준: `ante_eval_amount` 기반 (미할당 현금 제외)
- 기간 수익률: 일별 수익률의 기하평균 `(1 + r₁) × (1 + r₂) × ... × (1 + rₙ) - 1` — 프론트엔드 계산

### 화면 연동

| 화면 | 계산 | 데이터 소스 |
|------|------|------------|
| T-1 총 자산 | 가장 최근 스냅샷의 `total_asset` | `treasury_daily_snapshots` (최신 1행) |
| T-1 당일 손익 | 최근 스냅샷의 `daily_pnl` | `treasury_daily_snapshots` (최신 1행) |
| T-1 당일 수익률 | 최근 스냅샷의 `daily_return` × 100 | `treasury_daily_snapshots` (최신 1행) |
| T-1 산정 기준일 | 최근 스냅샷의 `snapshot_date` | `treasury_daily_snapshots` (최신 1행) |
| T-2 자산 추이 | 기간별 `total_asset` 시계열 | `treasury_daily_snapshots` 조회 |
| T-2 일별 수익률 | 기간별 `daily_return` 시계열 | `treasury_daily_snapshots` 조회 |
| T-2 기간 수익률 | `daily_return` 기하평균 | 프론트엔드 계산 |

> 자금 관리 화면은 실시간 조회 없이 **가장 최근 스냅샷 기준**으로 표시한다. 장 마감 후 스냅샷이 기록되면 화면에 반영된다.

### 인터페이스

공개 메서드: `src/ante/treasury/treasury.py`의 `Treasury`(시그니처와 설명은 소스의 독스트링이 정본이다).

### 설계 결정

- 이벤트 타입 → **`DailyReportEvent` 신설**. Trade 스펙 참조.
- 비거래일 처리 → **비거래일에도 기록**. 비거래일에는 전일과 동일한 값이 기록됨. 예외로 실전 계좌에서 행을 쓰지 않는 때가 있다(위 「실전의 평가액」). 스냅샷 시각에 서버가 꺼져 있던 날은 행이 없으며, 그 한계와 다음 날의 `daily_pnl`은 [trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각)을 따른다.
- 운영 조회 실시간성 → **실시간 조회 없음**. 가장 최근 스냅샷 기준으로 표시. `get_summary()` 실시간 호출 불필요.
- 보존 정책 → **최대 5년**. 연간 ~365행 × 5년 = ~1,825행. 5년 초과 데이터는 자동 삭제.

### 조회 인터페이스

스냅샷 데이터는 CLI를 통해 외부에 제공한다.

**CLI**:

```bash
# 최근 스냅샷 조회
ante --format json treasury snapshot --account <account_id>

# 기간별 스냅샷 조회 (차트 데이터)
ante --format json treasury snapshot --from 2026-01-01 --to 2026-03-21 --account <account_id>

# 특정일 스냅샷 조회
ante --format json treasury snapshot --date 2026-03-20 --account <account_id>
```
