# Broker Adapter 모듈 세부 설계 - 체결 반영 경로 (Fill Recovery)

> 인덱스: [README.md](README.md)
> 참조: [11-order-flow.md](11-order-flow.md) 주문 처리 흐름, [15-reconciliation.md](15-reconciliation.md) 대사, [trade/03-08-fill-recovery.md](../trade/03-08-fill-recovery.md) OrderTracker/FillApplier 권위

# 체결 반영 경로 (Fill Recovery)

## 1. 문제 정의

ante가 제출한 주문은 (모의투자·실전투자 모두) 내부 체결·
포지션에 일관되게 반영되어야 한다. 그렇지 않으면 `positions`가 0으로 고정되고, 전략이
보유를 인지하지 못해 동일 주문을 반복 제출하며, 대사(reconciler)가 미복구
체결을 "외부 매수"로 오분류하는 연쇄가 발생한다 (#1945 인시던트).

기존 설계는 체결→`OrderFilledEvent`를 **실시간 체결 통보 스트림(KIS `H0STCNI0`)
경로로만** 발행했다. 스트림 구독이 실패하거나(HTS ID 부재 등) 모의투자 환경에서
체결 통보가 오지 않으면 체결이 영구히 내부에 반영되지 않았다. REST 폴백은
가격만 복구하고 체결은 복구하지 않았다.

## 2. 설계 원칙

체결 반영은 **여러 경로를 가진 단일 멱등 수렴 모델**이다.

- **백스톱 경로 (backstop)**: REST `get_order_history` 폴. **체결기준 원장이
  당일 반영되는 환경에서 정합성 보증.** 항상. 열린 주문이나 늦은 체결의 감시 대상이
  있는 동안 기본 60초 간격으로 조회하고, 증권사의 일시 오류가 이어지면 간격이 480초까지
  는다(6.2절).
- **잔고-역도출 fallback (position-derived bounded fallback)**: 백스톱이 당일
  0건을 줄 때만, 잔고(`get_positions`, 체결기준 즉시반영) 증분에서 self-submitted
  체결을 보수적으로 역도출. **KIS paper 한정 기본 활성**, bounded. 상세는 §11.

두 경로는 모두 **단일 멱등 choke point(`FillApplier`)** 로 수렴한다. 어느
경로로 같은 체결을 몇 번 관측하든 포지션은 **정확히 한 번** 반영된다.

### 2.1 백스톱 보증의 모의 당일 예외 (#2314)

§2의 "REST 백스톱(`get_order_history`)이 정합성을 보증한다"는 단정은 **체결기준
원장이 당일 반영되는 환경을 전제로 한다**. **KIS 모의투자(`is_paper=true`)에서는
이 전제가 거짓이다**:

- KIS 모의 `inquire-daily-ccld`(`get_order_history`)는 **일별 정산/결제기준
  원장**이라 잠재적 당일 지연 반영 위험이 KIS 공식 근거로 남아 있다(KIS 공식
  POSTMAN v1.6: *"일별 조회로, 당일 주문내역은 지연될 수 있습니다"* + 한국투자증권
  attention_23). 다만 **이 지연은 tr_id 세대에 의존한다**: 레거시 `VTTC8001R`은
  모의 당일 체결을 0건으로 반환하나(#2317 라이브 A/B로 장중·마감후·D+6 3시점
  일관 입증), 현행 신 tr_id `VTTC0081R`(#2349)은 **당일 체결을 반환함이 모의
  라이브(#2317 A/B + #2353 측정)로 확인**됐다(실전 `TTTC0081R`은 미검증 —
  §11.6/§11.7 잔존 실전 의존). 레거시 경로에서는 `recorded_filled_qty=0`이 고정되어
  #1945류 미반영 캐스케이드 위험이 재현되었다.
- 반면 잔고(`inquire-balance`/`get_positions`, tr_id `VTTC8434R`)는 **체결기준
  이라 당일 즉시 반영**된다.

**이 모의 당일 ccld 지연은 방향 무관(#2351)**이다. 매수뿐 아니라 **매도**도 동일하게
잔고는 즉시 반영(매도 시 잔고 수량 즉시 감소)되나 ccld 는 당일 0건을 줄 수 있다.
따라서 미반영 self **매도**도 잔고와 내부 원장이 어긋나는 지연창을 만든다 —
`broker_qty < internal_qty`. 이 sell-side gap 의 처리는 **reconciler 가 소유**한다:
position-derived fallback(§11)은 **buy-only**(§11/§11.3 명시 한정)이고, 미반영 self
매도의 외부 오라벨링/force-write 방지는 `../trade/03-07-position-reconciler.md`
의 **sell-side self-check 대칭 확장(#2351)**이 담당한다(§11.7 sell-side 항목 참조).

따라서 모의 당일 체결에 한해 백스톱은 **유일 SSOT가 아니다**. 백스톱(확정 정합)
+ 잔고-역도출 fallback(당일 보수적 수렴, bounded)의 **이중 입력 모델**로
보강한다(§11). fallback은 본 §의 FillApplier 멱등 모델을 재사용하며 **새 권위자를
만들지 않는다**. 근거: KIS open-trading-api POSTMAN v1.6(`inquire-daily-ccld`
요청 *"일별 조회로, 당일 주문내역은 지연될 수 있습니다"*) + 한국투자증권
실시간 체결/미체결 주의사항(attention_23) + #2314 근본원인 조사.

```
OrderApproved → 제출 기록(§4.5) → place_order(broker_order_id)
  → OrderSubmittedEvent → OrderTracker.open(order_id, broker_order_id, …)

백스톱   : FillReconcileScheduler (open·감시 대상 있을 때만,  → FillApplier.apply_cumulative(
           get_order_history 1콜/사이클)                      account_id, FillReport)
           행을 모두 분류(§5.4) → 보류 → 반영

FillApplier (단일 인스턴스 · asyncio.Lock):
  lookup_order_id(account_id, broker_order_id, submitted_date) → order_id | None
    └ None 이면 무시 (self/external 경계 — 추적되지 않는 주문)
  Database.transaction() 안에서:
    (a) CAS advance: UPDATE … SET recorded_filled_qty=:c WHERE order_id=:oid AND recorded_filled_qty<:c
        → applied_delta = observed_cumulative - 이전 recorded
    (b) delta<=0 이면 no-op
    (c) delta>0 이면 TradeRecord insert + PositionHistory.on_trade(=positions)
    → commit
  commit 이후: OrderFilledEvent(quantity=delta, price=그 체결분의 단가, order_id/bot_id/
               strategy_id/account_id 는 tracker 에서 복원) 1회 발행
  → TradeRecorder(알림) · Treasury(정산) · Bot.on_fill(전략) 수신
```

## 3. 컴포넌트

체결 반영의 코어 컴포넌트는 **브로커 무관(broker-agnostic)** 이며, 브로커별
차이는 기존 `BrokerAdapter` 인터페이스(`get_order_history`, 정규화 dict 반환)로
흡수한다. 신규 어댑터 추상화는 도입하지 않는다.

| 컴포넌트 | 위치 | 역할 |
|---|---|---|
| `OrderTracker` | `trade/order_tracker.py` | 추적 주문 영속(DB `order_tracker`), 누적 체결 단조 advance(CAS), 매핑 조회, EOD 만료 |
| `FillApplier` | `trade/fill_applier.py` | 단일 멱등 choke point. 관측 누적 → delta 산출 → 단일 트랜잭션 적용 → 이벤트 발행 |
| `FillReconcileScheduler` | `broker/fill_scheduler.py` | 계좌별 event-gated 백스톱 폴러. open 또는 늦은 체결 감시 대상(§6.3)이 있을 때만 `get_order_history` 1콜/사이클 → `FillApplier` |

`OrderTracker`와 `FillApplier`는 `trade/` 모듈에 둔다. 체결의 durable 적용
(recorded + trade + position)은 FillApplier가 단일 권위자로 수행하므로,
포지션 소유가 Trade 모듈 내에 유지된다 (position ownership invariant).

## 4. OrderTracker

### 4.1 identity (구조적 종결)

KIS `odno`(broker_order_id)는 **시스템 전역 유일 키가 아니다** — 계좌 간 /
paper·live 간 / 영업일 재사용으로 충돌할 수 있다. 따라서:

- **PK = 내부 `order_id`** (`OrderSubmittedEvent`의 ante `uuid4` 주문 ID — 생성상
  전역 유일). CAS는 `WHERE order_id=:oid` 단일 행이라 모호성이 없다.
- `(account_id, broker_order_id, submitted_date)` = **UNIQUE 인덱스 + 조회 키**
  (폴의 관측 → 내부 `order_id` 매핑용). 조회는 상태와 무관하게 번호와 날짜가 같은 행
  하나다. 열린 행도 다른 영업일의 체결을 받지 않으므로 영업일 재사용 충돌이 닫힌다(#3903). 영업일은
  [계좌의 하루](../core/core.md#계좌의-하루)의 날짜다. 스케줄러는 그 시간대를
  추적기에게 묻는다(`OrderTracker.day_zone`).

이 구조로 cross-account / paper·live / 일자 재사용 충돌이 **구조적으로 불가**하다.

해외의 이력의 날짜도 계좌의 하루이며, 해외의 접기의 규칙은 [09](09-kis-overseas-adapter.md#체결-내역과-미체결)에 있다.

**정정한 주문의 번호 (#3946)**: 주문 하나는 증권사의 번호를 여럿 가질 수 있다. 정정한 주문만
`order_broker_numbers`에 번호마다 행을 갖고, 처음의 번호도 그때 함께 적는다. 행이 없는 주문은
`order_tracker`만 쓴다.

- `order_tracker.broker_order_id`는 지금 살아 있는 번호다. 새 번호를 적는 트랜잭션에서 함께 바뀐다.
- 번호가 빈 행이 있으면 그 주문은 살아 있는 번호를 모른다(`number_unknown`). 주문마다 많아야 하나다.
  그동안 `broker_order_id`는 마지막으로 아는 번호다.
- 위의 조회는 두 표의 번호를 모두 본다. 새 표에 행이 있는 주문은 새 표의 번호와 날짜로만 찾는다. 새 표의
  번호의 날짜는 그 번호가 난 날이다.
- 번호는 받은 글자 그대로 저장하고 증권사로 보낸다. 견줄 때는 한 함수(`src/ante/core/fill_report.py`의
  `order_number_key`)와 같은 꼴의 SQL 식으로 앞뒤의 빈칸과 앞의 0을 뗀다(#3903).

### 4.2 컬럼

테이블 정의: [`order_tracker`](../../architecture/generated/db-schema.md#order_tracker) (코드의 DDL에서 생성된다).
`recorded_filled_qty`는 줄지 않는다(CAS의 `recorded_filled_qty < ?` — `OrderTracker.record_fill`). `avg_fill_price`는 마지막으로 반영한 관측의 평균 체결가(번호가 여럿이면 접은 평균)이고, 그 관측이 §5.5의 B나 D면 앞의 누적 금액에 그 체결분의 금액을 이어 적은 평균이다. `status`는 `OrderStatus`의 값이다. `bot_id`·`strategy_id`는 체결 이벤트를 복원하는 라우팅 정체성이다. `stop_price`는 스톱지정가의 조건 가격이고, 다른 유형과 이 칸이 생기기 전의 행은 빈 값이다(#3856). 정정한 주문의 번호의 테이블은 [`order_broker_numbers`](../../architecture/generated/db-schema.md#order_broker_numbers)다(#3946).

### 4.3 메서드

- `open(order_id, account_id, bot_id, strategy_id, broker_order_id, symbol, side, order_type, ordered_qty, submitted_date)`:
  `OrderSubmittedEvent`로 추적 주문 seed.
- `record_fill(order_id, new_cumulative, avg_price, ...) → RecordFillResult(delta, confirmed_cumulative, price)`:
  원자 CAS advance. `delta = new_cumulative - 이전 recorded`. `delta<=0`이면
  `delta=0` no-op(`confirmed_cumulative`=직전 recorded), `delta>0`이면
  `recorded=new_cumulative`로 갱신하고, 트랜잭션 안에서 읽은 상태가 열린 상태면
  status를 부분/완료로 전이한다. 읽은 상태가 종결이면 status와 `terminal_at`을
  그대로 두고 누적·평단·`last_polled_at`만 올리며(`new_status`는 그 종결 상태),
  `WARNING` 로그 한 줄을 남긴다. 갱신은 읽은 상태가 그대로일 때만 일어난다. 그 뒤
  **CAS `RETURNING recorded_filled_qty`로 확정된 누적값**을 `confirmed_cumulative`로
  반환한다. **FillApplier의 트랜잭션 안에서만 호출**. `confirmed_cumulative`는
  체결 이벤트 outbox의 결정적 `fill_dedup_key` 산출 기준이다(§10, #1949) —
  입력 `observed_cumulative`가 아니라 DB가 RETURNING으로 확정한 값을 쓴다.
  `price`는 그 체결분의 단가다. 새 누적 금액에서 앞에 적은 금액을 뺀 값을 `delta`로 나눈다(§5.5의 B와 D는 거기 적은 값이다).
- `begin_modify(order_id)`: 정정을 보내기 전에 처음의 번호의 행과 번호가 빈 행을 적고 보낼 번호를
  준다. 주문이 `open`이 아니거나 이미 번호를 모르면 적지 않는다.
- `finish_modify(order_id, number)`: 번호를 채우고 살아 있는 번호로 삼는다. 채운 행은 표의 맨 뒤로 간다. 앞과 같은 번호면 빈 행만
  지운다. 이미 붙은 번호면 그 행을 살아 있는 번호로 삼는다. 그날 다른 주문이 쓰는 번호면 모르는 채로
  두고 오류 로그를 남긴다.
- `drop_modify(order_id)`: 나가지 않은 정정의 빈 행을 지운다.
- `settle_numbers(...)`: 증권사의 살아 있는 주문으로 모르는 번호를 정한다(§6.5).
- `adopt_numbers(...)`, `record_number_fill(...)`: 원주문번호로 번호를 붙이고(§6.5), 번호마다의 누적을
  적는다(§5.3). FillApplier의 트랜잭션 안에서만 호출한다.
- `mark_terminal(order_id, status)`: 취소·거부·실패·만료 종료 표기. 열린 상태(`open`·`partially_filled`)의 행만 갱신하고, 이미 종결된 행(`filled` 포함)은 바꾸지 않는다(첫 종결이 이긴다).
- `get_open_orders(account_id)`: 계좌의 non-terminal(open/partially_filled) 주문.
- `lookup_order_id(account_id, broker_order_id, submitted_date) → order_id | None`:
  관측 → 내부 주문 매핑(§4.1의 조회 규칙. 같은 영업일이면 종결된 행도 고른다).
- `hold_fill(...)`, `release_fill(...)`, `held_fills(...)`, `close_held(...)`: 보류를 걸고, 풀고, 묻고, 닫는다(§5.4).
- `expire_stale(...)`: 제출일이 오늘보다 앞선 열린 주문(`open`·`partially_filled`)을
  `expired`로 표기한다. 체결 이벤트 outbox가 주입되면 미발행 체결이 있는 주문은 빠진다(§8).

### 4.4 멱등 불변식

- `recorded_filled_qty`는 order별 **단조 비감소**.
- 각 증가(delta>0)는 **정확히 1개 `OrderFilledEvent(delta)`** 와 1쌍.
- 포지션 = Σdelta = 최종 누적 체결량.
- 한 주문의 적힌 체결의 금액(수량과 단가의 곱)의 합은 추적이 마지막으로 반영한 증권사의 누적 체결 금액과
  같다(#3989). 허용 오차는 체결분마다 `src/ante/core/amounts.py`의 `slack` 하나이고, 예외는 §5.5다.
- 종결된 행은 체결을 반영해도 종결 상태와 `terminal_at`을 유지한다(첫 종결이
  이긴다). 체결 반영은 종결된 행을 열린 상태로 되돌리지 않는다.
- `terminal_at`·`last_polled_at`은 `ante.core.clock`의 UTC 시각을
  `YYYY-MM-DD HH:MM:SS`로 쓴다.

### 4.5 제출 기록 (#2998)

증권사로 나가는 새 주문은 보내기 전에 [`order_submissions`](../../architecture/generated/db-schema.md#order_submissions)에
한 행을 적는다. **행이 있다는 것이 「증권사에 나갔을 수 있고 끝을 모른다」는 뜻이다.** 상태의 칸은 없다.
지금 보내는 중인 주문은 메모리로 가른다. 가상 계좌의 주문은 적지 않는다. 남은 행을 증권사의 체결 내역과
대조하는 것은 #3945가 정한다.

차례는 한도의 대기, 어댑터의 획득, 적기, 계좌 관문, 봇의 관문, 보내기다. 두 관문은 적기의 뒤에 묻는다.

| 끝 | 행 |
|---|---|
| 접수의 응답과 주문번호 | 추적 기록을 적는 트랜잭션에서 지운다 |
| 접수됐는데 추적 기록을 만들지 못함 | 받은 번호를 채워 남긴다 |
| 증권사의 분명한 거부(접수 여부 미상이 아닌 `BrokerError`), 관문의 거부, 보내기 전의 취소 | 지운다 |
| 그 밖의 모두(접수 여부 미상, 보내는 중의 취소, 알지 못하는 예외, 서버의 멈춤) | 남는다 |

- 적기가 실패하거나 2초 안에 끝나지 않으면 적지 못한 것이다. 매수는 내지 않고 매도는 낸다. 기한을 넘긴
  쓰기는 끊지 않는다. 뒤의 지움은 그 쓰기를 기다리고, 추적 기록이 이미 있으면 늦은 쓰기가 행을 만들지 않는다.
- 지우지 못한 행은 메모리에 남겨 다음 새 주문의 끝에서 다시 지운다.
- 알려진 한계: 적지 못한 매도는 보내는 동안 이 기록에 없다. 응답까지 잃으면 한 번 더 적는다.
- 알려진 한계: 적은 뒤 보내기 전에 서버가 멈추면 나가지 않은 주문의 행이 남는다. 지우지 못한 채 서버를 다시
  띄우거나, 어댑터를 부른 뒤 요청이 나가기 전에 처리가 끊기거나 감싸지 않은 예외가 나도 그렇다.
- 보내기 바로 앞에서 매수는 게이트웨이가 받은 뒤 기다린 사이에 그 봇이 멈췄는지 다시 묻고, 멈췄으면 내지 않는다([bot/03](../bot/03-design-decisions.md) 「나가는 것의 판정」).
- 알려진 한계: 정지의 아는 주문의 취소는 그때 적거나 지우는 중인 새 주문마다 그 저장을 기다린다. 여럿이면
  더해지고 멈추지 않는 다른 봇의 것도 센다. 상한은 없다. 다른 프로세스가 DB를 쥐고 있으면 저장마다 5초까지 기다린다.

## 5. FillApplier — 단일 멱등 choke point

`FillApplier`는 단일 인스턴스이며 `asyncio.Lock`이 **read → delta → txn →
publish 전체**를 감싼다.

`apply_cumulative(account_id, report: FillReport)`(보고의 조건은 §5.4):

1. `lookup_order_id`로 추적 주문 확인(같은 영업일이면 취소·만료 등으로 종결된
   행도 찾는다 — §4.1). 없으면 **무시**(self/external 경계 — 진짜 외부 포지션은
   reconciler 영역).
2. `Database.transaction()` 단일 트랜잭션 안에서:
   - (a) CAS advance `recorded_filled_qty` (`WHERE order_id=:oid AND
     recorded_filled_qty<:c`) → `applied_delta` 산출.
   - (b) `applied_delta <= 0`이면 no-op (이미 반영됨/관측 역전).
   - (c) `applied_delta > 0`이면 `TradeRecord` insert + `PositionHistory.on_trade`
     적용.
   - → commit.
3. **commit 이후** `OrderFilledEvent`(quantity=delta, price=그 체결분의 단가,
   order_id/bot_id/strategy_id/account_id는 tracker에서 복원) 1회 발행.

### 5.1 crash 원자성 (positions exactly-once)

`recorded_filled_qty` advance(CAS)와 TradeRecord insert·position update가 **단일
`Database.transaction()`** 으로 묶인다. 적용 도중 프로세스가 crash하면 rollback이
되어 recorded가 advance되지 않으므로, 재기동 후 다음 폴이 **동일 delta를 재적용**
한다. → positions/trades는 **crash-safe exactly-once**.

`asyncio.Lock`은 프로세스 내 동시성만 막는다. crash 원자성은 단일 트랜잭션이
보장한다.

### 5.2 이벤트 전달 durability (#1949 — R4 한계 해소)

이전에는 commit ↔ event-publish 사이 crash window에서 다운스트림 이벤트
전달(Treasury 정산·strategy `on_fill` 알림)이 유실될 수 있었다(#1946 R4).

**#1949 transactional outbox로 이 crash window를 닫는다(이벤트 무손실)**: §3의
체결 적용 트랜잭션 **안**에서 `OrderFilledEvent` payload를 `fill_outbox`
테이블에 함께 INSERT한다(recorded advance + trade + position과 동일 원자 커밋).
commit 성공 = 이벤트 영속 보장이므로, commit-후-crash에서도 재기동 시
`FillOutboxPublisher`가 미발행 row를 재전달한다(§10). 상세는 §10과
`docs/specs/eventbus/eventbus.md`(전달 시맨틱).

전달 시맨틱은 **at-least-once(무손실)**다. publish↔mark 사이 micro-window에서
같은 이벤트가 두 번 발행될 수 있으나, 각 이벤트는 결정적 `fill_dedup_key`를 실어
보낸다.
**positions durability는 #1946에서, 이벤트 전달 durability는 #1949에서 종결**한다.

**소비자 멱등화 (#1957 완료)**: at-least-once 재전달 시 비멱등 소비자의
이중처리는 #1957에서 `fill_dedup_key`를 소비해 소비자별로 해소했다.

- **Treasury = 진짜 exactly-once-effect**: 전용 `treasury_fill_dedup`
  테이블(PK=`fill_dedup_key`)에 `INSERT OR IGNORE ... RETURNING`으로
  dedup-insert를 정산 `Database.transaction()` 안에서 **가장 먼저** 수행하고,
  신규일 때만 정산한다(재전달=정산 0회 추가). dedup-insert ⟺ 정산이 단일
  트랜잭션으로 원자 결합되고, rollback 시 인메모리 예산/예약을 진입 전 snapshot
  으로 복원해 split-brain을 막는다. DB-persisted라 재기동 후에도 동작.
- **Bot / SignalChannel / TradeRecorder = bounded dedup (best-effort)**:
  전략 follow-up·외부 JSON write·NotificationEvent 재발행을 공유
  `FillDedupGuard`(in-memory `deque(maxlen=512)`)로 억제한다.
  **known-limitation**: 프로세스 재기동 시 가드 소실, `maxlen` 윈도우를 벗어난
  재전달은 식별 못 함. DB-persisted exactly-once 승격은 #1957 비목표이며
  **follow-up 후보**다. TradeRecorder의 `trades` insert(`INSERT OR IGNORE`)는
  이미 DB-멱등이나 `NotificationEvent` 재발행이 effect 비멱등이라 가드 대상이다.
- **Gateway = 무변경**(cache invalidate 멱등). **빈키(`""`) = dedup 비대상**
  (outbox 미주입 fallback = 재전달 없는 단발 경로).

### 5.3 정정한 주문의 누적 (#3946)

번호마다 이력의 행이 말한 누적의 최대와 그 금액을 적고, 주문의 누적은 순수 함수
(`src/ante/trade/order_numbers.py`의 `fold_fills`)가 셈한다. 읽기와 셈과 반영은 한 트랜잭션이다. 번호의
행이 없는 주문의 누적은 관측 그대로다.

처음의 번호부터 표에 적힌 차례로 센다. 체결이 있는 번호를 만날 때마다:

| 앞까지 센 누적과 그 행 | 누적 |
|---|---|
| 앞까지 센 누적과 그 행의 주문 수량의 합이 원래의 수량 안이고, 그 행의 체결이 제 주문 수량 안이다 | 더한다 |
| 합이 넘는다. 주문 수량이 0이거나 비었다. 체결이 주문 수량보다 크다 | 겹친 것인지 모른다. 앞까지 센 누적과 그 행의 체결 가운데 큰 쪽이다 |

- 주문의 누적은 줄지 않는다. 늘어난 만큼의 금액은 §5.5의 B와 D가 아니면 접은 금액에서 앞에 적은 금액을 뺀 값이고, 체결 이벤트의
  `broker_order_id`는 그 체결이 온 번호다. `avg_fill_price`는 §5.5의 B와 D가 아니면 센 번호들의 금액의
  합을 수량으로 나눈 값이다.
- 겹친 것인지 모르면 주문마다 한 번 알린다([알림](17-notification-events.md)).

알려진 한계:

- 겹친 것인지 모르는데 실제로는 나뉜 체결이었으면 작은 쪽이 빠진다. 옛 번호의 체결만 셀 때보다 적게
  세지는 않는다.
- 증권사의 앱에서 두 번 넘게 정정했고 그 사이마다 체결이 있으며 이력의 원주문번호가 모두 처음의 번호를
  가리키면, 번호가 붙은 차례가 정정의 차례와 다를 수 있다. 그때 적게 세고, 겹침의 알림이 난다. 옛 번호의
  체결만 셀 때보다 적게 세지는 않고 원래의 수량을 넘지 않는다.
- 새 번호의 행이 주문 수량은 잔량만 적으면서 체결에는 앞 번호의 체결까지 담으면 가를 표지가 없다. 부분
  체결 동안 앞의 몫을 두 번 셀 수 있고, 새 번호의 체결이 제 주문 수량을 넘으면 더 늘지 않는다. 그렇게
  센 누적이 원래의 수량에 닿으면 잔량이 산 채 `filled`로 끝나고 정지도 취소하지 않는다. 대사의 불일치로
  드러난다. 그런 꼴의 공개 자료는 찾지 못했다.

### 5.4 온전한 통보와 보류 (#3903)

체결의 반영은 `FillReport`(`src/ante/core/fill_report.py`)만 받는다. 번호, 날짜, 누적, 가격이 온전하지 않으면
만들 수 없다. 가격의 근거(증권사의 체결 금액이나 평균가인가, 주문가인가)를 싣고, 종목과 방향과 주문 수량은
모르면 모른다고 싣는다. 「모른다」는 없음, null, 빈 글, 0 이하, 유한하지 않음이다. 반영의 입구는 추적 기록과 다시
견주고, 다르면 `FillMismatchError`다.

체결가는 금액과 평균가를 모두 모르거나, 앞에 적은 체결이 있고 누적 수량은 늘었는데 누적 금액이 앞에 적은
것보다 늘지 않았으면 모른다. 번호가 여럿이면 그 번호의 것과 견준다(#3989).

체결 수량이 읽히고 0이면 체결이 없다는 온전한 답이고 다른 칸은 보지 않는다. 그 밖의 행은 번호(이력에만 있는
번호면 §6.5의 원주문번호)와 날짜로 주인을 찾고, 답은 넷 가운데 하나다. 추적이 모르는 번호와, 전량 체결된 주문의
온전하지 않은 행은 무시한다. 한 행에 보류와 드러낼 것이 함께 있으면 보류다.

| 답 | 하는 일 |
|---|---|
| 반영 | 누적을 반영한다 |
| 드러내며 반영 | 반영하고, 무엇을 모르는지 주문마다 한 번 바로 알린다 |
| 보류 | 반영하지 않는다. 그 주문은 정산을 기다리는 주문이 되어 만료되지 않고 예약이 남는다 |
| 무시 | 우리 주문의 행이 아니다. 다른 날의 행이면 행마다 한 번 경고 로그를 남긴다 |

| 칸 | 값 | 답 |
|---|---|---|
| 주문번호 | 없음, 빈 글, 공백과 0뿐 | 목록이 온전하지 않은 것이다. 국내 어댑터가 `IncompleteListError`를 낸다 |
| 날짜 | 번호의 날짜와 다르다 | 무시. 다만 번호의 날짜보다 뒤이고, 그 주문이 열려 있고 종목과 방향과 주문 수량이 같으며 같은 조회에 번호의 날짜의 행이 없으면 보류 |
| 날짜 | 읽지 못함, 조회의 기간이 하루 | 그날의 것으로 드러내며 반영 |
| 날짜 | 읽지 못함, 조회의 기간이 여러 날 | 그 번호의 열린 주문과 늦은 체결의 감시 대상을 보류 |
| 체결 수량 | 모른다(0은 온전한 답이다) | 보류 |
| 체결 수량 | 추적의 수량보다 크다. 정정하지 않은 주문이면 행의 주문 수량보다 큰 것도 | 보류 |
| 체결가 | 모르고, 지정가나 스톱지정가이며 행의 주문가가 있다 | 주문가로 드러내며 반영 |
| 체결가 | 모르고, 시장가이거나 주문가도 없다 | 보류 |
| 종목, 방향 | 모른다. 모르는 방향의 코드 | 드러내며 반영 |
| 종목, 방향 | 추적과 다르다 | 보류 |
| 주문 수량 | 모르거나 추적보다 작다 | 드러내며 반영 |
| 주문 수량 | 추적보다 크다 | 보류 |
| 모든 칸 | 수가 아닌 글, 다른 형 | 해석 오류로 폴이 실패한다 |

견주는 값은 증권사로 보낸 꼴(여섯 자리로 채운 종목, 정수로 자른 수량)이다. 정정한 주문의 행의 주문
수량은 §5.3이 판정한다.

보류는 추적기의 메모리에 주문과 번호마다 있다. 폴은 행을 모두 분류하고, 보류를 걸고, 체결 0의
행이 푸는 것을 푼 뒤에 반영한다. 체결이 있는 행은 그 반영의 커밋이 보류를 풀고, 반영이 실패하면 보류가 남는다.

- **푸는 것**: 같은 번호의 반영할 수 있는 행이 왔고 그 조회에 보류할 행이 없을 때다. 체결이 있다고 본 보류는 체결이
  있는 행만 푼다. 다른 날의 행과 날짜를 모르는 행의 보류는 번호의 날짜의 행이면 체결이 0이어도 풀린다. 행이
  사라진 것으로는 풀지 않는다. 풀린 뒤에는 같은 날짜 없는 행이 다시 보류하지 않는다.
- **예약**: `awaiting_settlement`가 보류된 주문을 함께 답하고 `awaiting_fills`는 `HeldFillError`를 낸다. 그래서 만료와
  취소와 정지와 만료의 회수가 그 예약을 풀지 않는다([treasury/03](../treasury/03-treasury-model.md)). 보류만은
  `held_fills`가 답한다.
- **다시 띄운 뒤**: 끝난 지 이틀이 안 된 주문의 예약은 그 이력을 볼 때까지 풀지 않는다. 보지 못한 채
  감시의 창(§6.3)을 지나면 보류하고 그 날을 따로 묻는다. 그 날의 온전한 답이 그 보류를 푼다.
- **사람이 끝내는 길**: 증권사 앱에서 체결을 확인하고 보유를 정리한 뒤 봇을 지운다. 지난 날의 보류된 주문은 삭제를
  막지 않고, 환수 뒤에 만료로 닫히며 보류가 지워진다. 보류가 막 풀려 만료를 기다리는 주문과, 번호 없는 체결로 만료가
  멈춘 날의 주문도 같다. 환수한 봇의 주문에는 보류를 걸지 않고, 온전한 행이 오면 반영한다.

알려진 한계([알림](17-notification-events.md)이 드러낸다):

- 보류된 동안 전략이 그 보유를 모르고 손절도 내지 못한다. 보류된 매도면 보유를 그대로 보고 다시 팔 수
  있다. 예약은 예산만 덮으므로, 체결에서 셈한 값을 읽는 규칙이 켜진 매수는 보류가 끝날 때까지
  [rule-engine/07](../rule-engine/07-rule-engine-core.md) 「빠진 체결이 있는 동안의 매수」가 정한 범위에서 거부한다.
- 주문가로 반영한 뒤에 참 체결가가 와도 누적이 같으면 평단과 쓴 돈이 고쳐지지 않는다.
- 예약이 이미 풀린 매수의 체결이 보류되면 반영될 때까지 그 돈이 가용에 남는다. 열린 시장가 매수의 실제 비용이
  예약보다 크면 그 차액이 남는다. 앞의 봇을 지우면 다음 잔고 동기화까지 미할당에 남는다.
- 추적기가 보류를 아는 동안과, 다시 띄운 뒤 폴러가 이력을 물었으나 온전히 읽기 전에 대사는 그 계좌의 그 종목을 고치지 않는다([trade/03-07](../trade/03-07-position-reconciler.md#체결을-다-반영했다고-말할-수-없는-종목-3958)).
- 보류한 행이 이력에서 사라진 채 서버를 다시 띄우면 만료되고 예약이 풀린다. 끝난 지 이틀이 지난 주문의 보류는
  다시 띄우면 예약이 풀리고 반영되지 않는다.
- 같은 행이 계속 오거나, 보류한 행이 사라졌는데 서버가 계속 돌거나, 체결이 있다고 본 뒤 체결 0의 행만 오면 스스로
  풀리지 않는다.
- 형이 깨진 행이 하나 있으면 그 계좌의 반영과 만료가 모두 쉰다.
- 번호 없는 체결의 행이 있으면 그 날의 열린 주문이 있는 동안 그 계좌의 만료가 쉰다. 그 주문의 봇을 지워야 끝난다.
- 보류된 날이 있는 동안 정지의 취소는 호출의 창 하나(1.15초)만큼 더 늦을 수 있다.
- 다른 날의 행은 다시 쓰인 번호의 다른 주문의 것일 수 있어 붙이지 않는다. 그것이 우리 체결이면 반영되지 않고 만료 뒤에
  예약이 풀려 그 돈이 가용에 남는다. 규칙의 판정에서도 빠지고, 보류가 아니라서 위의 거부에도 들지 않는다. 대사가
  드러낸다.
- 지운 봇의 실제 보유는, 그 종목을 가진 다른 봇이 있으면 대사가 그 봇의 외부 매수로 적는다. 다른 봇이
  있으나 그 종목을 갖지 않았으면 알리기만 하고, 계좌에 다른 봇이 없으면 대사가 돌지 않아 알리지도 않는다.

### 5.5 체결분의 단가의 한계 (#3989)

한 관측에 든 여러 체결은 그 묶음의 평균 단가 하나로 적는다. 그 밖에 §4.4의 금액의 불변식이 서지 않거나 단가가
실제의 체결가와 다를 수 있는 것은 아래뿐이다.

| 이름 | 동작 |
|---|---|
| A. 잔고의 평단으로 메운 체결 | 주문의 체결 금액을 모르고 보유의 평단을 쓴다(§11.4). 전량을 한 번에 메우므로 뒤의 체결분은 없다 |
| B. 주문가로 메운 관측 | 체결가를 모르면 주문가로 적는다(§5.4). 뒤의 관측의 누적 금액이 적은 금액보다 크면 그 체결분이 차이를 메워, 그 단가는 실제의 체결가에서 멀어질 수 있다. 크기는 앞의 수량에 비례해 위의 끝이 없고, 0 이하는 없다. 크지 않으면 온전한 관측이어도 체결가를 모르는 것으로 읽어 다시 주문가로 적는다. 마지막 관측이거나, 정정한 뒤 옛 번호의 누적이 더 늘지 않으면 차이가 남는다. 금액만 모르고 평균가(해외는 체결 단가)를 알면 그 값을 누적 평균으로 읽는다 |
| C. 누적 금액이 늘지 않은 관측 | 지정가와 스톱지정가는 B다. 시장가는 보류하고, 누적 금액이 적은 금액보다 커진 행이 오면 누적의 차이로 한꺼번에 반영한다. 적은 금액이 증권사의 누적 금액을 이미 넘었으면 온전한 행도 보류하고, 전량 체결이면 스스로 풀리지 않는다. 앞에 온전하지 않은 자료(반올림된 평균가만 온 큰 수량, 낮춰 고친 금액)가 있었을 때만 생긴다. 보류와 예약이 남고 보류의 알림이 드러내며, 봇을 지워 끝낸다. 그때까지 그 체결분의 보유와 `on_fill`이 늦고, 규칙의 판정은 §5.4의 한계와 같다 |
| D. 겹친 것인지 모르는 정정(§5.3) | 합은 추적이 센 누적의 금액과 같다. 접은 금액이 앞에 적은 것보다 늘지 않았으면 보류하지 않고 그 번호의 평균으로 적는다. 접은 금액이 적은 금액보다 커진 체결분이 차이를 메우고, 마지막이면 남는다 |
| E. 수량이 같은 채 바뀐 금액 | 그 번호의 다음 체결분에 든다. 정정으로 번호가 여럿이어도 다른 번호의 체결분에는 들지 않는다. 그 번호의 누적이 더 늘지 않으면 전량 체결된 뒤에도 반영되지 않는다 |
| F. #3989의 앞에 적힌 체결 | 그때의 누적 평균으로 적힌 단가를 고치지 않는다. 올릴 때 일부 체결된 채 열려 있던 주문의 마지막 관측이 온전했으면 뒤의 체결분부터 맞다. 그 관측이 주문가로 적혔거나 금액이 덜 온 것이었으면 뒤의 체결분이 B와 G처럼 그 차이를 떠안아 단가가 실제와 다르고, 합도 그만큼 어긋난 채 남는다. 차이를 메운 체결분의 다음부터는 맞다 |
| G. 금액이 일부만 온 관측 | 합은 증권사가 준 금액과 같다. 실제와의 차이는 아직 오지 않은 누적 금액까지다. 그 번호의 다음 체결분이 메우고, 그 단가는 B처럼 실제의 체결가에서 멀어질 수 있다. 그 번호의 누적이 더 늘지 않으면 남는다 |

## 6. FillReconcileScheduler — 백스톱 폴러

- 계좌별 인스턴스. running 동안 동작.
- **event-gated**: `OrderTracker.get_open_orders(account_id)`가 비고 늦은 체결
  감시 대상(§6.3)과 fallback 검증 항목(§11.4)도 없으면 폴하지 않고 idle(0콜).
  그 밖에는 `get_order_history`를 **사이클당 1콜** 호출.
- cadence **≥60s**. KIS rate budget(paper 5/min·live 20/min, 주문제출·잔고
  reconcile·fill poll이 동일 큐 공유)을 보호한다.
- `get_order_history` window는 **EOD 만료 전** 추적 open 주문의 가장 이른
  `submitted_date` 이후를 덮도록 잡고 pagination·당일 필터를 처리한다
  (추적 기록이 적히기 전에 본 체결은 무시되고 다음 폴이 멱등 흡수한다).
  만료가 이 open을 먼저 제거해 window를 좁히지 않는다 (§6.1 poll-first, §8 참조). 감시 대상이 있으면 그
  `submitted_date`도 window에 넣는다. 지난 날의 보류된 주문(§5.4)은 넣지 않는다.
- **지난 날의 보류**: 폴의 앞부터 보류가 있었으면 폴의 끝에서 그 번호의 날짜 하나를 하루의 기간으로 따로 묻고 같은
  차례로 다룬다. 날짜가 여럿이면 돌아가며 묻는다. 본 조회의 기간이 여러 날이면 오늘의 보류도 묻는다. 실패는 로그만
  남기고, 「목록 조회가 끝까지 오지 않음」의 셈을 바꾸지 않는다. 본 조회가 실패한 폴에서는 묻지 않는다.

### 6.1 기동 카치업 (catch_up_once)

재기동 시 `OrderTracker`는 영속이므로 open/partial 주문이 생존한다. 계좌별
`catch_up_once()`는 open이 있으면 `get_order_history`(submitted_at 이후,
pagination)를 **1회** 폴해 다운타임 중 발생한 체결을 `FillApplier`로 멱등
따라잡는다.

#### poll-first 순서 (복구가 EOD 만료보다 선행 — 정합성 invariant)

폴 사이클(`catch_up_once`·주기 루프 공통 코어 `_poll_and_apply`)은 **반드시**
다음 순서를 지킨다:

1. `get_open_orders`로 추적 open(non-terminal)을 **EOD 만료 전에** 읽고,
   늦은 체결 감시 대상(§6.3)도 읽는다. `from_date`를 그 중 가장 이른
   `submitted_date`로 잡는다(전일 open이 있으면 window가 그 영업일까지 거슬러
   올라간다 — §8 window invariant).
2. open 또는 감시 대상이 있으면 `get_order_history` 1콜로 다운타임 체결을 `FillApplier`로 멱등
   **복구**한다. 복구된 주문은 `filled`/`partially_filled`로 전이된다.
3. **2의 복구가 끝난 뒤**, 남아 있는 open buy capacity(`Σ(ordered_qty -
   recorded_filled_qty) > 0`)에 대해서만 §11 **잔고-역도출 fallback**을 적용한다
   (KIS paper 한정 기본 활성). ccld가 체결을 주면 capacity가 advance되어 fallback
   대상이 없으므로 자동으로 건너뛴다.
4. **2·3이 끝난 뒤에만** §8의 EOD 만료(`expire_stale`)를 돌린다.
5. 폴의 끝에서 스톱지정가의 감시(§6.4)를 판정한다.

이력을 끝까지 받지 못하면(`IncompleteListError`,
[07 「연속 조회」](07-kis-base-adapter.md#연속-조회)) 2에서 받은 행의 체결을 반영하고, 3과
4는 하지 않고, 5를 받은 행으로 판정한 뒤 그 폴은 실패로 끝난다. 3의 보유를 끝까지
받지 못하면 fallback과 4를 하지 않고, 5를 판정한 뒤 그 폴은 실패로 끝난다. 그 밖의
실패는 그 자리에서 폴을 끝낸다.

기동 카치업의 폴이 이렇게 끝나면 다시 시도하지 않고 바로 알린다
([알림](17-notification-events.md)). 결과는 `succeeded=False`이고 barrier(§7)는
적용되지만 `fill_reconcile_ready`는 선다. 뒤는 주기 폴이 잇는다.

순서 invariant: `get_order_history` 적용 → 잔여 open buy capacity에 한정한
`get_positions` fallback → `expire_stale`. fallback은 ccld 복구 **뒤**, 만료
**앞**에 위치해야 한다(§11.5). 만료를 fallback 앞에 두면 모의 당일 미반영 체결을
가진 open이 복구 전에 `expired`로 전이되어 fallback이 대상을 잃는다(§8 poll-first
회귀와 동형).

이 순서는 §7 barrier(fill 복구가 reconcile보다 선행)와 **하나의 순서
invariant**다. EOD 만료를 폴 **앞**에 두면, 전일 open이 다운타임 중 체결됐어도
복구 전에 `expired`로 전이되어 폴이 0콜로 끝나고, `catch_up_once`가
`succeeded=True`(applied=0)를 반환해 barrier의 external-buy 차단이 무력화된다.
그 결과 미복구 ante 체결(internal=0, broker>0)이 reconciler 의 self/external 분류로
**오귀속**된다(#1945 회귀). poll-first는 이를 구조적으로 막는다. `succeeded=True`는
폴이 실제 실행돼 다운타임 체결을 흡수했음을 의미하며, "만료로 open이 비어 0콜"은
성공으로 취급하지 않는다.

> 참고(#2352): 위 회귀에서 매칭 open 주문이 `expired`(terminal)로 사라지면
> reconciler 입장에서 `internal_qty == 0 && capacity == 0` 이 되어, 그 보유는
> "외부 매수" force-write 가 아니라 **미귀속 보유 detect-only**(보정 skip · critical
> 알림)로 분류된다([../trade/03-07-position-reconciler.md](../trade/03-07-position-reconciler.md)
> 미귀속 보유 절). 따라서 barrier 무력화의 잔여 위험은 "잘못된 force-write/자동
> 매도"가 아니라 "복구 지연된 보유의 오귀속 알림"으로 좁혀진다 — poll-first 순서
> invariant 가 근본 차단을 담당한다는 사실은 변하지 않는다.

### 6.2 steady-state 폴 루프 cooldown · late-ccld 차단기 회계 제외 (#2350)

체결이력 폴(`get_order_history` → `inquire-daily-ccld`)은 어댑터 전역 단일
`CircuitBreaker`를 주문·잔고 조회와 공유한다. 폴 타임아웃 누적이 차단기를 OPEN
시키면 같은 어댑터를 공유하는 treasury 잔고/포지션 동기화·주문 경로까지
broker-wide 로 차단된다(cross-concern 결합). 이를 끊기 위해 두 normative 규칙을
둔다.

**late-ccld `TimeoutError` 차단기 회계 제외 (normative)**: `get_order_history`
경로의 `TimeoutError` 계열(aiohttp timeout 포함, `TimeoutError` 하위)은 차단기
`record_failure()`에 **기록되지 않는다**(호출측 opt-out). 따라서 체결이력 폴이
반복 타임아웃해도 차단기는 OPEN 되지 않으며, **차단기 상태 변경 이벤트/알림도
발생하지 않는다**(`CircuitBreakerEvent`/`NotificationEvent`의 발생 조건을 좁힐 뿐
스키마/종류는 무변경 — [16-eventbus-integration.md](16-eventbus-integration.md)·
[17-notification-events.md](17-notification-events.md) unchanged). 회계 제외는
**late-ccld `TimeoutError` 에 한정**되며, 다른 실패는
[10](10-commission-info.md)의 「무엇을 세는가」의 표를 따른다. 다만 묻는 주문이 모두 지금 아래의 까닭 가운데 하나를
가진 조회는 어떤 실패도 기록하지 않는다(#3903). 하나라도 까닭이 없으면 그 표를 따른다. 성공은 기록한다.

- 그 날의 통보가 보류돼 있다(§5.4). 본 조회에서는 지난 날의 것만이다.
- 다시 띄운 뒤 그 날을 아직 보지 못했다(§5.4).
- 번호 없는 체결로 만료가 멈춘 지난 날의 열린 주문이다(§5.4).

그 조회가 계속 실패하는 동안에도 그 계좌의 거래는 이어진다. 그동안의 체결은 반영되지 않으므로 체결에서 셈한 값을
읽는 규칙이 켜진 매수는 [rule-engine/07](../rule-engine/07-rule-engine-core.md)이 정한 범위에서 거부한다. 세 번 이어지면 앞의 둘은 보류의 알림이나 못 본 날의
알림이, 셋째는 「체결 내역을 읽지 못함」이 난다([알림](17-notification-events.md)). 차단기 `check()` 통과는
그대로라 다른 concern 이 연 차단기에는 종속한다(주문 경로 보호 무변경). 어댑터 측
계약은 [10-commission-info.md](10-commission-info.md)·[07-kis-base-adapter.md](07-kis-base-adapter.md)
참조.

**steady-state cooldown (normative)**: 주기 루프(`_loop`)는 정상 사이클에서
`poll_interval` 고정 주기를 유지하되, **연속 broker-transient 실패** 시 다음 사이클
대기를 backoff 로 늘려 OPEN 갱신/타임아웃 연타를 흡수한다.

- **sequence**: n번째 연속 실패 직후 다음 사이클 sleep = `poll_interval × min(2^n,
  8)`. 즉 첫 실패 후 ×2, 이후 ×4, ×8(cap).
- **cap 근거**: 기본 `poll_interval` 60s 기준 상한 480s(=60×8). 이는 CB
  `recovery_timeout`(60s)·reconciler 주기(1800s)보다 짧아 복구 관측을 놓치지
  않으면서 OPEN 을 60s 주기로 갱신·연장하지 않는다. 480s 는 폴 사이의 간격의
  상한이다.
- **reset**: `_poll_and_apply`가 예외 없이 정상 완료되면 연속 실패 카운터를 0 으로
  리셋해 `poll_interval` 고정 주기로 복귀한다(성공 경로 주기 불변).
- **실패 집계 범위**: broker-transient 예외(`TimeoutError`·`CircuitOpenError`·
  `APIError`·`ConnectionError`/`OSError`)만 카운트한다. 그 외 예외(내부 버그류)는
  cooldown 의 backoff 대상이 아니며, 발생 시 **연속 실패 카운터를 0 으로 리셋**한다.
  따라서 선행 transient 실패로 backoff 가 올라가 있었더라도 내부 버그류 예외 직후의
  다음 사이클은 base `poll_interval` 로 복귀한다(내부 결함을 이전 backoff 로 계속
  잠재우지 않음). 경고 로그는 기존대로 남긴다(현행 동작 보존).
  `IncompleteListError`는 `APIError`이지만 세지 않고 카운터를 0 으로 리셋해 기본
  간격으로 다시 묻는다. 받은 체결의 반영과 감시가 늦어지지 않게 한다.
- **적용 범위**: cooldown 은 `_loop` steady-state 한정이다. 기동 카치업
  `catch_up_once`의 bounded backoff(§6.1, `CATCH_UP_MAX_ATTEMPTS`)는 **무변경·
  비간섭**이며, 기동 barrier(§7) 결정에 영향을 주지 않는다.

### 6.3 늦은 체결 감시 (#2705)

취소·만료로 종결된 뒤에도 그 주문의 체결이 관측될 수 있다(취소 요청이 접수되기
전의 체결, 만료 전에 관측되지 않은 체결). 이 체결도 반영한다(§4.1·§4.4). 다른 열린
주문이 없어도 이 체결을 관측하려고 감시 대상을 폴 게이트에 넣는다.

- **감시 대상**: `cancelled`·`expired`이면서 `recorded_filled_qty < ordered_qty`인
  행. 다음 둘 중 하나면 감시한다.
  - 종결 날짜가 오늘이다.
  - 종결 날짜가 어제이고, 이 프로세스가 오늘 성공한 폴을 아직 한 번도 하지 않았다. 끝까지 왔고 번호 없는 체결의 행만
    문제인 폴도 성공으로 친다.
- 종결 날짜는 `terminal_at`(UTC)을 계좌의 하루(§4.1)로 바꾼 달력 날짜다. 스케줄러는 마지막으로
  성공한 폴의 날짜를 메모리에만 둔다(저장 스키마·설정 키 없음). 재시작하면 어제
  종결된 행을 한 번 더 폴한다(멱등이라 무해하다).
- 감시가 체결을 잇는 대상은 번호의 날짜와 같은 날의 행뿐이다(§4.1). `rejected`·`failed`는
  일부러 감시하지 않지만, 같은 영업일에 다른 이유로 폴된 이력에 체결이 있으면
  이어 받는다.
- **호출 비용**: 감시 중에는 사이클(≥60s)마다 `get_order_history` 1콜(페이지
  수만큼)을 쓴다. 취소된 주문은 그날 하루와 다음 날의 첫 성공 폴까지 감시된다.
  만료는 제출일 뒤의 첫 성공 폴(보통 다음 날, 다운타임 뒤에는 재시작한 날)에서
  일어나므로, 만료된 주문은 만료된 날 하루와 그다음 날의 첫 성공 폴까지 감시된다.
  그동안 조회 구간(`from_date`)은 제출일까지 거슬러 올라가므로, 다운타임 뒤에는
  여러 날에 걸친다. 감시 대상의 조회는
  `idx_order_tracker_open(account_id, status)` 인덱스를 탄다.
- **Treasury 귀결**: 늦은 체결은 기존 `OrderFilledEvent` 정산식을 그대로 탄다
  ([treasury/03-treasury-model.md](../treasury/03-treasury-model.md)). 취소된 매수의
  취소 뒤에 기록된 체결은 예약이 이미 회수돼 `covered=0`이므로 체결액 전부가 `available`에서 빠지고
  `spent`에 더해진다(가용이 모자라면 음수가 되고 shortfall 경고가 난다). 만료된
  매수의 남은 예약은 다음 잔고 동기화 주기나 부팅 때 회수된다. 회수 전에 온 체결은
  남은 예약에서 차감되고 그 주문의 마지막 정산이 나머지를 회수한다. 회수 뒤에 온 체결은 취소된 매수와 같이 `available`에서
  빠진다. 매도는 예약이 없어
  `returned`·`available`에 더해진다.
- **이벤트**: `OrderFilledEvent`는 outbox로 한 번 나가고, 종결 이벤트는 다시 나가지
  않는다. 전략의 `on_fill`은 취소·만료를 통보받은 주문에 대해서도 불릴 수 있다.

알려진 한계:

- 「다음 날의 첫 폴」은 체결 폴이 밤에도 돌아 사실상 자정 직후다(주말 포함).
  데몬이 다음 날 내내 꺼져 있었다면 감시하지 않는다. 그 체결은 재조정이
  드러낸다.
- 모의 계좌의 당일 지연 반영(§2.1)은 당일의 감시가 덮는다. 실전 `TTTC0081R`의
  당일 반영과, 실전 이력이 취소된 원주문의 체결 누적을 돌려주는지는 확인하지
  못했다(§11.6). 돌려주지 않으면 그 경로에서는 효과가 없을 뿐이다.
- 재조정과의 이중 가산: 브로커 잔고에 늦은 체결이 보이는데 ante가 아직 반영하기
  전(≤ 폴 주기)에 재조정이 돌면, 단일 봇 계좌에서 「외부 매수」로 포지션을 맞춘 뒤
  늦은 체결이 한 번 더 더해질 수 있다. 다음 재조정이 「외부 매도」로 되맞춘다.
  여러 봇의 계좌는 미귀속 보유를 감지만 한다. 감시 대상은 재조정 self-check의
  용량에 들어가지 않는다. 받은 행의 대사는 마지막 이력이 끝까지 오지 않았으면 체결이 더 올 수
  있는 매도(상태 무관, 마지막 조회의 시작일 이후)가 있는 종목을 줄이지 않는다
  ([trade/03-07](../trade/03-07-position-reconciler.md#끝까지-오지-않은-보유-3958)). 보유는 온전하고 이력만
  끝까지 오지 않으면 이 창은 폴 주기가 아니라 이력이 올 때까지다.
- 모의 fallback의 이중 귀속: 같은 종목에 열린 매수 한 건과 늦게 체결된 취소 주문이
  함께 있고 잔고 초과분이 열린 주문의 수량과 같으면, fallback(§11)이 그 체결을
  열린 주문에 붙이고 뒤이은 이력 조회가 취소 주문에도 반영해 두 번 더해질 수 있다.
  모의 계좌에 한정되고 late-ccld 경보(§11.4)가 드러낸다.

### 6.4 스톱지정가의 감시 (#3858)

증권사의 스톱지정가의 동작 가운데 공식 문서로 닫히지 않은 것([#3844](https://github.com/joshua-jingu-lee/ante/issues/3844)의 표)이 틀렸을 때 사람에게 알린다. `stop_limit`인 주문만 본다. 자동으로 잇거나 고치지 않는다.

- **재료**: 폴이 시작할 때 읽은 주문과 그 폴의 이력의 행이다. 나와 다는 그때의 열린 주문과, 그 뒤에 적혀 이 폴에서 체결이 반영된 주문을 보고, 가는 거기에 늦은 체결 감시 대상(§6.3)을 더한다.
- **짝**: 행은 주문번호와 영업일로 가른다. 원주문번호도 영업일과 함께 견준다. 번호는 §4.1의 함수로 견준다.
- **보낸 값**: 종목, 수량, 조건 가격은 국내 어댑터가 보낸 꼴로 견준다. 숫자뿐인 종목코드는 여섯 자리로 채우고, 수량과 조건 가격은 정수로 자른다. 조건 가격은 차이가 1원 이상이면 다르다.
- **알림**: 수준은 error, 분류는 `trade`다. 제목은 [알림 스펙](../notification/notification.md)의 표가 정본이다.

| 감시 | 알린다 | 알리지 않는다 |
|---|---|---|
| 가 — 모르는 번호의 체결 | 원주문번호와 영업일이 대상 주문의 것이면 곧바로. 영업일, 종목, 방향, 수량이 같고 조건 가격이 같거나 비었으면 이어진 둘째 폴에서도 모르는 번호일 때. 맞는 주문이 여럿이면 하나를 내고 모두 적는다 | 체결이 0인 행. 추적기가 아는 번호. 다섯 가운데 하나라도 다른 행 |
| 나 — 조건 가격 | 자기 행을 처음 볼 때 조건 가격이 다르거나 비었으면 | 조건 가격이 같다. 한 번 확인한 뒤의 변화 |
| 나 — 내역에 없음 | 한 번도 보지 못한 자기 행이 셋째 폴에도 없으면 | 첫째와 둘째 폴 |
| 다 — 거부 | 자기 행의 거부 수량이 0보다 크면 곧바로. 같은 폴의 조건 가격의 알림은 내지 않는다 | |
| 다 — 취소 | 자기 행이 취소로 보이거나 원주문번호가 우리 것인 취소의 행이 있는 폴이 둘 이어지고 아직 열린 주문이면 | 다음 폴에서 열린 주문이 아니다(우리가 취소했다). 취소의 행 자신이 거부됐다. 둘째로 본 때가 제출일의 15:30(한국 시각)이거나 그 뒤다 |

- 폴의 횟수는 이력을 끝까지 받은 폴만 센다. 날짜가 정해지지 않은 행이 있는 폴도 끝까지 오지 않은 폴과 같이 센다. 이력이 끝까지 오지 않은 폴은 받은 행의 판정(가, 조건 가격, 거부, 취소)과 그 셈만 하고, 행이 없다는 것으로는 셈을 올리지도 지우지도 않는다. 가의 알림은 행마다, 나머지는 주문마다 한 번이다. 거부를 알린 주문은 뒤에 취소로 보여도 다시 알리지 않는다.
- 자기 행의 거부 수량이나 취소가 모름이면 알림 없이 경고 로그를 주문마다 한 번 남긴다.
- 15:30은 증권사가 스톱지정가를 자동으로 취소하는 정규장의 끝이다. 계좌의 `trading_hours_end`에서 읽지 않는다.
- 감시의 실패는 로그로만 남고 체결의 반영, 만료, 카치업의 결과를 바꾸지 않는다. 알림을 만들거나 발행하는 호출이 예외를 내면 그 알림을 들고 있다가 다음에 감시가 도는 폴에서 그것만 다시 낸다. 판정을 다시 하지 않으므로 그 주문이 끝났거나 15:30이 지났어도 낸다. 폴이 이력을 조회하지 않는 때에도 낸다. 들고 있는 알림이 100건을 넘으면 다음 판정에서 오래된 것부터 버리고 경고 로그를 남긴다. 폴러에 이벤트 버스가 없으면 로그만 남긴다.

알려진 한계:

- 마감이 늦춰지는 날에는 15:30 뒤에 밖에서 취소된 것을 놓친다. 15:30 전에 취소됐어도 둘째로 본 때가 15:30이거나 그 뒤이면 알리지 않는다. 실패한 폴의 백오프(§6.2)로 폴의 간격이 늘면 놓치는 구간도 는다.
- 목록이 끝까지 오지 않은 것이 아닌 까닭으로 폴이 실패하면 감시도 쉰다.
- 아직 확인하지 않은 주문(폴을 시작한 뒤에 적힌 주문도)의 전량 체결을 반영하고 그 폴이 실패하거나 끝나기 전에 서버가 멈추면, 그 주문의 조건 가격의 확인은 하지 않는다(다음 폴에서 그 주문은 이미 끝나 있다). 체결 자체는 반영되고 거래 기록에 남는다.
- 알린 기억과 들고 있는 알림은 메모리에만 있다. 재기동과 폴러의 재등록에서 사라져 같은 알림이 다시 나거나, 내지 못한 알림이 나지 않을 수 있다.
- 당일의 이력이 셋째 폴보다 늦게 보이면 주문마다 「내역에 없음」의 헛알림이 난다. 실제로 얼마나 늦는지는 확인하지 못했다.
- 폴러가 그 주문을 처음 보기 전에 이미 발동했고 조건 가격이 비어 있으면 「조건 가격이 다름」의 헛알림이 날 수 있다.
- 전송이 실패한 알림은 다시 내지 않는다.

### 6.5 정정한 주문의 번호 찾기 (#3946)

폴은 이력을 부르기 앞에서, 오늘의 열린 주문 가운데 번호를 모르는 것이 있으면 증권사의 살아 있는 주문을 한
번 묻는다([04](04-broker-adapter-interface.md)의 `living_orders()`). 없으면 묻지 않는다. 기한은 5초이고
실패는 로그만 남긴다. 게이트웨이도 모르는 주문을 취소하거나 정정하기 앞에서 같은 조회를 나눠 쓴다
([10](10-commission-info.md#에러-처리-및-재시도)).

판정은 순수 함수(`src/ante/trade/order_numbers.py`의 `living_number`)가 한다. 번호나 원주문번호가 그 주문의
번호인 행이 정확히 하나면 그 번호이고, 없거나 둘 이상이면 모름이다.

| 답 | 하는 일 |
|---|---|
| 새 번호 | 살아 있는 번호로 적는다 |
| 옛 번호 | 정정을 보내는 중이 아니고 이어진 두 폴이 같은 답을 주면 그 번호로 모름을 지운다. 게이트웨이의 물음은 세지 않는다 |
| 모름 | 그대로 둔다 |

- 그 정정을 적고 보내기를 마친 뒤에 묻기 시작한 답만 쓴다.
- 이어진 두 폴에서도 모르면 주문마다 한 번 알린다([알림](17-notification-events.md)).

**원주문번호로 붙이기**: 이력의 행이 체결을 가졌고 그 번호가 추적에 없으면, 이력의 같은 날짜의 행들의
원주문번호를 따라가 추적이 아는 번호에 닿는지 본다. 그 주문이 지정가이고 날짜가 같으면 §5.4로 답하고, 반영하면 그 번호를
그 주문에 붙인다. 살아 있는 번호는 바꾸지 않고 모름으로 둔다. 붙이는 것과 모름으로 두는 것과
반영은 한 트랜잭션이다. 스톱지정가는 붙이지 않고 §6.4가 알린다. 체결이 없는 행은 붙이지 않는다. 국내의 이력에는
그 행이 정정인지 밝히는 칸이 없다([04](04-broker-adapter-interface.md)).

알려진 한계:

- 증권사의 앱에서 정정한 주문은 새 번호에 체결이 올 때까지 알아볼 수 없다. 그동안 취소는
  우리가 아는 번호로만 나가고, 일부만 정정한 주문이면 새 번호가 살아 있어도 취소로 적힌다. 실전과 모의투자가
  같다.
- Ante가 정정한 적이 없는 주문이면 위는 #3946 앞과 같다. Ante가 정정한 주문을 앱에서 다시 일부만 정정했으면
  다르다: 앞에서는 취소가 끝난 번호로 나가 실패해 전량이 산 채 열린 주문으로 남았고, 지금은 우리 번호의 몫만
  끝나고 취소로 적힌다. 취소로 적히는 칸은 늘고, 증권사에 남는 수량은 앞보다 많지 않다. 남은 몫의 체결은 뒤에
  원주문번호로 붙어 반영되지만 그 예약은 이미 풀려 있다.
- 실전에서 물음에 답을 받지 못한 채 보낸 취소가 실제로 됐으면, 다시 물어도 산 것이 없어 모름이다. 다음 날의
  만료가 끝낸다. 정정이 나가 있는 동안 증권사가 취소를 먼저 받고 정정을 거부한 주문도 같다.
- 답을 잃은 정정 뒤의 다음 정정은 번호를 찾을 때까지 거부된다. 들어가지 않은 정정이면 실전은 이어진 두 폴
  뒤이고, 모의투자는 그날 내내다.
- 번호와 체결을 적는 트랜잭션은 도중의 취소에 끊기지 않는다. DB가 느리면 폴의 종료가 그 트랜잭션 하나의 끝까지
  늦어진다. 정정하지 않은 주문의 체결도 같다.
- 번호를 끝내 모르고 이력의 원주문번호도 비었으면 그 번호의 체결을 붙이지 못한다. 알림은 나고 만료는 그대로
  돈다.
- 알린 기억과 이어진 폴의 셈은 메모리에만 있다.

## 7. barrier ordering (재기동 무오분류)

기존 `ReconcileScheduler.start()`는 즉시 `run_once()`로 position 대사를 돈다.
fill 복구가 position reconcile보다 **반드시 선행**해야, reconciler가 미복구
ante 체결을 "외부 매수"로 오분류하지 않는다.

main 기동에서 각 계좌 `FillReconcileScheduler.catch_up_once()` **await 완료
후에만** `ReconcileScheduler.start()`를 시작한다. 단순 순서가 아니라 **awaited
hard barrier**다.

## 8. EOD 만료

제출일이 오늘(계좌의 하루, §4.1)보다 앞선 열린 주문(`open`·`partially_filled`)을
`expired`로 표기한다. 이 저장소가 내는 주문은 모두 당일 주문이라 제출일의 장이
끝나면 남은 수량은 더 체결되지 않는다. 무한 폴과 phantom pending을 방지한다.

만료 조건과 순서를 다음으로 못박는다(§6.1 poll-first의 한 축):

- **대상은 열린 두 상태**다. 부분 체결 주문은 체결분(`recorded_filled_qty`·
  `avg_fill_price`)이 그대로 남고 남은 수량만 끝난다. 증권사에 취소를 보내지
  않는다(추적기 표기만 한다). 제출일이 오늘인 주문은 상태와 무관하게 대상이 아니다.
- 만료는 같은 폴 사이클에서 **history 폴(복구)이 끝난 뒤에** 실행한다. 다운타임
  중의 체결은 만료보다 먼저 그 폴에서 반영되고, 만료 뒤에 관측된 체결은 §6.3
  감시가 반영한다. 그래서 복구되지 않은 체결분을 영구 만료하거나 "외부 매수"로
  오분류하지 않는다.
- **미발행 체결이 있는 주문은 만료하지 않는다**: 체결 이벤트 outbox(§10)에
  그 주문의 발행되지 않은 행이 있으면 이번 만료에서 빠지고, 그 행이 발행된 뒤의
  폴에서 만료된다. 불변식: Treasury의 만료 회수와 봇 정지의 회수는 주문마다 발행되지
  않은 행이 있는지 보고, 있으면 그 예약을 풀지 않는다(회수가 체결분까지 가용으로 돌려주지 않는다). outbox가 주입되지
  않은 구성(체결 이벤트를 즉시 발행)에서는 이 조건이 없다.
- **보류된 주문은 만료하지 않는다 (#3903)**: 보류(§5.4)가 풀린 뒤의 폴에서 만료된다. 같은 계좌의 다른 주문의 만료는
  그대로다.
- 만료가 폴 window를 좁히지 않는다: window의 `from_date`는 만료 **전** open의
  가장 이른 `submitted_date`로 잡혀, 전일 open의 다운타임 체결을 덮는다(§6.1
  window invariant). 폴이 실패하면 만료도 실행되지 않아, 미복구 체결분은 다음
  성공 사이클의 폴 window에 그대로 남는다.
- **스톱지정가도 같다 (#3867)**: 장이 끝나면 증권사에서 사라지지만(안내로 확인한 수준) 추적기는
  다음 날 위의 순서로 `expired`로 적는다. 그때까지 열린 주문의 조회에 남고 매수의 예약도
  묶인다. 접수 뒤에 증권사가 거부하거나 밖에서 취소된 것도 같다 — §6.4의 감시는 알리기만
  하고 풀지 않는다. 만료는 전략에 알리지 않는다.

알려진 한계:

- 체결 이벤트의 발행이 계속 실패하면 그 주문은 만료되지 않고 남은 예약이 묶인 채
  남는다. 발행 실패는 퍼블리셔의 경고·승격(§10.4)이 드러낸다. 퍼블리셔는 미발행
  행을 id 순서로 발행하고 한 행이 예외로 실패하면 그 드레인을 멈추므로, 그 뒤에 쌓인 다른
  주문의 체결도 발행되지 않고 그 주문들의 만료와 예약 회수도 함께 미뤄진다.
- 「발행됨」 표시는 EventBus가 구독자를 차례로 기다린 뒤에 선다. 구독자의 예외는
  버스가 삼키므로, Treasury 정산이 예외로 끝난 체결도 발행된 것으로 표시된다.
  퍼블리셔가 낸 체결의 발행됨은 정산과 기록의 구독자가 끝나고 전략의 훅이 줄에 들었다는
  뜻이다. 훅이 끝났다는 뜻이 아니다([bot/03](../bot/03-design-decisions.md) 「예외 격리」).
- 이력이나 fallback의 보유를 끝까지 받지 못하는 동안 지난 날의 주문은 열린 것으로
  남고 매수의 예약도 남는다. 이어지면 [알림](17-notification-events.md)이 드러낸다. 대사는 그
  매수를 세지 않는다. 연속 키를 읽을 수 없는 응답으로 만료가 쉴 때는 센다.
  그 주문의 취소 요청은 증권사에 보내지 않고 실패로 끝난다
  ([api-gateway](../api-gateway/api-gateway.md) 「취소/정정 설계 근거」).
- 조회 기간의 체결 내역이 쪽수의 한도(100쪽)를 정말로 넘으면 위의 상태는 스스로
  풀리지 않는다. 만료가 쉬어 조회의 시작일이 열린 주문의 제출일에 머물고 기간은
  날마다 는다. 받은 체결은 반영되고 알림은 6시간마다 이어진다.
- 번호를 모르는 채의 취소가 실제로는 됐어도 추적은 열린 채이고 매수의 예약이 묶인다. 그 봇의 삭제의 예산
  환수도 멈춘다. 날이 바뀐 뒤의 만료가 주문과 예약을 풀지만, 환수는 삭제를 다시 해야 된다(#3946). 모의투자는 살아 있는 주문을 묻지 못하므로, 답을 잃은
  정정의 뒤의 취소가 늘 이렇다. 다시 취소하는 작업의 취소는 회차마다 거부되고, 그 알림은
  [봇의 알림](../bot/05-notification-events.md)의 간격을 따른다.
- 만료된 주문의 체결 가운데 §6.3 감시 창이 끝난 뒤에 관측되는 것은 반영되지 않고
  재조정이 드러낸다(열린 주문의 만료와 같다).

## 9. 경계 (out of scope)

- tracker에 없는 broker 포지션(DB wipe·기능 배포 이전 주문)은 본 복구 대상이
  아니다 → reconciler 영역.
- 전략 `ctx.get_open_orders()`(live) 백엔드 연결은 별도 후속 이슈(유저스토리 #2).
- **체결기준 원장이 당일 반영되는 환경에서** 정합성은 REST 백스톱이 보장한다. **단 KIS 모의투자
  (`is_paper=true`) 당일 체결은 예외**다: 백스톱(`get_order_history`)이 일별
  결제기준이라 당일 주문내역 지연 가능성이 KIS 공식 근거로
  잔존하므로(POSTMAN v1.6 + attention_23 — tr_id 세대 무관), 백스톱만으로
  정합성이 구조적으로 보증되지 않는다(§2.1). 레거시 `VTTC8001R`은 이 지연이
  당일 0건으로 현실화돼 #1945류 캐스케이드가 재현됐고, 현행 신 `VTTC0081R`은
  모의 당일 체결을 반환하나(모의 한정 관측, 공식 보증 아님) 공식 일별 원장
  경고는 잔존한다. 이 모의 당일 gap 가능성은 §11 잔고-역도출 fallback(체결기준
  잔고 즉시반영, 백스톱 지연/유실에 무관한 멱등 백스톱 방어선)으로 닫는다.
  `EXCG_ID_DVSN_CD`·신 tr_id 효과 확인은 **모의(`VTTC0081R`) 한정으로 #2317
  라이브 A/B + #2353 측정 확인 완료**다(모의 측정 결과를 실전 검증 근거로 쓰지
  않는다). 잔존 라이브 의존은 ① **실전 ccld(`TTTC0081R`) 검증** — 당일 반영
  여부·응답 형식·지연 폭(D+1 vs 장중 분 단위) 전부 미검증 — 과 ② **실전 활성
  gate**(§11.6 — capability/config flag 분리, canary 검증 후 활성) 2개이며,
  실전 전환 시 검증 전까지 fallback live 활성을 금지한다(§11.6/§11.7
  known-limitation).

## 10. 체결 이벤트 transactional outbox (#1949)

commit↔publish crash window(§5.2)를 닫는 durability/at-least-once 메커니즘.
구현체: `src/ante/trade/fill_outbox.py`(`FillOutbox`, `FillOutboxPublisher`).

### 10.1 outbox 테이블 (`fill_outbox`)

테이블 정의: [`fill_outbox`](../../architecture/generated/db-schema.md#fill_outbox) (코드의 DDL에서 생성된다).
`payload`는 `OrderFilledEvent`의 생성자 인자 JSON이고 `event_id`·`timestamp`는 담지 않는다 — 발행 때 만든다(`FillApplier._build_payload`).

`UNIQUE(fill_dedup_key)` + `ON CONFLICT DO NOTHING`으로 같은 체결의 중복 outbox
row 생성을 막는다(같은 fill을 두 번 관측해도 row 1개).

### 10.2 결정적 `fill_dedup_key`

`fill_dedup_key = f"{order_id}:{canonical(confirmed_cumulative)}"`.

- `confirmed_cumulative`는 §4.3 `record_fill`이 CAS `RETURNING
  recorded_filled_qty`로 **확정**한 누적값이다(입력 `observed_cumulative`가
  아니다). 같은 advance 경계는 항상 같은 확정값을 내므로 키가 결정적이다.
- `canonical(value)` = `repr(float(value))`. SQLite REAL·Python `float`은 모두
  IEEE754 double이며 `repr`은 round-trip을 보장하는 최단 표현이라, 재전달 시
  키 비결정성이 없다. 고정 소수 포맷(`f"{:.Nf}"`)은 유효 자릿수를 잘라 서로 다른
  체결량이 같은 키로 충돌할 수 있어 쓰지 않는다.

### 10.3 원자 INSERT (FillApplier)

`FillApplier._apply_locked`의 체결 적용 `Database.transaction()` **안**에서
recorded advance + `TradeRecord` insert + `PositionHistory.on_trade`와 함께
outbox row를 INSERT한다. commit 성공 = 이벤트 영속 보장. (outbox 미주입
fallback 경로는 #1949 이전과 동일하게 commit 직후 직접 1회 발행하며, 이 경로는
crash window가 잔존하고 빈 `fill_dedup_key`를 쓴다.)

### 10.4 퍼블리셔 워커 (`FillOutboxPublisher`)

- **순서 불변식**: row마다 **publish 성공 → mark_published** 순서를 지킨다
  (역순 금지). publish가 실패(예외)하면 마킹하지 않아 다음 사이클·기동에 재전달
  한다(at-least-once).
- **취소로 끝난 행**: 구독자가 취소로 끝난 행은 미발행으로 두고 다음 행으로 간다.
  그 행은 다음 조회에서 다시 나가므로 뒤의 행보다 늦을 수 있다.
  취소 가운데 드레인을 끝내는 것은 발행기 자신의 취소뿐이고, 그렇게 끝난 발행기도
  `stop()`이 부른 끝이 아니면 다시 뜬다. 구독자가 예외도 취소도 아닌 것으로 끝난 행은
  취소로 끝난 행과 같다. 프로세스를 끝내는 것과 제 코루틴의 닫힘은 그대로 올라간다.
- **다시 뜨기**: 발행기의 태스크가 `stop()`이 아닌 까닭으로 끝나면 오류 로그와 알림을 내고
  간격을 늘려 가며 다시 띄운다. 횟수의 상한은 없다. 간격은 드레인의 간격에서 시작해 두 배씩
  8배까지 늘고 행이 하나라도 발행됨으로 적히면 처음으로 돌아간다. 로그는 매번이고 알림은 6시간에 한
  번이다. 알림의 실패는 발행을 막지 않는다. 알려진 한계: 행을 내고 끝나기를 되풀이하면
  간격이 늘지 않아 드레인의 간격마다 다시 뜬다. 발행기를 끝내는 체결이 앞에 쌓이면 그 뒤의
  체결은 다른 봇의 것도 쌓인 하나마다 드레인의 간격만큼 늦는다.
- **기동 재전달**: `catch_up_once()`가 미발행 row를 id 오름차순으로 한 번 드레인
  한다. main 기동에서 소비자 구독·체결 catch-up 이후 await하여, commit-후-crash로
  미발행된 이벤트를 재전달한다.
- **드레인 트리거**: `FillApplier`가 실전 체결을 enqueue한 직후 `notify()`로 워커를
  깨운다.
  주기 루프(`start()`)는 통지 누락에 대한 백스톱이다.
- **graceful stop**: `stop()`은 루프와 예약된 다시 띄우기를 취소하고 끝을 기다린다. 루프가
  무엇으로 끝났든 그것을 예외로 내지 않는다. 종료의 기한이 이 기다림의 도중에 닿으면 루프를
  다시 끊고 끝을 기다린 뒤 보통으로 돌아와 종료의 다음 차례로 간다. 기동이
  실패하거나 종료의 기한이 발행기의 앞에서 닿아도 출구가 DB를 닫기 전에 부른다. 미발행 row는 outbox에 durable
  하게 남아 다음 기동의 `catch_up_once`가 재전달한다(무손실). 전략의 훅은 이 기다림에 들지
  않는다. 봇의 종료가 상한 안에서 거둔다.

### 10.5 가상 체결의 outbox 정책

`VirtualExecutor`(`src/ante/bot/providers/virtual.py`)는 가상 체결을 `FillApplier`의
direct 진입점(`apply_direct_fill`)으로 적용한다. OrderTracker(CAS)는 거치지 않고,
멱등 키는 내부 `order_id`(결정적 `trade_id`)다. 가상 체결은 거래와 보유와 outbox 행을
한 트랜잭션으로 쓰고 그 자리에서 한 번 발행한 뒤 발행됨으로 적는다. 발행이 끝나지
못한 행은 퍼블리셔나 다음 기동이 재전달한다. 키는 `order_id:수량`이다. 빈키는
outbox가 없는 구성에만 있다.

기록된 가상 체결은 그 뒤에 처리가 끊겨도 실패로 끝나지 않고, 기록되지 않은 주문은 실패로
끝난다(#3905). 예외는 [api-gateway](../api-gateway/api-gateway.md#이벤트-연동)의 「요청의 끝」의 한계다.

정지가 발행을 끊은 매수의 예약은 봇 정지의 회수가 풀지 않고, 재전달의 정산이 지출로 옮긴다
([treasury/03-treasury-model.md](../treasury/03-treasury-model.md) 「취소/실패」).
퍼블리셔가 다른 체결의 구독자(전략의 훅은 아니다)를 기다리는 동안에는 그 정산이 늦어진다.

## 11. position-derived bounded fallback (모의 당일 체결, #2314)

§2.1에서 본 모의 당일 gap(백스톱 `get_order_history`가 0건, 잔고는 즉시반영)을
닫는 **두 번째 입력 경로**다. 백스톱이 당일 체결을 주지 못할 때, 잔고
(`get_positions`, 체결기준 즉시반영) 증분에서 self-submitted 체결을 **보수적으로
역도출**해 `FillApplier.apply_cumulative`로 멱등 수렴한다. fallback은 **새 권위자를
만들지 않으며**, §5 FillApplier 단일 멱등 choke point를 그대로 재사용한다.

본 절의 normative 문장은 **KIS paper(`is_paper=true`) 한정 기본 활성**을 전제로
한다(§11.6). live 적용 범위는 §11.6 gate(실전 `TTTC0081R` 검증 포함)에 따른다.

**fallback 방향 한정 — buy-only (normative, #2351):** 본 fallback 은 **매수(buy)
방향에만 적용**한다. 잔고 excess(`broker_qty - internal_account_qty > 0`)에서 미반영
self **매수**를 역도출하며, `(account_id, symbol, side="buy")` 의 추적 open buy 만
귀속 대상이다(§11.3). **매도(sell) 방향으로는 fallback 을 적용하지 않는다.** 잔고
총량 감소에서 매도 체결을 합성(synthesize)하는 것은 buy-side 보다 비가역 위험이
크고(CAS 단조 advance 의 매도판이 잘못된 차감을 되돌릴 수 없음), 신 tr_id
(`VTTC0081R`, #2349) 적용 후 모의 당일 ccld 가 행을 반환해 지연창이 폴 주기 수준으로
축소되므로 효익도 작다. 미반영 self **매도**의 외부 오라벨링/force-write 방지는
position-derived fallback 이 아니라 **reconciler 의 sell-side self-check 대칭
확장(#2351, `../trade/03-07-position-reconciler.md`)**이 담당하며, 실제 매도 체결
복구는 ccld 백스톱에 위임한다. sell-side 항목 상세는 §11.7 참조.

### 11.1 account-level excess 산식 (overfill 금지)

fallback의 관측 누적량 산출 기준은 **계좌 수준 excess**다:

- `excess = broker_qty(get_positions) - internal_account_qty`.
- `internal_account_qty` = 해당 `(account_id, symbol)`에 대한 **전체 내부 포지션
  합**(특정 bot이 아닌 계좌 전 bot 포지션의 합). 이렇게 해야 기존 보유·타 bot
  포지션·외부 매수가 broker_qty에 혼입돼 있어도 그 분을 차감해 **self 미반영분만
  남긴다**.
- `excess`는 **self-order capacity 한도로 clamp**하되, fallback 적용 자체는 아래
  §11.3의 **full-fill 정확매칭 조건**(`excess == ordered_qty`인 유일 미복구 open
  buy)으로 더 협소화한다. broker_qty에 숨은 외부 매수가 섞여 있어도 정확매칭이
  아닌 excess는 fallback이 **취하지 않아 overfill을 구조적으로 금지**한다.
- `excess ≤ 0`이면 fallback 대상이 없다(no-op).

### 11.2 적용 순서 (§6.1 poll-first 확장)

§6.1 폴 사이클은 **반드시** 다음 순서를 지킨다(순서 invariant):

1. `get_order_history` 적용(§6.1-2). ccld가 체결을 주면 capacity가 advance된다.
2. **남은 open buy capacity(`Σ(ordered_qty - recorded_filled_qty) > 0`)에
   대해서만** `get_positions` 기반 fallback(본 §)을 적용한다. ccld가 이미 채운
   주문은 capacity가 0이라 자동 제외된다.
3. **그 다음에** §8 `expire_stale`을 실행한다.

ccld가 당일 체결을 주는 정상 환경에서는 ccld가 `recorded_filled_qty`를 advance해
잔고 excess(`broker_qty - internal_account_qty`)가 **0**으로 수렴하므로 fallback이
**본질적으로 no-op**이다(부분 체결로 open이 남아도 그 잔량만큼 `excess`도 함께
줄어 `excess == 0` → no-op이다 — no-op의 실제 조건은 `capacity == 0`이 아니라
`excess == 0`이다; 부분 체결된 open 주문은 capacity>0이어도 excess가 0이면
fallback이 취하지 않는다). 즉 fallback은 모의 당일 0건 gap에서만 실효한다.

### 11.3 self-order capacity 매칭 — full-fill 정확매칭 한정 (비귀속 보수, buy-only)

fallback의 귀속 대상은 OrderTracker의 self-order capacity로 한정하되, **잔고
excess가 그 유일 주문의 주문 수량과 정확히 일치하는 full-fill 케이스에만**
적용한다(#1950 self/external 경계 재사용). **귀속 대상은 `side="buy"` 추적 주문에
한정한다(buy-only 명시 한정, #2351)** — 매도 방향 합성은 비채택이며(§11 도입부),
미반영 self 매도는 reconciler sell-side self-check(`../trade/03-07-position-reconciler.md`)
가 처리한다:

- `capacity = Σ(ordered_qty - recorded_filled_qty)` — `(account_id, symbol,
  side="buy")`의 **non-terminal**(`open`·`partially_filled`) 추적 주문 미체결 잔량.
- fallback은 다음 조건을 **모두** 만족할 때만 적용한다(결정적 full fill 귀속):
  1. 그 `(account_id, symbol, side="buy")`에 대한 **추적 open buy 주문이 정확히
     하나**다.
  2. 그 유일 주문이 **미복구 상태**(`recorded_filled_qty == 0`)다. 즉 ccld가 부분
     도 반영하지 않은, 잔고에서만 관측되는 주문이다.
  3. 그 symbol의 잔고 excess(`broker_qty(symbol) - internal_qty(symbol)`)가 그
     주문의 **`ordered_qty`와 정확히 일치**한다(`excess == ordered_qty`).
- 위 세 조건을 모두 만족하면 **full fill로만** advance한다:
  `observed_cumulative = ordered_qty`. 이 절대 누적값을 그 주문의
  `broker_order_id`로 `FillApplier.apply_cumulative`에 넘긴다(§5 계약은 절대
  누적값을 받으며, CAS가 delta를 산출한다).
- **부분 체결·모호한 excess(`excess != ordered_qty`)는 fallback을 적용하지
  않는다**(미적용). 부분 분량 귀속(`min(excess, capacity)`)은 **본 스펙 비채택**
  이다 — 잔고는 총량만 주므로 partial excess가 self 부분 + 동시 외부 매수의
  혼재인지 결정할 수 없고, partial 귀속은 그 외부분을 self로 **비가역 흡수**할 수
  있기 때문이다(CAS 단조 → late ccld가 실제 self 누적을 줘도 no-op, §11.4·§11.7).
  미적용분은 **D+1 ccld 백스톱이 결제기준 원장으로 반영될 때까지 대기**(지연
  반영)하며, 그 동안 동일 미반영 체결에 §03-07 reconciler 의 self_submitted 분기
  (보정 skip · 원장 미advance · 재검출 가능, #1950)가 적용 가능한 경로면 그쪽을
  우선한다.
- **다중 self-order(같은 symbol에 둘 이상의 open buy) 또는 다중 bot 동일 symbol
  은 fallback을 적용하지 않는다**(미적용). 잔고는 총량만 주므로 excess를 어느
  주문에 얼마씩 귀속할지 결정할 수 없어, 보수적으로 외부/혼재 위험을 회피한다.
  이는 §11.7 **bounded known-limitation**이다. 2026-06-12 **모의(`VTTC0081R`)
  측정(#2353)**으로 ccld의 ODNO 단위 분리 식별은 **가능 확인**됐다(동일 symbol
  4건 주문 전부 개별 ODNO row — **모의 한정 측정**이며 실전 재확인은 §11.7 실전
  검증 항목에 포함한다). 그럼에도 FIFO·비례 배분 등 다중 귀속 완화는 **비채택
  유지**한다 — ① 부분체결 추적은 미검증(잔고는 총량만 제공), ② #2349(신세대
  tr_id)로 모의 당일 ccld 가 정상 반환되어 fallback 개입 창이 축소돼, 잔여 효익
  대비 비가역 흡수 위험이 크다(#2353 adjudication 2026-06-12).

이 full-fill 정확매칭 조건은 partial 귀속이 동시 외부 매수를 self로 흡수하는
경로(예: ante 미체결 100, self 부분 미기록 50, 숨은 외부 매수 10 → partial
`excess 60`)를 **fallback 대상에서 제외**한다(`60 != 100` → 미적용). 이 케이스는
D+1 ccld 백스톱으로 반영되며, fallback이 외부분을 흡수하지 않는다. 단 외부 매수가
**정확히** 주문 수량을 채우는 협소 케이스(self 부분 + 외부 = ordered_qty)는
§11.7 bounded known-limitation으로 남는다.

### 11.4 멱등성과 avg_price 한계 (late-ccld no-op)

- **멱등**: fallback이 `apply_cumulative`로 누적을 advance한 뒤, 나중에
  `get_order_history`가 같은 체결을 반환해도 `record_fill` CAS의 단조성
  (`recorded_filled_qty < :c`)으로 **no-op**이 된다(§4.4·§5). 같은 체결을 잔고
  경로·ccld 경로로 몇 번 관측하든 포지션은 정확히 1회 반영된다.
- **late-ccld 불일치 reconcile alert (over-attribution 관측, normative)**:
  fallback이 full fill(`observed_cumulative = ordered_qty`)로 advance한 뒤, D+1
  ccld가 그 주문에 대해 **더 낮은 절대 누적**(`recorded_filled_qty`보다 작은 실
  체결 누적)을 반환하면 CAS 단조성으로 **no-op**이라 잔고가 흡수했던 분(예:
  §11.7의 협소 외부 매수)을 사후 정정할 수 없다. 이는 비가역이므로 정정은 못
  하나, **`PositionMismatchEvent`/`NotificationEvent` reconcile alert로
  surface**해 잠재 over-attribution을 침묵 흡수하지 않고 관측 가능하게 한다.
  alert는 `(account_id, broker_order_id)`, fallback이 advance한 누적
  (`recorded_filled_qty`), ccld가 반환한 더 낮은 절대 누적, 차이를 싣는다. 이
  경보는 §11.7 bounded known-limitation(협소 외부 흡수)을 **운영 관측 가능**하게
  만드는 백스톱이다.
- **bounded fallback-verification 폴 (alert 도달성, normative)**: fallback이
  주문을 full fill(`recorded_filled_qty = ordered_qty`)로 올리면 그 주문은
  `filled`(terminal)가 되어 다음 사이클 `get_open_orders`에서 빠진다. 이때
  §6.1·§11.2의 event-gated 폴이 open만 게이트로 삼으면 ccld를 더 폴하지 않아 위
  late-ccld alert가 **도달 불가(dead code)** 가 된다. 따라서 fallback이 advance한
  주문을 **in-memory verify set**(`broker_order_id → {fallback이 advance한
  recorded, submitted_date}`)에 등록하고, 폴 게이트를 **open이 있거나 verify set이
  비어있지 않으면** ccld를 폴하도록 확장한다(open·verify가 둘 다 없으면 여전히
  미폴 — §11.2 rate budget 유지). 폴 window의 `from_date`는 verify 항목의
  `submitted_date`까지 거슬러 덮어 ccld가 그 주문을 관측할 수 있게 한다. ccld가
  verify 주문에 대해 `recorded`보다 **낮은 양수 누적**을 주면 위 alert를 발행하고
  그 항목을 verify에서 제거하며, 동일/높은 누적(정상 advance/멱등)이면 조용히
  제거한다. verify set은 **bounded**다: ccld 1회 관측 시 제거되고, 그 전이라도
  영업일 경계(`submitted_date < today`, §8 `expire_stale`과 같은 D+1 경계)에
  정리되어 무한 누적되지 않는다. verify set은 **in-memory 보조 상태일 뿐**이며
  OrderTracker/positions/trades/outbox를 직접 수정하지 않는다(§11.8 단일 권위
  보존).
- **보류 (#3903)**: 보류된 매수(§5.4)는 fallback이 메우지 않는다. 잔고 평단이 0이거나 유한하지 않으면 반영하지 않고
  그 주문을 보류한다.
- **avg_price 근거**: fallback의 평균 체결가는 **잔고 평단(`get_positions`)**을
  근거로 쓴다(잔고가 제공하는 유일한 가격 정보). 주문가가 아니다(§5.5의 A).
- **known-limitation(정정 없음)**: fallback이 먼저 쓴 `avg_fill_price`는 나중에
  ccld가 실체결가를 반환해도 **정정되지 않는다**. late-ccld가 같은 누적량을
  주면 §11.4 멱등으로 no-op이라 가격 update 경로를 타지 않기 때문이다(잔고 평단
  근거가 유지된다). 가격 정밀도 정정은 라이브 체결-level 데이터 계약이 필요한
  out-of-scope(§11.7).

### 11.5 EOD/terminal 상호작용

- **terminal 제외**: `cancelled`·`rejected`·`failed`·`expired` 등 terminal로 전이
  된 주문은 fallback 대상이 아니다(non-terminal capacity만 대상).
- **expire_stale은 fallback 후**: §11.2 순서대로 `expire_stale`은 fallback이
  끝난 뒤 실행한다. 만료를 fallback 앞에 두면 모의 당일 미반영 체결을 가진 open이
  복구 전에 `expired`로 전이되어 fallback이 대상을 잃고, §8 poll-first 회귀
  (미복구 체결의 "외부 매수" 오분류)가 재현된다.
- **verify set EOD 정리**: §11.4 bounded fallback-verification의 in-memory verify
  set은 `expire_stale`과 같은 영업일 경계에서, `submitted_date < today`(D+1 이후)인
  항목을 정리한다. 당일 항목은 그날의 late-ccld 검증을 위해 유지하며, ccld가 한 번
  관측되면 그 전이라도 즉시 제거된다(bounded — 무한 누적 방지).

### 11.6 적용 범위 (모의 기본 · 실전 분리)

- **KIS paper(`is_paper=true`) 한정 기본 활성**. KIS 공식 일별 결제기준 원장의
  당일 지연 **가능성**(tr_id 세대 무관)에 대한 멱등 백스톱 방어선으로 기본
  켠다. 신 tr_id(`VTTC0081R`)가 모의 당일 체결을 정상 반환하면 fallback은
  excess 0 수렴으로 no-op이라(§11.2) 기본 활성이 정상 동작을 바꾸지 않는다.
- **live는 capability/config flag로 분리**한다. `EXCG_ID_DVSN_CD`·신
  tr_id(`VTTC0081R`)의 **당일 반영 효과는 모의(`VTTC0081R`) 한정으로 #2317
  라이브 A/B + #2353 측정으로 확인됐다**(레거시 `VTTC8001R` 0행 vs 신
  `VTTC0081R` 당일 반영, #2349 적용 — 모의 측정 결과를 실전 검증 근거로 쓰지
  않는다). 실전 ccld(`TTTC0081R`)의 당일 반영 여부·응답 형식·지연 폭(D+1 vs
  장중 분 단위)은 **전부 미검증**이라, live 활성은 ① **실전 `TTTC0081R`
  검증** 완료와 ② 잔여 실전 의존(§11.7) 해소 뒤에만 허용한다 — 검증 전까지
  fallback live 활성을 금지한다(known-limitation §11.7).

### 11.7 bounded known-limitation

본 fallback은 잔고가 **총량(누적)만** 제공한다는 한계 위에서 보수적으로
설계됐고, 다음은 **bounded known-limitation**으로 선언한다:

- **협소 외부 흡수(paper-only, 정직한 한계 선언)**: 본 fallback은 "외부 매수를
  self로 흡수하지 않는다"를 **단정하지 않는다**. full-fill 정확매칭
  (`excess == ordered_qty`, §11.3)은 partial 혼재(`excess != ordered_qty`)를
  제외하지만, **외부 매수가 정확히 주문 수량을 보충하는 협소 케이스**(self 부분
  미기록 + 동시 외부 매수의 합이 우연히 `ordered_qty`와 같아 `excess ==
  ordered_qty`가 되는 경우)에서는 fallback이 그 **외부분까지 self로 비가역
  흡수**할 수 있다(CAS 단조 → late ccld가 실제 더 낮은 self 누적을 줘도 no-op).
  이를 **paper-only bounded known-limitation**으로 명시한다. 위험창이 협소한
  근거: ① paper는 테스트 환경이라 동일 symbol 동시 외부 매수가 드물다, ②
  full-fill 정확매칭 조건이 위험창을 `excess == ordered_qty` 정확 일치로
  협소화한다(임의 partial은 §11.3에서 제외), ③ §11.4 late-ccld reconcile alert가
  사후 over-attribution을 **관측 가능**하게 한다(침묵 흡수 아님). 같은 미반영
  체결에 #1950의 **가역 skip**(보정 skip · 원장 미advance · 재검출 가능, §03-07)이
  적용 가능한 경로에서는 그 가역 경로를 **우선**한다(비가역 fallback보다 안전).
  live 확장은 §11.6 gate(실전 `TTTC0081R` 검증 포함, 검증 전 활성 금지)
  뒤에만 허용한다.
- **다중 self-order/다중 bot 동일 symbol 미적용**(§11.3): 유일 open buy일 때만
  귀속. 다중이면 fallback 미적용(외부 검출 지연 = 매칭 주문 해소 시점 ≤ EOD,
  reconciler §03-07 경계와 동형). 2026-06-12 **모의(`VTTC0081R`) 측정(#2353)**으로
  ccld는 동일 symbol 동시 다중 주문을 **개별 ODNO row 로 분리 식별 가능**함이
  확인됐다(식별 불가가 아님 — **모의 한정 측정**이며 실전 재확인은 아래 잔존
  실전 의존 항목에 포함한다). 그럼에도 다중 귀속(FIFO·비례 배분 등)은 **정책상
  비채택 유지** — 부분체결 추적 미검증 + #2349 로 fallback 개입 창 축소(잔여 효익
  대비 비가역 흡수 위험, §11.3·#2353 adjudication). 본 항목은 **bounded
  known-limitation** 지위를 유지한다.
- **partial-fill 추적 한계 (bounded known-limitation 확정)**: 잔고는 누적
  총량만 주므로 부분 체결의 중간 경로를 재구성하지 못한다. fallback은
  `recorded_filled_qty == 0`인 미복구 주문에 한해 `excess == ordered_qty`일 때만
  full fill로 advance하며, 그 외 partial excess는 D+1 ccld 백스톱에 위임한다
  (미적용). 이 한계는 **확정**이다 — 근거: ① 잔고는 종목 총량(`hldg_qty`)만 제공해
  주문 단위 부분 분량을 구분하지 못하고, ② 부분체결의 중간 경로가 잔고에서
  재구성되지 않는다(#2353 adjudication 2026-06-12). 추후 라이브에서 부분체결
  중간 경로가 실측되면 reopen 가능하다(현 시점 추가 측정 없이 확정).
- **sell-side fallback 미적용 (buy-only 명시 한정, #2351)**: position-derived
  fallback 은 **매수 방향에만** 적용한다(§11/§11.3). 모의 ccld 지연은 방향 무관
  (§2.1)이라 미반영 self **매도**도 `broker_qty < internal_qty` gap 을 만들지만,
  잔고 총량 감소에서 매도 체결을 합성하는 것은 비가역 위험(CAS 단조 매도 advance
  를 되돌릴 수 없음)이 커 **비채택**한다. 대신 이 sell-side gap 은 두 권위로 처리
  한다: ① **reconciler sell-side self-check 대칭 확장**(`../trade/03-07-position-reconciler.md`,
  #2351)이 미반영 self 매도를 외부 청산/일부 매도로 오라벨링·force-write 하지 않고
  detect-only(보정 skip + info 이벤트)로 두며(buy-side #1950 대칭), ② 실제 매도
  체결 복구는 **ccld 백스톱**(`get_order_history`)에 위임한다(매도 fill 합성 없음).
  reconciler sell-side 의 bounded known-limitation(혼재 `0 < sell_capacity < deficit`
  의 이중 차감/PnL 누락 잔존, 총량 기반 검출 지연 ≤ EOD)은 buy-side 협소 외부
  흡수와 **동형**이며 그 문서에 선언한다.
- **avg_price 정정 없음**(§11.4): 잔고 평단 근거 유지, ccld 실체결가로 사후
  정정 안 함.
- **잔존 실전 의존**: `EXCG_ID_DVSN_CD`·신 tr_id의 당일 반영 효과는 **모의
  (`VTTC0081R`) 한정으로 #2317 라이브 A/B + #2353 측정 확인 완료**다(레거시
  `8001R` 0행 vs 신 `0081R` 당일 반영 — 모의 측정 결과를 실전 검증 근거로 쓰지
  않는다). multi-order/partial 식별 의존도 **#2353으로 종결**됐다(**모의 한정
  측정** — multi-order 식별 가능 확인·다중 귀속 완화 비채택 확정, partial 추적
  한계 확정; 실전 재확인은 아래 실전 검증 항목에 포함). 잔존 라이브 의존 항목은
  ① **실전 ccld(`TTTC0081R`) 검증** — 당일 반영 여부·응답 형식·지연 폭(D+1 vs
  장중 분 단위) 전부 미검증 — 과 ② **실전 활성 gate**(§11.6)이며, 실전 전환 시
  검증 전까지 fallback live 활성을 금지한다.

### 11.8 FillApplier 단일 권위 (직접 수정 금지)

fallback도 **반드시 `FillApplier.apply_cumulative` 경로로만 수렴**한다. fallback이
`OrderTracker`(`recorded_filled_qty` CAS)·`positions`·`trades`·`fill_outbox`를
**직접 수정해서는 안 된다**. 산출한 보고(누적은 `ordered_qty`, 가격은 잔고 평단, §11.3 full-fill 정확매칭)를 `apply_cumulative`에 넘기면, §5의 단일 트랜잭션
(CAS advance + TradeRecord +
PositionHistory.on_trade + outbox INSERT)과 commit-후 1회 이벤트 발행, §5.1 crash
원자성, §10 결정적 `fill_dedup_key`가 그대로 적용된다. 이로써 fallback은 새
권위자를 만들지 않고 position ownership invariant(Trade 모듈 단일 소유)를
보존한다.
