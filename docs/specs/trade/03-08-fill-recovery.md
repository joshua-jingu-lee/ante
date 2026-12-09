# Trade 모듈 세부 설계 - 설계 결정 - OrderTracker / FillApplier — 체결 durability 권위자

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)
> 참조: [broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) 체결 반영 경로 전체 흐름

# OrderTracker / FillApplier — 체결 durability 권위자

구현: `src/ante/trade/order_tracker.py`, `src/ante/trade/fill_applier.py` 참조

체결(fill)의 durable 적용 — `recorded_filled_qty` advance + `TradeRecord` insert +
`PositionHistory.on_trade`(positions) — 은 **`FillApplier` 단일 권위자**가 단일
DB 트랜잭션으로 수행한다. 빠른 경로(실시간 체결 통보 스트림), 백스톱 경로(REST
`get_order_history` 폴), 가상 체결(`VirtualExecutor`, #2611)의 세 입력이 모두
`FillApplier`로 수렴하여 같은 체결을 몇 번 관측하든 포지션은 정확히 한 번
반영된다 (#1946).

## OrderTracker

추적 주문을 DB(`order_tracker` 테이블)에 영속하여 재기동 후에도 open/partial
주문이 생존하고, 관측된 누적 체결량을 단조(monotonic) advance한다.

### identity

- **PK = 내부 `order_id`** (`OrderSubmittedEvent`의 ante `uuid4` — 생성상 전역
  유일). CAS는 `WHERE order_id=:oid` 단일 행이라 모호성 없음.
- `(account_id, broker_order_id, submitted_date)` = UNIQUE 인덱스 + 조회 키.
  KIS `odno`(broker_order_id)가 계좌 간/paper·live/영업일 재사용으로 충돌할 수
  있어 broker_order_id 단독 키는 쓰지 않는다. 조회는 「열린 행이면서
  `submitted_date <= 관측일`」 또는 「상태와 무관하게 `submitted_date == 관측일`」인
  행 가운데 `submitted_date`가 가장 늦은 1건으로 한정해 일자 재사용 충돌을 닫는다.
  그래서 취소·만료 등으로 종결된 행도 같은 영업일의 체결은 이어 받는다
  ([broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §4.1).

### 퍼블릭 메서드

| 메서드 | 반환값 | 설명 |
|---|---|---|
| `initialize` | `None` | 스키마 생성 |
| `open(order_id, account_id, bot_id, strategy_id, broker_order_id, symbol, side, order_type, ordered_qty, submitted_date)` | `None` | `OrderSubmittedEvent`로 추적 주문 seed |
| `record_fill(order_id, new_cumulative, avg_price)` | `RecordFillResult(delta, confirmed_cumulative, new_status)` | 원자 CAS advance. `delta = new_cumulative - 이전 recorded`; `<=0`이면 `delta=0`(no-op), `>0`이면 recorded 갱신 후 delta. 트랜잭션 안에서 읽은 상태가 종결이면 status와 `terminal_at`을 유지하고(`new_status`는 그 종결 상태) `WARNING` 로그를 남긴다. 종결된 행을 열린 상태로 되돌리지 않는다. `confirmed_cumulative` = CAS `RETURNING recorded_filled_qty` 확정값(체결 이벤트 outbox `fill_dedup_key` 산출 기준, #1949). **FillApplier 트랜잭션 내에서만 호출** |
| `mark_terminal(order_id, status)` | `None` | 취소·거부·실패·만료 종료 표기. 열린 상태(`open`·`partially_filled`)의 행만 갱신하고, 이미 종결된 행(`filled` 포함)은 바꾸지 않는다(첫 종결이 이긴다) |
| `get_open_orders(account_id)` | `list[OrderTrackerRecord]` | 계좌의 non-terminal 주문 |
| `get_open_orders_for(account_id, bot_id, symbol, side)` | `list[OrderTrackerRecord]` | `(account_id, bot_id, symbol, side)` 의 non-terminal(open/partially_filled) 주문. PositionReconciler self-check 의 capacity 산출용 — `side="buy"`(#1950 외부 매수 후보·#2352 미귀속 보유 판정), `side="sell"`(#2351 외부 청산/일부 매도 후보 — 미반영 self 매도 capacity). `side` 필터로 buy/sell capacity 가 혼입되지 않는다 |
| `lookup_order_id(account_id, broker_order_id, submitted_date)` | `str \| None` | 관측 → 내부 order_id 매핑(열린 행은 관측일 이하, 종결된 행은 같은 영업일만. 가장 늦은 `submitted_date` 1건) |
| `get_late_fill_watch(account_id, terminal_since)` | `list[OrderTrackerRecord]` | `terminal_at >= terminal_since`(UTC)인 `cancelled`·`expired` 가운데 `recorded_filled_qty < ordered_qty`인 행. 체결 폴의 늦은 체결 감시 대상([broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §6.3) |
| `expire_stale(account_id, before_date)` | `int` | `submitted_date < before_date`인 열린 주문(`open`·`partially_filled`) → `expired`(체결분 유지), 만료 건수 반환. 체결 이벤트 outbox가 주입되면 미발행 체결이 있는 주문은 빠진다([broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §8) |

### 불변식

- `recorded_filled_qty`는 order별 **단조 비감소**.
- 각 증가(delta>0)는 정확히 1개 `OrderFilledEvent(delta)`와 1쌍.
- 포지션 = Σdelta = 최종 누적 체결량.

## FillApplier — 단일 멱등 choke point

단일 인스턴스이며 `asyncio.Lock`이 **read → delta → txn → publish 전체**를 감싼다.

`apply_cumulative(account_id, broker_order_id, observed_cumulative, avg_price, submitted_date)`:

1. `lookup_order_id`로 추적 주문 확인. 없으면 **무시**(self/external 경계 — 진짜
   외부 포지션은 reconciler 영역).
2. `Database.transaction()` 단일 트랜잭션 안에서: CAS advance(delta 산출) →
   `delta<=0`이면 no-op → `delta>0`이면 `TradeRecord` insert +
   `PositionHistory.on_trade` + (#1949) `OrderFilledEvent` payload를
   `fill_outbox`에 INSERT → commit.
3. commit 이후 `FillOutboxPublisher` 워커가 outbox 미발행분을 at-least-once 발행
   한다(이벤트는 quantity=delta, price=avg_price, order_id/bot_id/strategy_id/
   account_id는 tracker 복원, `fill_dedup_key` 포함). outbox 미주입 fallback
   경로는 commit 직후 직접 1회 발행한다(crash window 잔존, #1949 이전 동작).

### 가상 체결 direct 진입점 (#2611)

`apply_direct_fill(account_id, order_id, bot_id, strategy_id, symbol, side,
quantity, price, commission, order_type, exchange, timestamp) -> bool`:

- 입력: `VirtualExecutor`가 산정한 가상 체결 1건(전량, 수수료 포함). `order_id`가
  비었거나 `quantity`·`price`가 유한한 양수가 아니면(0 이하·NaN·무한대) 거부(예외)한다.
- 멱등: `trade_id`를 내부 `order_id`에서 결정적으로 만들고(UUID5),
  `trades`에 `ON CONFLICT DO NOTHING RETURNING`으로 insert한다. 새 행일 때만
  `PositionHistory.on_trade`를 부르고 `True`, 이미 있으면 `False`를 반환한다.
- 보유 초과 매도(#3068): 새 행을 insert한 뒤 같은 락·트랜잭션 블록 안에서, `PositionHistory.on_trade`를
  부르기 전에 매도 `quantity`가 그 봇의 커밋된 포지션 보유 수량(`get_current`, 읽기 연결)보다 크면
  `InsufficientHoldingsError`(`FillApplier.InsufficientHoldingsError`로도 노출)를 던져 rollback한다.
  비교는 `on_trade` 자르기와 같은 `quantity > 보유`이고 허용 오차는 없다. 멱등 판정이 먼저라 같은
  `order_id`의 재호출은 보유와 무관하게 `False`다. 겹친 매도는 락이 직렬화해 둘째가 첫째의 커밋을 본다.
- 트랜잭션: 같은 `asyncio.Lock` 안에서 단일 `Database.transaction()`으로 insert와
  포지션 반영을 묶는다. 실패하면 rollback되고 예외가 호출자에게 전파된다.
- 미발행: OrderTracker CAS·outbox enqueue·`OrderFilledEvent` 발행을 하지 않는다.
  반환 시점에 락과 트랜잭션은 모두 풀려 있고, 발행은 호출자(`VirtualExecutor`)가
  그 밖에서 한다(빈키 정책: `broker-adapter/18-fill-recovery.md` §10.5).

### crash 원자성

CAS advance와 trade insert·position update가 단일 트랜잭션으로 묶이므로, 적용
도중 crash하면 rollback되어 recorded가 advance되지 않고 재기동 후 다음 폴이
동일 delta를 재적용한다. → positions/trades는 **crash-safe exactly-once**.

`OrderFilledEvent`는 다운스트림 알림(strategy `on_fill`, Treasury 정산,
notification)이다. **#1949 transactional outbox로 commit↔publish crash window를
닫는다**: 체결 적용 txn 안에서 이벤트 payload를 `fill_outbox`에 함께 커밋하므로
(commit 성공 = 이벤트 영속), commit-후-crash에서도 재기동 시 퍼블리셔가 미발행분을
재전달한다(**at-least-once 무손실**). 전달 시맨틱·결정적 `fill_dedup_key`·소비자
멱등화 경계(#1957)는 `docs/specs/broker-adapter/18-fill-recovery.md` §10과
`docs/specs/eventbus/eventbus.md`를 따른다.

## TradeRecorder와의 관계 (권위 일원화)

`TradeRecorder._on_filled`는 더 이상 fill 경로의 position을 갱신하지 않는다.
fill의 position 갱신은 **FillApplier(트랜잭션 내)가 단일 권위자**로 수행한다
(이중 적용 방지). 가상 체결도 같다(direct 진입점). TradeRecorder는
rejected/failed/cancelled 등 비-fill 상태 기록과 알림을 유지한다.

position 소유는 Trade 모듈 내(FillApplier도 `trade/`)에 유지된다 — position
ownership invariant.
