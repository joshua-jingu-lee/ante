# Treasury 모듈 세부 설계 - 자금 관리 모델

> 인덱스: [README.md](README.md)

# 자금 관리 모델

### 계층 구조

```
전체 계좌 잔고 (Account Balance)
├── 봇별 할당 예산 (Bot Allocation)
│   ├── 봇 A: 500만원 (활성)
│   ├── 봇 B: 300만원 (활성)
│   └── 봇 C: 200만원 (중지)
└── 미할당 자금 (Unallocated)
```

### 미할당의 산식 (#3092)

미할당을 다시 계산하는 자리는 잔고 동기화(`sync_balance()`)·DB 복원(`initialize()`)·수동 잔고 설정(`set_account_balance()`)이고, 셋 모두 계좌의 거래 모드(`trading_mode`)로 산식을 고른다. 거래 모드를 받지 않은 Treasury는 가상으로 본다.

- **가상**: 미할당은 계좌 잔고에서 모든 봇의 `allocated` 합을 뺀 값이다. 가상 계좌의 계좌 잔고는 자본 풀이라 체결로 바뀌지 않는다.
- **실전**: 계좌 잔고는 증권사의 D+2 예수금(어댑터 키 `cash_d2`, KIS `prvs_rcdl_excc_amt`)이고, 미할당은 그 계좌 잔고에서 모든 봇의 `available`과 `reserved`의 합을 뺀 값이다. 체결된 매수·매도는 D+2 예수금과 봇의 `available`·`reserved`를 같은 금액만큼 움직이므로, 수수료·세금의 차이를 빼면 체결은 미할당을 바꾸지 않는다. 미체결 매수 주문이 D+2 예수금에서 미리 빠지는지는 확인되지 않아 예약도 뺀다(더 막는 쪽).
- **판단 불가**: 실전 동기화의 응답에 `cash_d2`가 없거나 0이거나 유한한 수가 아니면 그 동기화는 미할당을 바꾸지 않는다. 계좌 잔고는 유지한 미할당과 모든 봇의 `available`·`reserved`의 합으로 맞춰 저장하고 경고 로그를 남긴다(알림은 내지 않는다). 그래서 판단 불가인 동안 계좌 잔고는 증권사의 값이 아니라 Treasury가 맞춘 값이다. 나머지 평가 값(`total_assets` 등)은 받은 대로 반영한다.
- **음수**: `cash_d2`가 음수(미수)여도 그대로 받는다. 미할당이 음수가 될 수 있고, 그동안 배정·예산 증액·결재의 배정 검증은 모두 거부된다. 0으로 자르지 않는다.
- **봇 삭제**: `release_budget()`은 가상에서 그 봇의 `allocated`를, 실전에서 그 봇의 `available`과 `reserved`의 합을 미할당에 더한다. 반환 값은 두 모드 모두 `allocated`다.
- 봇의 `available`·`reserved`·주문 예약·매수 가능 금액(`purchasable_amount`)의 정의는 이 산식과 무관하다.

