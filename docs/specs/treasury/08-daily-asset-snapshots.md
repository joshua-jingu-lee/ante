# Treasury 모듈 세부 설계 - 일별 자산 스냅샷 (Daily Asset Snapshot)

> 인덱스: [README.md](README.md)

# 일별 자산 스냅샷 (Daily Asset Snapshot)

### 배경

자금 관리 화면 T-1(총 자산·당일 손익)과 T-2(자산 추이 차트)를 지원하려면 일별 자산 평가액의 시계열 데이터가 필요하다. 현재 `treasury_state`는 최신 상태를 덮어쓰기(`ON CONFLICT DO UPDATE`)하므로 과거 이력이 보존되지 않는다. 거래 기록만으로는 미실현 손익 변동(보유 종목 시세 변화)을 복원할 수 없어, 별도의 일별 스냅샷이 필요하다.

### 데이터 정의

테이블 정의: [`treasury_daily_snapshots`](../../architecture/generated/db-schema.md#treasury_daily_snapshots) (코드의 DDL에서 생성된다).

- `treasury_daily_snapshots.snapshot_date`: ISO 날짜 (YYYY-MM-DD, KST 기준)
- `treasury_daily_snapshots.total_asset`: ante_eval_amount + unallocated
- `treasury_daily_snapshots.ante_eval_amount`: Ante 관리 종목 평가액
- `treasury_daily_snapshots.ante_purchase_amount`: Ante 관리 종목 매입액
- `treasury_daily_snapshots.unallocated`: 미할당 현금([03 「미할당의 산식」](03-treasury-model.md#미할당의-산식-3092) — 실전은 D+2 예수금에서 봇들의 가용·예약의 합을 뺀 값)
- `treasury_daily_snapshots.account_balance`: 계좌 예수금(실전은 D+2 예수금 기준, 판단 불가인 동안은 Treasury가 맞춘 값)
- `treasury_daily_snapshots.total_allocated`: 봇 할당 합계
- `treasury_daily_snapshots.bot_count`: 활성 봇 수
- `treasury_daily_snapshots.daily_pnl`: 당일 손익
- `treasury_daily_snapshots.daily_return`: 당일 수익률
- `treasury_daily_snapshots.net_trade_amount`: 당일 순매수금액
- `treasury_daily_snapshots.unrealized_pnl`: 미실현 손익

### 스냅샷 생성 시점

Account 모듈의 `trading_hours_end` + 여유 시간(30분)을 기준으로 한다.

| 프리셋 | `trading_hours_end` | timezone | 스냅샷 시각 |
|--------|--------------------|-----------|-----------|
| kis-domestic | 15:30 | Asia/Seoul | 16:00 KST |
| test·mock | 23:59 | Asia/Seoul | 다음 날 00:29 KST |

스냅샷 시각을 KST로 읽는 것과 그 한계는 일일 보고와 같다 — [trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각).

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

Treasury 퍼블릭 메서드:

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|----------|--------|------|
| `take_snapshot` | event: DailyReportEvent | dict | 이벤트의 성과 필드 + get_summary() 자산 현황을 합쳐 스냅샷 기록. INSERT OR REPLACE. 저장한 스냅샷 dict 반환 |
| `get_daily_snapshot` | snapshot_date: str | dict \| None | 특정일 스냅샷 조회 |
| `get_prev_day_snapshot` | before_date: str | dict \| None | `snapshot_date < before_date`인 가장 최근 스냅샷 조회. 없으면 None. RuleEngine이 일일 손실 한도의 분모(KST 오늘 이전)로 쓴다 |
| `get_snapshots` | start_date: str, end_date: str | list[dict] | 기간 내 스냅샷 목록 조회 (차트용) |

### 설계 결정

- 이벤트 타입 → **`DailyReportEvent` 신설**. Trade 스펙 참조.
- 비거래일 처리 → **매일 기록** (비거래일 포함). 비거래일에는 전일과 동일한 값이 기록됨. 차트에서 빈 날짜 처리 로직 불필요.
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
