# Strategy 모듈 세부 설계 - 설계 결정 - DataProvider / PortfolioView / OrderView ABC

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# DataProvider / PortfolioView / OrderView ABC

구현: `src/ante/strategy/base.py` 참조

StrategyContext에 주입되는 인터페이스. 라이브/백테스트/모의투자 모드에 따라 구현체가 달라진다.

#### DataProvider 메서드 시그니처

공개 메서드: `src/ante/strategy/base.py`의 `DataProvider`(시그니처와 설명은 소스의 독스트링이 정본이다).

#### TradeHistoryView 메서드 시그니처

공개 메서드: `src/ante/strategy/base.py`의 `TradeHistoryView`(시그니처와 설명은 소스의 독스트링이 정본이다).

#### PortfolioView 메서드 시그니처

`get_positions`/`get_balance`가 반환하는 dict의 키는 **실행 모드에 따라 다르다**. 백테스트는 시세 소스(step 가격 캐시)를 보유해 평가 키(`current_price`/`unrealized_pnl`)를 합성하지만, live/virtual은 sync API·시세 소스 부재로 포지션 상태 키(`avg_entry_price`/`realized_pnl`)만 제공한다. `get_positions`는 `{symbol: {...}}`이고 값의 키는 **Backtest**가 `quantity`·`avg_price`·`current_price`·`unrealized_pnl`, **Live/Virtual**이 `symbol`·`quantity`·`avg_entry_price`·`realized_pnl`이다. `get_balance`의 키는 **Backtest**가 `total`·`available`·`reserved`, **Live/Virtual**이 `allocated`·`available`·`reserved`이다.

공개 메서드: `src/ante/strategy/base.py`의 `PortfolioView`(시그니처와 설명은 소스의 독스트링이 정본이다).

- **모드 간 키 parity 미보장 (known-limitation)**: Live/Virtual은 sync API이며 PortfolioView 단에 시세 소스가 없어 `current_price`/`unrealized_pnl`을 동기 제공하지 않는다. Live/Virtual 전략은 보유 포지션의 평가손익이 필요하면 `get_current_price(symbol)`(모드 공통)로 현재가를 조회해 직접 계산한다. Backtest는 step 가격 캐시(#2074)로 평가 키를 합성하므로 별도 조회가 불필요하다. 모드 간 키 명칭/표면 통일(parity)은 후속 #2272 범위다.
- **대사가 미룬 종목 (Live)**: [잠정 보유](../trade/03-07-position-reconciler.md#쉬는-동안의-잠정-보유-3945)가 있으면 장부 대신 그 수량과 평단을 준다. 수량이 0이면 그 종목이 없다.

#### OrderView 메서드 시그니처

공개 메서드: `src/ante/strategy/base.py`의 `OrderView`(시그니처와 설명은 소스의 독스트링이 정본이다).

##### OpenOrder dict 스키마 (SSOT)

`get_open_orders`가 반환하는 dict의 필드 스키마. 세 구현체(live/virtual/backtest)가 동일 스키마를 따른다. IPC `signal_channel`의 `open_orders` query도 이 dict를 `data`로 그대로 pass-through하므로(envelope 일관성), 전략·telegram·IPC 세 소비자가 공통으로 의존한다.

| 필드 | 타입 | 설명 |
|------|------|------|
| `order_id` | `str` | ante 내부 주문 ID (전역 유일) |
| `symbol` | `str` | 종목 코드 |
| `side` | `str` | `buy` / `sell` |
| `ordered_qty` | `float` | 주문 수량 |
| `recorded_filled_qty` | `float` | 기록된 누적 체결 수량 |
| `remaining_qty` | `float` | 미체결 잔량 (`ordered_qty - recorded_filled_qty`, 음수면 0) |
| `status` | `str` | `open` / `partially_filled` (terminal은 목록에서 제외됨) |
| `submitted_at` | `str \| None` | 주문 제출 시각 (ISO8601, nullable) |
| `order_type` | `str` | 주문 유형 |
| `stop_price` | `float \| None` | 스톱지정가의 조건 가격. `stop_limit`이 아니거나 이 칸이 생기기 전에 낸 주문이면 `None` |
| `submitted_date` | `str` | 주문을 낸 날짜 (`YYYYMMDD`, [계좌의 하루](../core/core.md#계좌의-하루)) |

- **`amount`(예약 금액) 제외**: 예약 금액은 Treasury 도메인(`treasury` reserved)이지 주문 가시성(OrderView)이 아니다. OpenOrder 스키마는 **수량 기반**이다.
- **scope = ante 제출 한정**: LIVE는 OrderTracker(ante 제출 미체결/체결 SSOT)를 경유하므로, 수동/외부 주문은 반영되지 않는다. 전략의 "미체결" 정의 = ante가 제출한 주문 한정.
- **장이 끝난 `stop_limit` (#3867)**: 증권사에서 사라진 뒤에도 다음 날 추적기가 만료로 적을 때까지 목록에 남는다. 오늘 낸 것인지는 `submitted_date`로 가린다. `submitted_at`은 UTC라 그 날짜가 `submitted_date`와 다를 수 있다.
- **가시성 한계 (known-limitation)**:
  - **cross-step만 보장**: 이전 step에서 제출돼 `OrderSubmittedEvent`로 OrderTracker에 seed된 주문만 가시. 같은 step 안에서 이벤트 발행 전 연속 제출하는 intra-step 중복은 미가시(전략 책임, submit-side pending guard는 별도 후속 범위).
  - **cold-cache best-effort**: LIVE는 OrderTracker의 sync 인메모리 캐시(commit된 DB 미러)에서 조회한다. startup warm 완료 전에는 빈 결과가 가능하다. DB가 진리원이며 잔여 안전망은 reconciler.

**구현체 매핑**:

| ABC | live 봇 | virtual 봇 | 백테스트 |
|-----|---------|---------|---------|
| DataProvider | LiveDataProvider (API Gateway 경유) | LiveDataProvider (동일) | BacktestDataProvider (Parquet) |
| PortfolioView | LivePortfolioView (Treasury + Trade) | VirtualPortfolioView (Treasury + Trade, live와 같은 정본) | BacktestPortfolioView |
| OrderView | LiveOrderView (**OrderTracker SSOT 경유** — sync open 캐시, account scope) | VirtualOrderView (늘 `[]`, OrderTracker 미사용 — 즉시 체결로 open window 없음) | BacktestOrderView (`[]`, 미체결 미지원) |

**OrderView 미체결 가시성 데이터 흐름** (LIVE):

```
OrderSubmittedEvent → OrderTracker.open() (DB INSERT + open 캐시 upsert)
체결 관측(폴) → FillApplier 트랜잭션 (record_fill CAS)
                    → commit 직후 OrderTracker.mirror_fill_to_cache() (확정값 미러, filled면 evict)
terminal(취소/거부/실패) → OrderTracker.mark_terminal() (DB UPDATE + 캐시 evict)
EOD 만료 → OrderTracker.expire_stale() (DB UPDATE + 캐시 evict)
전략/telegram/IPC → ctx.get_open_orders() → LiveOrderView → OrderTracker sync 캐시 (account scope, OPEN_STATUSES만)
```

캐시는 **commit된 DB 상태의 미러**일 뿐 진리원이 아니다. 체결 미러는 FillApplier 트랜잭션이 정상 COMMIT된 직후에만 일어나므로, rollback 시 캐시는 DB와 일관되게 불변이다.