**실전 미할당의 알려진 한계 (#3092)**

1. 미체결 매수 주문이 D+2 예수금에서 미리 빠진다면 그 주문이 남아 있는 동안 미할당이 주문 금액만큼 작게 잡힌다(닫는 쪽).
2. 동기화의 잔고 조회가 끝나기 전에 Treasury가 매수 체결을 먼저 반영하면 다음 동기화까지 미할당이 그 체결액만큼 크게 잡힌다(여는 쪽, 한 주기). 반대 순서면 작게 잡힌다.
3. 증권사의 원 단위 절사와 설정된 수수료·세금 요율의 차이가 거래마다 미할당에 쌓인다.
4. 계좌 잔고는 동기화와 수동 잔고 설정만 바꾸고, 체결 정산은 봇 예산만 저장한다. 그래서 계좌 잔고가 마지막으로 정해진 뒤에 체결이 있고 다음 동기화 전에 재시작하면, 복원한 미할당이 그 사이의 순매수만큼 크다(순매도면 작다). 기동은 첫 동기화를 기다리지 않고 결재·텔레그램·IPC를 연다 — 창은 첫 성공 동기화까지이고 크기는 계좌 잔고가 마지막으로 정해진 뒤의 순매수다. 판단 가능한 계좌는 첫 성공 동기화가 바로잡고, 판단 불가인 계좌는 그 오차가 남는다.
5. 배포 뒤 `cash_d2`가 한 번도 오지 않은 계좌는 저장된 옛 기준(예수금총금액)의 계좌 잔고로 계산한 미할당이 남는다(결제 전 순매수만큼 크다). 그 계좌는 동기화마다 경고 로그를 남긴다.

바로잡는 길은 수동 잔고 설정(`ante treasury set-balance`)이다 — 받은 잔고를 계좌 잔고로 두고 위 산식으로 미할당을 다시 계산한다. 수동 잔고 설정은 0 이상의 값만 받는다([04-treasury-interface.md](04-treasury-interface.md)의 입력 조건) — 결제 기준의 예수금이 음수(미수)인 계좌는 이 길로 바로잡을 수 없고, 판단 가능한 동기화만 바로잡는다(동기화가 판단 불가로 이어지는 계좌는 그 오차가 남는다).

### BotBudget 필드

필드: [`BotBudget`](../../architecture/generated/dataclass-fields.md#botbudget) (코드에서 생성된다).

**핵심 원리**: `available = allocated - reserved - spent + returned`

- `reserve_for_order()`: 주문 제출 시 available → reserved 이동
- `_settle_buy_fill()`: reserved → spent 이동 (실제 체결 금액 기준)
- `_apply_fill_settlement()`의 매도 분기: returned 증가, available 증가
- `release_reservation()`: 주문 취소/실패 시 **잔여 예약**을 reserved → available 복원

소스: `src/ante/treasury/models.py`

### 매수 부분체결 비례 정산 (#1947)

스트림/폴 fill-recovery 경로(`FillApplier`)는 **체결 delta마다** `OrderFilledEvent`를
발행한다. 따라서 한 주문이 여러 번에 나눠 체결되면 Treasury는 fill마다 그 delta의
실비용만큼만 예약을 차감하고, **주문이 terminal(전량 체결/취소/실패)에 도달한
경우에만** 잔여 예약을 회수한다. 첫 partial 체결이 전체 예약을 통째로 해제하지 않는다.

주문별로 **잔여 예약**(`remaining_reserved`)을 추적한다. `reserve_for_order()`가 예약
총액 `R`로 초기화하고, 매수 fill마다 아래와 같이 정산한다.

- `actual_cost = quantity * price + commission`
- `covered = min(remaining_reserved, actual_cost)`
- `reserved -= covered` ; `remaining_reserved -= covered` ; `spent += actual_cost`
- `shortfall = actual_cost - covered`; `shortfall > 0`이면 `available -= shortfall`
  (체결가가 잔여 예약분을 초과 — 시장가 가격 변동 등. 기존 시장가 reserve shortfall
  동작 보존, audit warning 유지)

**terminal 판정**은 `OrderTracker`(`recorded_filled_qty >= ordered_qty`)로 한다.
`FillApplier`가 `record_fill()` 커밋 후 `OrderFilledEvent`를 발행하므로 Treasury가
보는 tracker 상태는 이번 fill을 이미 포함한다. terminal이면 잔여 예약(`remaining_
reserved`, under-fill surplus)을 `reserved → available`로 회수하고 추적 entry를
제거한다. 중간 partial이면 entry를 유지해 다음 fill 정산에 이월한다.

**OrderTracker 부재 fallback**: `OrderTracker.get(order_id)`가 `None`인 주문(예:
`VirtualProvider`가 OrderTracker에 seed 없이 직접 발행하는 단일 full-fill 이벤트)은
기존 full-fill pop-once semantics(전액 예약 차감 + surplus/shortfall 1회 정산)로
fallback한다. 단일 full-fill엔 pop-once가 정확하다.

**취소/실패**: 부분체결 후 취소/실패 시 이미 체결된 분은 위 per-fill
정산으로 `spent`에 반영되어 `reserved`에서 빠진 상태이므로, **잔여 예약만** 회수해
기체결분을 보존한다. 봇 정지의 회수는 추적기에서 열린(`open`·`partially_filled`) 주문과 제출 중인 매수와 정산의 발행을 기다리는 매수의 잔여
예약을 남기고, 그 밖의 잔여 예약만 회수한다. 제출 중은 Treasury가 그 매수를 예약하기 전부터 승인 이벤트의 발행이 돌아올
때까지다(실전과 가상). 그 제출이 실패하면 실패의 처리가 예약을 풀고, 그 저장이 실패하면 예약은 남는다. 정산의 발행을 기다리는 것은 체결이 기록되고 그 체결 이벤트의 발행이 끝나지 않은 동안이다(실전과 가상 — [broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §10). 회수의 거래 기록은 제출 중인 매수와 정산의 발행을 기다리는 매수도 열린 주문으로 센다.
정지의 회수가 지난 뒤 처리가 끝났는데 추적 기록 없이 남은 예약(정산의 발행을 기다리는 매수의 것은 빼고)은 그 봇을 다시 실행한 뒤의 정지, 실행 중의 서버 종료, 삭제가 푼다.
쉬는 봇의 정지와 만료의 회수는 풀지 않는다. 알려진 한계: 그 주문이 증권사에 살아 있어도 풀리고, 그 뒤에는 그 금액이 다시 쓸 수 있는 돈으로 보인다.
알려진 한계: 체결 이벤트의 발행이 계속 실패하는 동안 그 매수와 뒤에 줄 선 체결의 매수의 예약은 봇 정지와 서버 종료의 회수와 재시작이 풀지 않고 삭제가 푼다. 그동안 가용은 그 예약만큼 작다. 퍼블리셔의 경고 로그가 드러낸다([broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §8). 발행됐지만 정산이 예외로 끝난 체결의 예약은 남고, 그 봇을 다시 실행한 뒤의 정지나 실행 중의 서버 종료가 풀면 그 금액이 다시 쓸 수 있는 돈으로 보인다.
봇 정지 회수는 정지의 마지막 단계(예약 회수)가 부른다. 그 단계가 기한 30초를 넘기면 끊지 않고 쥔 회수가 늦게 끝나며 예약을 풀고, 그것도 멈추면 그 봇의 다음 정지나 삭제가 푼다.
추적기가 만료(`expired`)로 표기한 주문의 잔여 예약은 Treasury가 부팅(`initialize()`) 때와
잔고 동기화 주기마다 같은 회수(`release_reservation()`)로 돌려준다. 부분 체결된 뒤
만료된 주문은 체결분이 이미 정산돼 있어 남은 수량의 몫만 돌아간다. 체결 이벤트 outbox가 주입된 구성에서 추적기는
그 주문의 체결 이벤트가 발행되기 전에는 만료하지 않고, 이 회수는 만료 표기 뒤에 기록된 체결의 발행을 기다리는 주문을 다음 회차로 미룬다([broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §8). 즉시가 아니라 만료 표기
뒤의 다음 회차에 돌려주고, 동기화의 성공 여부와 무관하게 돌며, 실패하거나 추적 조회가 실패한
회차는 다음 회차가 다시 본다. 주기 회수는 잔고 동기화 루프가 시작된 계좌에 한하고, 루프가
시작되지 않은 계좌는 그동안 부팅 때만 회수한다. 추적 기록이 없거나(제출 중일 수 있다) 열린 주문,
만료가 아닌 종결 상태의 주문, 추적 기록의 계좌가 다른 주문은 이 회수의 대상이 아니고,
OrderTracker가 주입되지 않은 Treasury는 이 회수를 하지 않는다. 회수 뒤의 늦은 체결은 취소 뒤와
같이 예약 부족 정산이 받아, 그 체결이 관측될 때까지 가용이 체결액만큼 크게 보일 수 있고,
이 동작이 처음 도는 부팅에서는 그때까지 쌓인 만료 주문의 예약이 한꺼번에 풀린다.

이 전 구간에서 불변식 `available = allocated - reserved - spent + returned`가 유지된다.

**범위**: buy 한정. 매도는 예약을 하지 않고 fill마다 `actual_proceeds = quantity*price
- commission`을 `returned`/`available`에 독립 누적 가산하므로 부분 매도가 이미 정확하다
(`_apply_fill_settlement()`). 따라서 sell-side는 변경 대상이 아니다.

소스: `src/ante/treasury/treasury.py` (`_on_order_filled` buy 분기 · `_settle_buy_fill`),
`src/ante/trade/order_tracker.py`

### 재시작 뒤의 예약 (#2770)

주문별 잔여 예약(`remaining_reserved`)은 Treasury 소유 테이블 `treasury_reservations`에
계좌별로 영속되고, `initialize()`가 `bot_budgets`와 함께 복원한다. 재시작 뒤에도 미종결
매수 주문의 취소·실패·체결·봇 정지의 회수(열린 주문과 제출 중인 매수와 정산의 발행을 기다리는 매수 제외)가 재시작 전과 같은 잔여 예약을 정산한다.
재시작은 추적 기록 없이 남은 예약(「취소/실패」)을 풀지 않고 그대로 복원한다. 정산의 발행을 기다리는 매수의 예약도 그대로 복원하고, 재전달이 지출로 옮긴다.

- 예약·체결 정산·취소/실패 회수·만료 회수·봇 정지의 회수(열린 주문과 제출 중인 매수와 정산의 발행을 기다리는 매수 제외)는 예약 표의 변경을 그 행에 쓰는 일과
  `bot_budgets` 저장을 한 트랜잭션으로 한다. 실패하면 그 연산의 증감과 그 주문의 예약 항목만
  되돌려 그 사이 다른 연산의 변경은 남긴다. 예약 항목을 바꾼 연산은 그 항목이 이 연산이 남긴
  그대로일 때만 되돌리고, 다른 연산이 그 주문의 예약을 이미 바꾸거나 회수했으면 되돌리지 않는다.
  알려진 한계: 이 저장의 실패가 같은 봇의 다른 예산 저장과 겹치면 저장된 예산이 메모리보다 앞설 수 있다 —
  재시작하면 되돌린 증감이 남은 값으로 복원된다.
- 잔여 예약이 0이 된 항목이나 예산이 없는 봇의 항목도 회수 때 행을 지운다.
- 봇 삭제(`release_budget()`)는 `bot_budgets` 행과 그 봇의 예약 행을 한 트랜잭션에서
  지운다. 트랜잭션이 실패하면 미할당 잔액에 더한 금액(「미할당의 산식」의 봇 삭제)을 빼고, 메모리에서 꺼낸 예산은
  그 자리가 비어 있으면 되돌려 넣는다. 같은 봇의 환수와 할당과 회수와 `update_budget()`은 차례로 처리된다.
  트랜잭션 뒤의 상태 저장이나 거래 기록이 실패하면 환수는 예외로 끝나 봇의 삭제가 멈추지만 예산은 이미 돌아왔다 —
  다시 삭제의 환수는 0이고, 그 환수의 거래 기록 `release` 한 건이 빠질 수 있다.
  알려진 한계: 환수가 처리 중인 체결의 정산과 겹치면 실전의 미할당이 그 체결액만큼 어긋날 수 있고, 판단 가능한
  다음 동기화가 바로잡는다.
- 할당·회수·`update_budget()`은 `bot_budgets` 저장과 거래 기록을 한 트랜잭션으로 한다. 실패하면 메모리의 예산과
  미할당에 그 명령의 증감이 남지 않고, 다시 낸 명령은 처음처럼 저장을 시도한다. 할당은 커밋 뒤에만 가용에 더한다.
  커밋 도중의 취소는 [core.md](../core/core.md)의 cancellation-safety를 따른다.
- 알려진 한계: 저장이 실패해 오류로 답한 수동 잔고 설정의 잔고는 메모리에 남아 뒤의 할당이 쓸 수 있다. 실전은 판단
  가능한 동기화가 잔고를 바로잡고, 할당이 그보다 많았으면 미할당이 음수로 드러난다. 그 잔고가 다른 저장으로 DB에
  적히면 재시작해도 남고, 가상 계좌는 동기화마다 적는다. 실패로 끝나는 환수가 더했던 금액은 되돌리기 전에 다른 봇의
  할당이 쓸 수 있고, 그러면 미할당이 음수가 된다.
- 이 테이블이 생기기 전에 걸린 예약은 행이 없어 주문별로 귀속되지 않는다. 부팅 때 봇의
  `reserved`와 그 봇 행의 합이 다르면 경고 로그를 남기고 값은 바꾸지 않는다(회수하지
  않는다).
