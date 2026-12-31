# Trade 모듈 세부 설계 - 설계 결정 - PositionReconciler — 포지션 정합성 검증 및 보정

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# PositionReconciler — 포지션 정합성 검증 및 보정

구현: `src/ante/trade/reconciler.py` 참조

브로커 실제 포지션과 내부 포지션의 불일치를 감지하고 브로커 기준으로 자동 보정한다.

생성자 인자: `src/ante/trade/reconciler.py`의 `PositionReconciler.__init__`(시그니처와 설명은 소스의 독스트링이 정본이다).

공개 메서드: `src/ante/trade/reconciler.py`의 `PositionReconciler`(시그니처와 설명은 소스의 독스트링이 정본이다).

**동작 흐름:**
1. TradeService에서 봇의 내부 포지션 조회
2. 브로커 실제 보유와 심볼별 수량 비교
3. 불일치 감지 시 분류(아래) 후 `PositionMismatchEvent` 발행 + (외부 거래만) `TradeService.correct_position()` 호출로 보정
4. 보정 건이 있으면 `ReconcileEvent` 발행

**불일치 유형:** 외부 청산, 외부 일부 매도, 외부 매수, 수량 불일치, **ante 미반영 체결(self-submitted)**, **미귀속 보유(unattributed-holding, #2352 detect-only)**

## self / external 분류 정책 (#1950, normative)

`broker_qty > internal_qty`(외부 매수 후보) 불일치는 **항상** self-submitted vs external
을 구분한다. ante 가 제출했으나 아직 내부에 반영되지 않은 체결(self-submitted-unrecorded
-fill)을 "외부 매수" 로 오분류해 roundtrip 전략이 즉시 매도하는 캐스케이드(#1945)를 막기
위함이다.

**분류 규칙(normative):**

- `excess = broker_qty - internal_qty`.
- `capacity = Σ(ordered_qty - recorded_filled_qty)` — OrderTracker 에서
  `(account_id, bot_id, symbol, side="buy")` 의 **non-terminal**(`open`·`partially_filled`)
  주문을 조회한 미체결 잔량 합. self-submitted-unrecorded-fill 은 FillApplier 가 아직
  기록 못 한 상태이므로 해당 ante 주문은 정확히 이 범위에 든다. 끊긴 목록을 받아 만료가
  쉬는 동안은 지난 날의 열린 매수를 이 합에 넣지 않는다(보유의 온전함과 무관하다, #3958).
  끊긴 목록은 끝까지 오지 않은 목록 가운데 연속 키를 읽을 수 없는 응답을 뺀 것이다.
- `excess <= capacity` (매칭 주문 존재) → **`self_submitted`** (사유: `ante 미반영 체결`).
  - `correct_position` 자동 보정을 **skip** 한다(자동 매도 유발 X).
  - `PositionMismatchEvent`(reason=`ante 미반영 체결`) + `NotificationEvent`(level=**info**)만
    발행한다.
  - 실제 포지션/체결 복구는 **FillApplier(#1946)** 가 단일 권위자로 수행한다(reconciler 는
    복구하지 않는다).
- `excess > capacity` 또는 **매칭 주문 없음** → 기존 **"외부 매수"** 로 정상 보정·알림
  (level=critical). 단 `skip_external_buy=True` 면 그 보정 **및 `PositionMismatchEvent`/
  `NotificationEvent` 발행**이 모두 억제되고 경고 로그만 남는다(아래 layering).
  self_submitted 분기(보정 skip + info 이벤트는 **발행**)와 달리, external-buy+skip 은
  불일치 이벤트 자체를 발행하지 않는다.

**self-check 와 `skip_external_buy` 의 layering(R1-1, normative):** self-check 는
`skip_external_buy` 와 **무관하게 항상** 수행된다. `skip_external_buy`(#1946 기동 barrier)는
분류 결과 중 **external-buy 분류의 보정 + 불일치 이벤트(`PositionMismatchEvent`/
`NotificationEvent`) 발행을 억제**(경고 로그만 남김)하는 별도 계층이다. 이는 보정은 skip 하되
info 이벤트는 발행하는 self_submitted 분기와 다르다 — external-buy+skip 은 그 1회의 불일치
관측 자체를 다음 주기로 연기한다. 따라서 주기 reconcile(`skip_external_buy=False`)에서도
self 는 보정되지 않고, self 가 "외부 매수"로 재오분류되지 않는다.

**bounded known-limitation(R2-1, normative):** broker 포지션은 **총량**만 제공하므로
self+external 혼재를 원천적으로 분해할 수 없다(예: ante 미체결 100, self 미기록 50, 숨은
외부 매수 10 → `excess 60 <= capacity 100` → 전량 self 로 분류). 즉 **ante 미체결 capacity
안에 숨은 진짜 외부 매수는 즉시 external 로 보정되지 않는다.** 이는 #1945 auto-sell
캐스케이드 회피를 external-detection 완전성보다 우선하는 보수적 trade-off다(그 동안 포지션은
understated — 해로운 자동 매도 없음). 이 masking 은 **bounded**(무한 아님)다: 매칭 ante 주문이
해소되면(완전 체결 → `get_open_orders` 이탈, 또는 EOD `expire_stale` → terminal) 다음
reconcile 에서 잔여 excess 가 **external 로 검출·보정**된다. → 외부 검출 지연 = **최대 ante
주문 해소 시점(≤ EOD)** 까지. 포지션 총량 기반 분류의 한계는 본 bounded 선언으로 종결한다
(완전 분해는 broker fill-level 데이터 계약이 필요한 out-of-scope).

**sell-side 대칭 분기(#2351):** 외부 청산(`broker_qty == 0 && internal_qty > 0`)·외부
일부 매도(`0 < broker_qty < internal_qty`)도 아래 "sell-side self / external 분류 정책
(#2351)" 절의 self-check 대상이다(buy-side #1950 의 정확 대칭). 그 외 수량 불일치는
self-check 대상이 아니며 기존 동작을 유지한다.

> **정정(#2351):** 종전 본 절은 외부 청산/외부 일부 매도를 "self-check 대상이 아니며
> 기존 동작 유지"로 기술했으나, **단일봇 + running(`dry_run=False`) 경로에서 외부
> 청산/일부 매도 분류도 `correct_position(quantity=broker_qty)` force-write 를 호출**한다
> (`dry_run=True` 에서만 보정 보류). 즉 이 분기는 detect-only 가 아니라 보정을 유발하는
> 분기였고, KIS 모의 ccld 지연창에서 self 매도가 이 분기로 오라벨링되면 원장(trade
> record/PnL)이 force-write 로 우회 수렴되는 결함이 있었다(#2314/#2351). 아래 sell-side
> self-check 가 그 순수 self-sell 구간을 보정에서 제외해 이 결함을 닫는다.

## sell-side self / external 분류 정책 (#2351, normative)

`broker_qty < internal_qty`(외부 청산·외부 일부 매도 후보) 불일치는 **항상**
self-submitted vs external 을 구분한다. **buy-side(#1950)의 정확한 방향 대칭**이다.

KIS 모의투자에서 ante 가 직접 제출한 **매도(self 매도)**가 체결되면 잔고
(`get_positions`, 체결기준)는 즉시 감소하나, 모의 `inquire-daily-ccld`
(`get_order_history`)는 당일 0건을 주는 지연창 동안 내부 매도가 미반영
(`internal_qty` 유지)된다. 그 결과 `broker_qty < internal_qty` 가 되어 reconciler 가
이를 외부 청산/외부 일부 매도로 **오라벨링**하고, 단일봇 + running 경로에서
`correct_position` force-write 로 원장을 우회 수렴시키는 결함(#2314)이 발생했다.

**분류 규칙(normative):**

- `deficit = internal_qty - broker_qty`.
- `sell_capacity = Σ(ordered_qty - recorded_filled_qty)` — OrderTracker 에서
  `(account_id, bot_id, symbol, side="sell")` 의 **non-terminal**(`open`·
  `partially_filled`) 주문을 조회한 미체결 잔량 합. ante 미반영 self 매도는
  FillApplier 가 아직 기록 못 한 상태이므로 해당 ante 매도 주문이 정확히 이 범위에
  든다. (buy-side capacity 와는 `side` 로 분리되어 혼입되지 않는다.)
- `deficit <= sell_capacity` (매칭 self 매도 존재) → **`self_submitted`** (사유:
  `ante 미반영 체결` — 기존 `REASON_SELF_SUBMITTED` 재사용. 이 문구는 **방향 중립**
  이며, 방향은 `internal_qty > broker_qty`(sell) vs `broker_qty > internal_qty`(buy) +
  capacity side 로 판별된다).
  - `correct_position` 자동 보정(force-write down)을 **skip** 한다.
  - `PositionMismatchEvent`(reason=`ante 미반영 체결`) + `NotificationEvent`(level=
    **info**)만 발행한다(buy-side self_submitted 분기와 **동일 계층**).
  - 실제 포지션/체결 복구는 **FillApplier(#1946) 단일 권위 경로(ccld 백스톱)**가
    수행한다. reconciler 는 복구하지 않는다 — **순수 self-sell 구간
    (`deficit <= sell_capacity`)에 한해** 원장 우회·이중 차감 면을 제거한다.
- `deficit > sell_capacity`·**매칭 sell 주문 없음**(진짜 외부 거래)·`order_tracker
  is None`/조회 실패 → 기존 **외부 청산**(`broker_qty == 0`) / **외부 일부 매도**
  (`0 < broker_qty < internal_qty`) 분류·보정을 그대로 유지한다(무회귀, level=critical).

**self-check 와 `skip_external_buy` 의 직교(normative):** sell-side self-check 는
`skip_external_buy`(#1946 기동 barrier, external-**buy** 타겟)와 **무관하게 항상**
수행된다. 그 플래그는 external-buy 분류만 억제하므로 sell-side 분기에 영향을 주지
않는다.

**혼재 케이스 `0 < sell_capacity < deficit` 의 bounded known-limitation(normative):**
self 매도와 진짜 외부 매도가 혼재하면(예: internal 50, ante 미체결 sell 20, 숨은 외부
매도 30 → `deficit 50 > sell_capacity 20`) 잔고 **총량**만으로 self 매도분과 외부
매도분을 분리 보정할 수 없다. 따라서 **분리 알고리즘(비례 배분·부분 귀속 등)은
비채택**하고 기존 외부 분류(force-write down)를 유지한다. 이때 그 self 매도분이 이후
ccld 로 적용되면 같은 매도를 ccld 가 다시 차감(이중 차감)하거나 force-write 가 PnL 을
누락하는 면이 **잔존**한다. 이는 buy-side §11.7 협소 외부 흡수와 **동형**인 bounded
known-limitation 이다. 위험창이 협소한 근거: 동일 종목 self 매도가 pending 인 동안
**동시에** 같은 종목 외부 매도가 발생해야 하는 **이중 조건**이라 드물고, ccld 지연창
자체가 신 tr_id(`VTTC0081R`, #2349) 적용 후 **모의 관측상** 폴 주기 수준으로
축소된다(모의 한정 — 실전 `TTTC0081R` 지연 폭은 미검증). 완전 분해는
broker fill-level 데이터 계약이 필요한 out-of-scope 다.

**혼재의 한계는 방향을 가리지 않는다(#3968):** [까닭](#체결을-다-반영했다고-말할-수-없는-종목-3958)이 아직 서지
않은 채 외부의 매매가 아직 반영되지 않은 자기 체결과 같은 종목에 섞여, 그 차이가 열린 자기 주문으로 설명되지 않으면
봇이 하나인 계좌의 대사가 보유를 증권사에 맞춘다. 그 뒤 그 체결이 반영되면 한 번 더 들어 그 종목의 다음 보정까지 장부가 다르다. 그
때문에 장부가 0이 되면 남은 보유는 미귀속 보유로 알리기만 한다. 증권사의 타입을 가리지 않는다.

**bounded known-limitation(총량 기반 검출 지연, normative):** broker 포지션은 **총량**
만 제공하므로 "self 매도 vs 진짜 외부 청산"을 총량만으로 완전 분해할 수 없다 —
buy-side #1950 R2-1 과 동형이다. `deficit <= sell_capacity` 로 self 로 분류된 구간 안에
숨은 진짜 외부 매도(`internal_qty > broker_qty` + sell capacity 로 판별. 발동을 기다리는
매도 `stop_limit`의 잔량도 capacity에 든다, #3867)는 즉시 external
로 검출되지 않고, 매칭 ante 매도 주문이 해소(완전 체결 → `get_open_orders` 이탈, 또는
EOD `expire_stale` → terminal)되는 시점까지 검출이 **지연**된다(bounded — 지연 ≤ EOD).
이는 #1945 류 캐스케이드 회피·원장 우회 차단을 external-detection 완전성보다 우선하는
보수적 trade-off 다. 포지션 총량 기반 분류의 한계는 본 bounded 선언으로 종결한다.

## 미귀속 보유 detect-only (#2352, normative)

`broker_qty > internal_qty` 분기에서 self-check 가 self_submitted 로 매칭되지 **않은**
뒤, 추가로 **`internal_qty == 0` 이고 `capacity == 0`**(= `(account_id, bot_id, symbol,
side="buy")` 의 non-terminal open buy 가 **전무**)인 보유는 **미귀속 보유**(사유:
`미귀속 보유`)로 분류하고 **detect-only** 처리한다.

**분류 규칙(normative):**

- 판정: self-check 미매칭(self_submitted 아님) → `internal_qty == 0` → `(account_id,
  bot_id, symbol, side="buy")` 의 non-terminal open buy 가 **하나도 없음**(capacity == 0).
  세 조건을 모두 만족하면 미귀속 보유다. 끊긴 목록을 받아 만료가 쉬는 동안은 지난 날의
  열린 매수를 세지 않는다(#3958).
- `correct_position` 자동 보정을 **호출하지 않는다**(force-write 없음). 단일봇이라는
  이유만으로 그 봇이 거래(추적)한 적 없는 보유를 그 봇 소유로 단정하지 않는다.
- `PositionMismatchEvent`(reason=`미귀속 보유`) + `NotificationEvent`(level=**critical**)는
  **기존대로 발행**한다. 운영자 관측 가능성을 줄이지 않는다(detect-only ≠ 침묵). 경고
  로그에 미귀속(force-write 보류)을 명시한다.
- `skip_external_buy` 와 **직교**한다: 미귀속 보유는 외부 매수(`is_external_buy`)가
  아니므로 #1946 barrier 가 그 이벤트 발행을 억제하지 않는다. `dry_run` 여부와도
  무관하게(보정 모드에서도) `correct_position` 을 호출하지 않는다 — 보정 정책 자체가
  "귀속 불가 보유는 보정하지 않는다"이기 때문이다.

**근거(결함 판정, #2317 canary):** 단일봇 force-write 경로(#2118/#2119/#2270)의 설계
근거는 "봇 **간** 귀속 ambiguity 부재"이지 "어느 봇도 거래하지 않은 보유를 그 봇 소유로
단정"이 아니다. 미거래 carryover(영업일 이월·계좌 원래 잔고)를 그 봇의 외부 매수로
force-write 하면 전략이 미보유 종목을 자기 포지션으로 인식해 **실거래 오매도**를 접수한다
(#2317 런타임에서 입증: `069500` 내부 0 → 브로커 2 force-write → 전략 'sell all' → KIS
모의 `sell market 069500 2`). #1945/#1950 의 보수적 trade-off("해로운 자동 매도 회피 >
external-detection 완전성")와 동일 방향이며, 보정 skip + 관측(이벤트/알림) 유지는 침묵
결함이 아니다.

**reason 명칭의 보수적 분류 성격:** "미귀속 보유"는 "이월"이 아닌 보수적 분류명이다 —
현재 자료(internal 0, 추적 open buy 전무)로 **귀속 불가**한 보유를 가리키며, 영업일
이월뿐 아니라 ante 가 추적하지 않은 외부 신규 매수까지 포함한다. 어느 쪽이든 그 봇
소유라는 보장이 없으므로 동일하게 detect-only 로 둔다.

**#1950 경계 보존(normative):** `capacity > 0`(추적 open buy 존재)인 모든 케이스는 #1950
normative 를 그대로 따른다 — `excess <= capacity` → self_submitted(보정 skip + info
이벤트), `excess > capacity` → **외부 매수 force-write**(`internal_qty == 0` 이어도). 즉
미귀속 보유 분기는 #1950 이 규정하지 않은 `capacity == 0 && internal_qty == 0` 부분집합만
변경한다. `internal_qty > 0`(잔존 보유 위 외부 매수)인 케이스도 기존 외부 매수 force-write
를 유지한다.

**#1950 bounded invariant 재서술(normative):** #1950 의 "매칭 ante 주문이 해소되면 다음
reconcile 에서 잔여 excess 가 external 로 **검출·보정**된다"는 보장은 `internal_qty > 0 ||
capacity > 0` 케이스에 **한정**된다. 주문이 해소된 뒤에도 `internal_qty == 0 && capacity
== 0` 이면 그 보유는 미귀속 보유로 **영구 detect-only**(자동 보정 없음, critical 알림
반복)로 전환된다. 이는 자동 귀속보다 **안전을 우선**하는 normative 결정이다(잘못된
force-write 로 인한 실거래 오매도를 영구 방지). carryover 의 수동 채택(봇 귀속) UX 는
정의되지 않은 별도 경로이며 필요 시 후속 이슈로 다룬다.

**`order_tracker is None` 하위 호환(normative):** OrderTracker 미주입이면 capacity 를
판정할 수 없으므로 미귀속 보유 분기를 적용하지 않고 **기존 외부 매수 동작을 유지**한다.
`main.py` 의 두 배선 경로(ReconcileScheduler·IPC 수동 reconcile)는 항상 OrderTracker 를
주입하므로 실제 운영 경로에서는 미귀속 보유 detect-only 가 항상 활성이다.

**적용 경로:** 본 규칙은 `reconcile()` 내부 분류에서 적용되므로, 주기 대사
(`ReconcileScheduler`)와 수동 대사(IPC `broker reconcile --fix`, `src/ante/ipc/registry.py`
단일봇 경로) **모두** 동일하게 미귀속 보유를 보정에서 제외한다. 수동 대사의 `--fix` 에서도
미귀속 보유는 `adjustments`(보정 내역)에 포함되지 않고 `mismatches` 에는 미보정 불일치로
남아 보고된다.

## 체결을 다 반영했다고 말할 수 없는 종목 (#3958)

증권사의 보유에는 있고 장부에는 없는 체결이 있을 수 있는 종목이다. 그 차이를 외부의 거래로 적으면 그 체결이
반영될 때 한 번 더 든다. 까닭은 다섯뿐이고, 하나라도 있으면 보유가 온전하든 아니든 방향과 상관없이 보정하지 않는다.

| 까닭 | 사유 |
|---|---|
| 추적기가 아는 보류된 체결([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §5.4)이 있다. 고장이 길어 읽지 못한 채 감시의 창을 지난 주문도 든다 | 체결의 통보가 보류돼 보정하지 않음 |
| 마지막 온전한 이력 뒤에 그 종목의 주문번호 없는 체결이 왔다(종목도 모르면 모든 종목이다) | 주문번호 없는 체결이 있어 보정하지 않음 |
| 기동 뒤 이력을 물었으나 온전히 읽은 적이 없고, 체결이 더 올 수 있는 자기 주문이 있다(아래의 「쉬는가」의 정의이고 매수도 본다) | 기동 뒤 체결 내역을 다 읽지 못해 보정하지 않음 |
| 그 종목의 주문을 보내는 중이거나, 접수 여부를 모르는 주문이 있다([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §4.8) | 보내는 중이거나 접수 여부를 모르는 주문이 있어 보정하지 않음 |
| 한 번 온전히 읽은 뒤, 마지막으로 물은 이력을 다 반영하지 못했거나 묻는 중이고, 체결이 더 올 수 있는 자기 주문이 있다(셋째와 같은 정의다). 번호 없는 체결만 있는 목록은 반영한 것으로 친다. 다른 종목까지 쉬지 않게 하려는 것이고, 그 체결의 종목은 둘째 까닭이 쉬게 한다 | 마지막 체결 내역을 다 반영하지 못해 보정하지 않음 |

셋째와 다섯째는 추적기의 DB를 읽는다. 읽지 못하면 그 종목만 쉬고 다음 종목으로 간다.

다른 까닭으로 이미 고치지 않기로 한 차이(열린 주문으로 설명됨, 미귀속 보유, 봇이 둘 이상인 계좌, 아래의 줄이는
보정의 예외)는 그 사유와 알림 그대로다. 그 밖의 차이는 경고 로그와 `PositionMismatchEvent`에 위의 사유를 적고
critical 알림은 내지 않는다. 서버의 수동 대사의 답에는 고치지 않은 차이로 남고, `--fix`의 답은 그 종목과 사유를 `unfixed`에
싣는다([ipc/ipc.md](../ipc/ipc.md)). 이력을
묻지 않는 계좌에는 셋째와 다섯째 까닭이 없다. 증권사의 이름으로 가르지 않는다. 대사가
견주는 종목은 양쪽을 증권사로 보내는 꼴(숫자뿐이면 여섯 자리)로 바꾼 것이고, 장부에는 장부의 표기로 적는다. 한 종목이
장부에 두 표기로 있으면 끊긴 목록의 회에는 견주지 않고 경고 로그를 남긴다. 온전한 목록의 대사가 한 표기에 합친다(예외는 아래의
「표기의 한계」).

범위가 봇이 아니라 계좌와 종목인 까닭: 증권사의 수량은 계좌의 합이라, 다른 봇의 몫이 남은 봇의 외부 거래로
적힐 수 있다.

알려진 한계: 그동안 그 체결과 무관한 외부의 매매도 장부에 들지 않는다. 외부의 매매는 까닭이 풀린 뒤의 첫 대사에 들고, 그 차이가 열린 자기 주문으로 설명되면 그 주문이 끝난 뒤의 대사에 든다. 그때까지 아래의 표지가 매수를 막는다. 끝나는 때는 까닭마다 다르다.

- 보류가 풀리지 않으면 보류된 봇을 지울 때까지다. 보류의 알림이 난다.
- 마지막 이력의 까닭은 이력을 다 반영한 폴까지다. 보통의 폴이 묻는 동안에 걸린 대사도 그 회를 쉰다.
- 주문번호 없는 체결과 기동 뒤의 것은 온전한 폴까지다. 주문번호 없는 체결이 지난 날의 열린 주문의 것이면 그 날의
  주문이 끝나거나 봇을 지워야 온전한 폴이 온다. 종목도 모르면 그동안 모든 종목이 쉰다. 이력이 끝까지 오지 않으면
  [목록의 알림](../broker-adapter/17-notification-events.md)이 난다. 폴의 실패가 세 번 이어지면 「체결 내역을 읽지 못함」의 알림이 난다.
- 접수 여부를 모르는 주문은 그 주문이 끝날 때까지다(같은 문서 §4.7). 추적을 되살린 주문은 그 행이 보여 체결을 반영하거나, 보이지 않은 채 끝날 때까지다(§4.8). 그 주문 자신의 체결로 달라진 보유도 그때까지
  고치지 않는다. 그 주문의 알림이 난다.
- 기동 때 폴러가 등록되지 못한 계좌는 이력을 물은 적이 없어, 등록될 때까지 수동 대사가 셋째와 다섯째 까닭을 보지 않고 고친다.

그동안의 매도의 수량과 실현 손익은 아래의 [잠정 보유](#쉬는-동안의-잠정-보유-3945)가 정한다.

알려진 한계: 그동안의 외부의 매매가 서로 지워져 수량이 같아지면 평단은 고쳐지지 않고, 수량이 다시 달라진 뒤의 대사까지 미실현 손실의 규칙이 그 평단으로 판정한다.

표기의 한계:

- 두 표기로 있는 종목의 온전한 대사에서 어느 줄의 차이가 자기 매도로 설명되면 그 줄은 고치지 않는다. 그 매도가
  끝난 뒤의 대사까지 장부가 많을 수 있다.
- 앞의 버전이 0으로 지운 장부는 스스로 돌아오지 않는다. 미귀속 보유로 알린다. 규칙 엔진이 v0.10.0부터 KRX의
  여섯 자리 숫자가 아닌 종목의 주문을 거부하므로, 그런 장부는 그 앞의 버전에서 낸 주문의 것만 남아 있을 수 있다.

## 대사가 미룬 종목의 표지 (#4000)

> 소스: `OrderTracker.rest`, `OrderTracker.rejudged` (`src/ante/trade/order_tracker.py`)

대사가 종목의 차이를 보고도 체결을 다 반영했다고 말할 수 없어 미루면, 대사가 그 종목을 다시 판정할 때까지
그 보유를 읽는 규칙이 적용되는 매수는 [관문](../rule-engine/07-rule-engine-core.md#빠진-체결이-있는-동안의-매수-4000)을 통과하지 않는다. 추적기가 계좌와 종목마다 표지 하나를 메모리에 둔다. 표지는 그 대사가 맞추던
봇, 사유, 까닭의 주문의 ID(메모리에서 아는 것)를 든다. 미루는 자리에서 바로 세우고 한 회의 끝에서만 내린다. 대사는 제 표지를
까닭으로 읽지 않는다.

| 대사의 한 회의 끝에 그 종목이 | 표지 |
|---|---|
| 위의 까닭으로 쉼(쓰기 바로 앞의 확인과, 까닭을 묻는 읽기의 실패 포함), 아래의 줄이는 보정의 예외로 쉼. 둘은 멈춘 봇의 주기 대사도 같다. 기동의 첫 대사가 도는 봇의 외부 매수를 미룸 | 세운다 |
| 까닭이 아직 선 채 같거나 양쪽에 없음, 열린 자기 주문으로 설명됨, 멈춘 봇의 주기 대사에서 까닭 없이 다름, `--fix` 없는 대사에서 다름(까닭이 있어도 같다) | 새로 세우지 않는다. 있으면 남긴다 |
| 까닭이 끝난 뒤 같음, 고침, 미귀속 보유로 정함, 봇이 둘 이상이라 알리기만 함, 온전한 보유에서 양쪽에 없음 | 내린다 |
| 끊긴 보유에서 견주지 못함(봇이 둘 이상인 계좌에서는 끊긴 보유의 회 전체), 보유를 읽지 못함, 대사가 예외로 끝남 | 그대로 둔다 |

- **겹친 대사**: 한 회는 증권사에 보유를 묻기 앞에 있던 표지만 내린다. 그 뒤에 세우거나 다시 세운 것은 남긴다.
- **앞당긴 대사**: 계좌에 표지만 있고 다른 까닭이 없으며 마지막 이력을 다 반영했음을 주기 대사가
  `EARLY_CHECK_SECONDS`(`src/ante/bot/reconcile_scheduler.py`)의 간격으로 본다. 처음 본 뒤에 읽은 폴이 하나 더 끝나면 한 번 앞당겨 돈다. 폴이 늦거나 실패하면 그만큼 늦고, 읽은 폴이 오지 않으면 다음 주기다. 그 사이의 체결을 반영한 뒤에 견주려는 것이다. 볼 때마다 이력을 묻는 중이거나 계좌에 도는 봇이 없는 동안에는 앞당기지 않는다. 그다음은 온 주기를 기다린다. 앞당긴 회가 또 쉬거나 보유를 읽지 못하거나,
  그 차이가 열린 자기 주문으로 설명되면 표지는 다음 주기의 대사까지 남는다. 수동 `ante broker reconcile --account <account_id> --fix`로 먼저 풀 수 있다.

표지가 남는 때마다 내리는 것이 있다.

| 꼴 | 표지 | 내리는 것 |
|---|---|---|
| 주기 대사를 끔 | 수동 `--fix`가 쉰 때만 선다 | 까닭이 풀린 뒤의 `--fix`. 거부의 알림이 명령을 적는다. 같은 봇의 앞선 알림에서 6시간 안이면 그 뒤의 거부에서 적는다 |
| 봇이 둘 이상, 미귀속 보유 | 서지 않는다. 앞서 선 것은 남아 있다 | 다음 대사. 고치지는 않고 critical 알림이 난다. 계좌의 합이 같으면 알림이 없다 |
| 멈춘 봇 | 까닭으로 쉬면 선다 | 까닭이 풀리고 다시 실행한 뒤의 첫 대사(앞당긴 것도 든다). 멈춘 동안 그 봇의 매수는 없다. 같은 계좌에 더한 봇은 계좌의 합을 읽는 규칙의 매수가 다음 대사까지 막힌다 |
| 지운 봇 | 서지 않는다. 있던 것은 남는다 | 새 봇의 첫 대사. 그때까지 새 봇은 계좌의 합을 읽는 규칙의 매수가 막힌다 |
| 가상 계좌, 폴러나 대사를 등록하지 못한 계좌 | 주기 대사가 세우지 않는다 | 뒤의 것은 준비되지 않아 새 주문이 이미 막힌다 |
| 까닭이나 보유의 조회의 실패가 이어짐 | 남는다 | 그 뒤의 대사. 거부의 알림이 난다 |

받아들이는 대가:

- 대사가 아직 돌지 않았거나 그 종목을 견주지 못한 동안의 외부의 매매는 모른다. 까닭이 없을 때와 같다.
- 대사가 고치지 않기로 정하는 때(봇이 둘 이상, 미귀속 보유)에는 표지가 내려가고 장부는 다른 채다. 쉬는 사이에 그런 때가 되면 전에
  고쳐졌을 것이 남는다. 봇을 더했으면 다시 하나가 된 뒤의 대사까지다.
- 표지는 메모리에 있다. 다시 띄우면 까닭이 있는 계좌만, 봇을 되살린 바로 뒤(텔레그램과 IPC가 명령을 받기 앞)에 대사를 한 번
  더 돌려 봇을 시작하기 앞에 세운다. 이 대사는 장부를 고치지 않고, 주기 대사를 끈 설정에서는 돌지 않는다. 보유를 읽지 못하거나
  계좌마다의 제한 시간(`RESTART_RECONCILE_SECONDS`, `src/ante/main.py`) 안에 끝나지 않으면 다음 대사까지 판정대로다. 까닭이 끝난 뒤 대사가 다시 판정하기 앞에 다시 띄우거나, 다시 띄우는 동안
  까닭이 끝나도 표지가 없어, 봇을 실행한 뒤의 첫 대사까지 판정대로다. 봇이 하나인 계좌는 봇을 시작하기 앞의 수동 `--fix`가 장부를 맞춘다.
- 까닭은 끝났으나 그 주문의 체결을 아직 반영하지 못한 때에 수량이 우연히 같으면 표지가 내려간다. 그 체결을 반영한 뒤 다음 대사까지
  판정대로다.
- 표지가 있는 종목의 차이가 열린 자기 주문으로 설명되면 그 주문이 끝난 뒤의 대사까지 막힌다.
- 열린 자기 주문으로 설명된 차이와 멈춘 봇의 까닭 없는 차이에는 표지를 새로 세우지 않는다. 앞은 그 주문이 끝난 뒤의 대사까지, 뒤는 다시
  실행한 뒤의 대사까지 판정대로다.

## 쉬는 동안의 잠정 보유 (#3945)

> 소스: `Provisional` (`src/ante/trade/order_tracker.py`)

증권사의 보유가 장부보다 적은 종목을 대사가 미루면, 고쳤다면 적었을 수량과 평단을 표지에 함께 둔다. 증권사의 평단을
모르면 그때의 장부의 것이다. 메모리에만 있고 장부에는 쓰지 않아, 뒤에 반영되는 체결을 두 번 세지 않는다. 표지와 함께
사라지고, 장부는 까닭이 끝난 뒤의 대사가 고친다. 증권사가 더 많은 종목에는 두지 않는다. 그 값이 실제보다 많으면
모두 파는 매도가 거부되기 때문이다. 그래서 잠정 수량은 장부의 수량을 넘지 않는다.

| 보유를 읽는 쪽 | 쉬는 동안 |
|---|---|
| 전략, 시그널 채널의 `positions`, 텔레그램의 봇 중지의 답(`LivePortfolioView`) | 잠정. 수량이 0이면 그 종목이 없다 |
| 매도의 실현 손익(`PositionHistory.on_trade`) | 잠정과 장부의 평단 가운데 높은 쪽과 체결의 수량 그대로. 어느 주문의 체결이든 같다. 싼 매수로 낮아진 증권사의 평단을 그 앞에 판 것에 쓰지 않으려는 것이다 |
| 규칙 엔진과 미복구 매수 가드 | 장부. 그 보유를 읽는 규칙의 매수는 표지가 막는다 |
| `ante bot positions`, `ante bot info`, IPC, 피드백과 일일 보고, 체결 알림의 잔여 수량 | 장부 |
| 자금의 동기화, 결재의 봇 삭제의 확인, 가상 체결의 확인 | 장부 |
| 대사, 보정, 서버 없이 도는 `ante broker reconcile`, 모의투자의 메우기 | 장부. 대사는 다시 쉴 때에만 잠정을 본다 |

체결은 커밋한 뒤에 잠정 보유로 옮긴다. 표지에 장부보다 앞서 줄여 둔 몫을 적어 둔다.

| 체결 | 잠정 보유 |
|---|---|
| 까닭이던 주문의 매도 | 줄여 둔 몫의 남은 것을 넘는 만큼만 줄인다 |
| 까닭이던 주문의 매수 | 줄여 둔 몫이 남았으면 수량은 두고 몫을 그만큼 늘리며, 평단은 섞은 값이 높을 때만 올린다. 남지 않았으면 아래와 같다 |
| 다른 주문 | 장부와 같은 셈으로 옮긴다 |

까닭이던 주문은 보류와 접수 여부의 까닭이면 그 주문이다. 어느 주문의 체결이 빠졌는지 모르는 까닭이면 표지가 서기
앞에 추적하던 주문 모두다. 둘이 함께 서면 뒤의 것을 따른다. 잠정 수량이 0이 되어도 평단은 둔다.

다음 대사가 보유를 다시 견주면 이렇다. 그 회가 보유를 물은 뒤 그 종목의 체결이 장부에 들었으면 새로 적지 않는다. 물은 때는 회마다 따로다.

| 그 대사가 본 것 | 잠정 보유 |
|---|---|
| 잠정과 같거나 그 차이가 열린 자기 주문으로 설명됨 | 그대로 둔다 |
| 장부와의 차이만 열린 자기 주문으로 설명됨, 증권사가 장부보다 적지 않음 | 지운다. 장부를 본다 |
| 그 밖 | 새로 적는다. `--fix` 없는 명령은 바꾸지 않는다 |

받아들이는 대가:

- 대사가 아직 견주지 않은 외부의 매매는 전략도 모른다. 까닭이 없을 때와 같다.
- 증권사의 보유가 장부보다 많은 종목은 장부로 판다. 모두 팔아도 남고, 장부가 0이 된 뒤 남은 보유는 미귀속 보유로
  알리기만 한다.
- 봇이 둘 이상인 계좌의 대사는 잠정 보유를 두지 않는다.
- 잠정 보유도 메모리에 있다. 위의 「대사가 미룬 종목의 표지」의 대가로 표지가 없는 재기동의 뒤에는 봇이 도는 첫 대사까지
  장부의 보유를 본다.
- 전략이 보는 보유와 `ante bot positions`가 다를 수 있다.
- 잠정 보유는 마지막에 끝난 대사가 본 값이다. 겹친 대사에서는 먼저 묻고 늦게 끝난 회의 옛 보유일 수 있다. 그 회가 물은
  뒤에 늘어난 것(외부의 매수, 주식의 분할, 아직 반영되지 않았거나 까닭이던 주문의 매수)이
  있거나, 까닭이 아닌 열린 주문의 매도가 쉬기 앞에 체결되고 뒤에 반영되면 모두 파는 매도 뒤에 남을 수 있다. 그 뒤에
  판 것이 있으면 거부될 수 있는데, 장부의 수량으로 내도 거부된다. 다음 대사까지이고, 차이가 열린 자기 주문으로
  설명되면 그 주문이 끝난 뒤의 대사까지다.
- 전략이 보는 수량이 실제보다 적으면 새로 살 수도 있다. 한도를 켜지 않은 봇의 매수는 표지가 막지 않는다.
- 판 것과 산 것의 앞뒤를 모른다. 처음 산 뒤의 매수(외부의 것도)가 있으면 그동안 판 것의 손실이 실제보다 많이 적힐 수 있다. 판 뒤에
  주식의 병합이 끼고 그 매도가 뒤에 반영되면 크게 많이 적힌다. 매수를 더
  막는 쪽이고, 성과의 기록에도 그대로 남는다. 대사가 본 뒤에 비싸게 산 것이 있거나, 먼저 판 것이 싼 매수보다 뒤에 장부에 들면 적게 적힐 수 있다. 장부의 평단으로 적어도 그렇다.

## 끝까지 오지 않은 보유 (#3958)

보유의 목록이 끝까지 오지 않으면 주기 대사는 받은 행에 있는 종목만 견준다. 행이 없다는
것으로는 판정하지 않는다. 받은 행이 그 종목의 전부라고 밝히지 않는 목록이면 그 회를 쉰다.
[해외의 보유](../broker-adapter/09-kis-overseas-adapter.md#잔고와-보유)가 그렇다(#3968).
보유와 체결 내역이 모두 온전한 때의 위의 규칙과 한계는 그대로다.

| 판정 | 기대는 것 | 받은 행의 대사에서 |
|---|---|---|
| 외부 매수, 미귀속 보유 | 행이 있음 | 한다 |
| 외부 일부 매도 | 행이 있고 그 행이 종목의 전부임 | 한다. 종목별 조회가 전부임을 준다 |
| 외부 청산 | 행이 없음, 또는 수량 0의 행 | 수량 0의 행만 |
| ante 미반영 체결 | 행이 있음과 추적기의 열린 주문 | 한다 |
| 계좌 단위의 불일치 | 위와 같다 | 받은 종목만 |

**줄이는 보정의 예외**: 마지막으로 물은 체결 내역이 끝까지 오지 않았고 그 봇의 그 종목에
체결이 더 올 수 있는 매도가 있으면, 외부 매도로 분류되는 차이를 고치지 않는다.
`PositionMismatchEvent`와 critical 알림의 사유는 「자기 매도의 체결을 다 확인하지 못해 보정하지
않음」이다. 증권사의 수량이 더 많거나 남은 것이 매수뿐이면 이 예외가 아니라 위의 절의 까닭을 본다.

두 물음은 뜻이 다르다.

- **쉬는가**: 반영된 수량이 주문 수량보다 적고, 제출일이나 정정으로 난 번호의 날짜가 마지막
  조회의 시작일 이후인 매도가 있는가. 상태를 가리지 않는다. 시작일을 모르면 날짜로 거르지 않는다.
  추적기를 읽지 못하면 쉰다.
- **설명되는가**: 위의 `capacity`와 `sell_capacity`다.

체결 내역은 받은 체결을 모두 반영한 뒤에만 끝까지 온 것으로 친다. 묻는 중, 요청이나 반영의
실패, 한 번도 묻지 않은 때는 아니다. 물을 주문이 없어 묻지 않은 폴은 끝까지 온 것으로 친다.
보류된 체결은 반영되지 않았어도 이 판정을 바꾸지 않는다. 그 종목은 위의 절에 따라 쉰다.

받아들이는 대가(추적기가 아는 주문까지다. 보정이 장부를
쓰기 바로 앞에서 보류와 주문번호 없는 체결을 기다림 없이 다시 묻고, 있으면 쓰지 않는다. 쓰기가 시작된 뒤의 통보는
온전한 대사와 같이 한 번 더 들 수 있다). 장부가 실제보다 적은 동안 자기 매도로 0이 되면 어느 행이든 미귀속 보유로
남아 사람이 고칠 때까지 알리기만 한다:

| 때 | 장부 | 끝나는 때 |
|---|---|---|
| 위의 예외로 쉬는 종목 | 많다 | 이력을 다 반영한 뒤의 첫 대사. 이력을 물은 적이 없으면 보유가 끝까지 온 대사 |
| 보정한 뒤 같은 체결이 한 번 더 든 동안 | 그 체결만큼 많거나 적다 | 그 종목의 다음 보정 |
| 앞의 회에서 고치지 않은 차이가 당일의 매수로 설명되는 때 | 적다 | 그 매수가 끝나거나 날이 바뀐 뒤의 첫 대사 |
| 이력이 하루 넘게 끊겼던 날을 읽은 뒤에 늦은 체결이 든 때 | 매도면 적고 매수면 많다 | 위와 같다 |
| 기동의 첫 대사가 외부 매수를 미룬 때 | 적다 | 그 종목의 다음 보정 |
| 쉬는 회와 오류로 끝난 수동 대사 | 많거나 적다 | 그 종목의 다음 보정 |
| 만료가 쉬어 차이가 지난 날의 매도로 설명되는 때 | 많다 | 그 매도가 만료되거나 끝난 뒤의 첫 대사 |
| 위의 절의 까닭으로 쉬는 종목 | 많거나 적다 | 그 까닭이 없어진 뒤의 첫 대사(까닭마다의 때는 위의 한계에 있다). 그 차이가 열린 자기 주문으로 설명되면 그 주문이 끝난 뒤의 대사 |
| 받지 못한 종목 | 앞의 값 그대로다 | 그 종목의 행이 온 대사 |
| 모의투자의 메우기가 쉬는 동안의 자기 매수 | 적다 | 메우기까지 마친 온전한 폴 |

## position-derived fallback 과의 관계 (#2314, normative)

모의투자의 당일 체결은 이력 조회(`get_order_history`)보다 잔고(`get_positions`)에 먼저
반영될 수 있다. 늦는 정도는 조회의 거래 코드의 세대에 따라 다르다: 옛 코드는 당일 0건이고,
지금의 코드는 모의에서 당일 체결을 주는 것이 관측됐다(공식 보증은 아니다). 실전은
미검증이다([broker-adapter/18 2.1절](../broker-adapter/18-fill-recovery.md#21-백스톱-보증의-모의-당일-예외-2314)).
이 모의 당일 gap을 닫기 위해
broker-adapter 측에 **잔고-역도출 fallback**(position-derived bounded fallback,
[`../broker-adapter/18-fill-recovery.md`](../broker-adapter/18-fill-recovery.md) §11)이 정의된다. 이 fallback 은 reconciler 의
self/external 분류 정책과 **충돌하지 않으며**, 다음 경계를 유지한다:

- **복구 권위는 여전히 FillApplier 단일**이다. reconciler 는 self_submitted 분기
  에서 복구하지 않고(보정 skip + info 이벤트만), 잔고-역도출 fallback **역시**
  `FillApplier.apply_cumulative` 경로로만 수렴한다([`../broker-adapter/18-fill-recovery.md`](../broker-adapter/18-fill-recovery.md) §11.8).
  reconciler 도 fallback 도 `positions`/`trades`/`recorded_filled_qty` 를 직접
  수정하지 않는다 — position ownership 은 Trade 모듈 단일 소유로 유지된다.
- **self/external 경계 공유(#1950)와 정직한 한계**: fallback 의 귀속은 본 문서의
  `capacity = Σ(ordered_qty - recorded_filled_qty)`(non-terminal open buy) 한도
  안에서, 그리고 `(account, symbol, side=buy)` 의 추적 open buy 가 **유일하고
  미복구(`recorded_filled_qty == 0`)이며 잔고 excess 가 그 주문의 `ordered_qty`
  와 정확히 일치(full-fill 정확매칭)** 할 때만 일어난다(broker-adapter §11.3).
  partial·모호한 excess 는 fallback 미적용으로 D+1 ccld 백스톱에 위임한다. 다만
  fallback 은 "외부 매수를 self 로 흡수하지 않는다"를 **단정하지 않는다**: 외부
  매수가 **정확히** 주문 수량을 보충하는 협소 케이스(self 부분 + 외부 =
  `ordered_qty`)에서는 그 외부분이 self 로 **비가역 흡수**될 수 있다. 이는
  broker-adapter §11.7 **paper-only bounded known-limitation**이며, late-ccld
  reconcile alert(§11.4)로 관측 가능하게 한다. 같은 미반영 체결에 본 문서의
  self_submitted **가역 skip**(보정 skip · 원장 미advance · 재검출 가능)이 적용
  가능한 경로면 그 가역 경로를 우선한다. 이 보수적 귀속은 본 문서의 bounded
  known-limitation(총량 기반 분류 한계)과 동형이다.
- **수렴 순서**: fallback 이 잔고 excess 를 self 미반영 체결로 advance 하면, 다음
  reconcile 에서 internal_qty 가 그만큼 올라 `broker_qty > internal_qty` excess 가
  해소되어 self_submitted 분류 자체가 줄어든다. 즉 fallback 과 reconciler 는 같은
  미반영 체결을 **이중 보정하지 않고**(FillApplier 멱등), fallback 이 빠른 수렴을,
  reconciler 가 분류·경계 보존을 담당한다.
