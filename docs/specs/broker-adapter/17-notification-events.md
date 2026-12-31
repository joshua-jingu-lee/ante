# Broker Adapter 모듈 세부 설계 - 알림 이벤트 정의 (Notification Events)

> 인덱스: [README.md](README.md)

# 알림 이벤트 정의 (Notification Events)

### 1. 포지션 불일치 감지

> 소스: `src/ante/trade/reconciler.py` — PositionReconciler

**트리거**: 대사(Reconcile) 수행 중 봇의 내부 포지션과 브로커 실제 포지션의 수량이 불일치할 때

**데이터 수집**:
- `PositionReconciler.reconcile(account_id=...)` → 대사 대상 계좌 식별자
- `TradeService.get_positions(bot_id)` → 내부 포지션 수량
- `BrokerAdapter.get_account_positions()` → 브로커 실제 수량

**발행 메시지**:

```
level: critical
title: 포지션 불일치
category: broker

계좌: `{account_id}` · 봇: `{bot_id}` · 종목: `{symbol}` ({name})
내부: {internal_qty}주 · 브로커: {broker_qty}주
사유: {reason}
```

대사의 세 알림(이 알림, 「포지션 동기화 지연」, 「계좌 단위 포지션 불일치」)의 수량은 정수가 아니면 소수까지 적는다(#3968).

> 종목 표기는 `InstrumentService.format_label(symbol, markdown=True)`로 생성한다
> ([instrument.md](../instrument/instrument.md#instrumentservice), #2377). 종목명
> 조회가 가능하면 `` 종목: `{symbol}` ({name}) ``로 병기하고, 조회 불가(미적재·
> 테이블 부재·빈 name·`name == symbol`) 시 `` 종목: `{symbol}` ``로 폴백한다.
> `PositionReconciler`에 `instrument_service`가 미주입(`None`)이면 항상
> symbol-only로 표기한다. 종목명은 계좌에 저장된 거래소로 찾고,
> 계좌를 찾지 못하면 `KRX`로 찾는다.

### 2. 서킷 브레이커 차단

> 소스: `src/ante/broker/circuit_breaker.py` — CircuitBreaker

**트리거**: 연속 실패([10](10-commission-info.md)의 「무엇을 세는가」)가 임계치(`failure_threshold`)에 도달하여 CLOSED → OPEN으로 전환될 때. 회복의 시험이 실패해 다시 열리면(HALF_OPEN → OPEN) 마지막 알림에서 6시간이 지났을 때만 다시 낸다. 닫힌 뒤 다시 열리면 다시 알리므로, 열리고 닫히기를 되풀이하면 그때마다 차단과 복구가 짝으로 온다. 이벤트 버스의 발행이 던지면 로그로 남기고 다음 열림에서 다시 낸다. 버스는 구독자의 예외를 삼키므로 전송의 실패는 여기서 알 수 없다.

**데이터 수집**:
- `CircuitBreaker.bind` → 계좌 ID와 이벤트 버스(계좌 서비스가 어댑터를 만들 때 묶는다)
- `CircuitBreaker._name` → 브로커 이름
- `old_state`, `new_state` → 상태 전환 정보
- `reason` → 전환 사유

**발행 메시지**:

```
level: error
title: 서킷 브레이커 차단
category: broker

계좌 `{account_id}` · 브로커 `{broker_name}`
{old_state} → *{new_state}* ({reason})
```

### 3. 서킷 브레이커 복구

> 소스: `src/ante/broker/circuit_breaker.py` — CircuitBreaker

**트리거**: 차단을 알린 차단기가 HALF_OPEN 상태에서 API 호출에 성공하여 CLOSED로 전환될 때 한 번. 알린 기억은 메모리에만 있어, 서버를 다시 띄우거나 어댑터가 새로 만들어지면 복구를 알리지 않는다.

**데이터 수집**:
- `CircuitBreaker.bind` → 계좌 ID와 이벤트 버스(계좌 서비스가 어댑터를 만들 때 묶는다)
- `CircuitBreaker._name` → 브로커 이름
- `old_state`, `new_state` → 상태 전환 정보
- `reason` → 전환 사유

**발행 메시지**:

```
level: info
title: 서킷 브레이커 복구
category: broker

계좌 `{account_id}` · 브로커 `{broker_name}`
{old_state} → *{new_state}* ({reason})
```

### 4. 목록 조회가 끝까지 오지 않음

> 소스: `src/ante/broker/unfinished_lists.py` — UnfinishedLists

**트리거**: 같은 계좌의 같은 조회(잔고, 체결 내역, 미체결, 체결 내역의 맞지 않는 주문, 체결 내역의 주문번호 없는 체결, 미체결의 맞지 않는 주문)가 `IncompleteListError`([07](07-kis-base-adapter.md)의 「연속 조회」)로 세 번 이어서 끝날 때. 이어지는 동안 6시간마다 다시 낸다. 기동 카치업([18](18-fill-recovery.md) §6.1)에서는 한 번에 낸다. 요청의 실패는 셈을 바꾸지 않고, 끝까지 온 목록만 셈을 지운다. 해외 모의투자의 미체결은 체결 내역의 조회로 묻지만 미체결로 따로 센다. 해외 모의투자의 보유는 세 거래소의 목록이 모두 끝까지 와야 끝까지 온 것이다. 맞지 않는 주문([09](09-kis-overseas-adapter.md#체결-내역과-미체결))의 두 셈은 맞지 않는 주문이 없는 온전한 조회만 지운다. 목록이 끝까지 왔는지만 보므로, 받은 행이 깨져 해석 오류로 끝난 조회도 끝까지 오지 않았으면 세고 끝까지 왔으면 지운다. 주문번호 없는 체결의 셈도 그런 행이 없는 온전한 조회만 지운다. 지난 날의 보류의 조회([18](18-fill-recovery.md) §6)와 취소로 끝났는지의 물음([10](10-commission-info.md#에러-처리-및-재시도))은 셈을 바꾸지 않는다. 발행이 실패하면 다음 실패에서 다시 내고, 조회의 결과는 바뀌지 않는다.

**발행 메시지**:

```
level: error
title: 증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요
category: broker

계좌 `{account_id}` · {조회의 이름} · 이어서 {count}번
{오류의 글}
{조회마다의 영향과 증권사 앱에서 확인할 것}
확인: `{명령}`
```

체결 내역이면 지난 날의 주문이 열린 것으로 남을 수 있음을, 잔고면 받지 못한 종목의 대사가 쉬고 보유의 시세와 평가가 온전하지 않음을, 맞지 않는 주문이면 그 주문의 체결이 반영되지 않음을, 주문번호 없는 체결이면 그 날의 주문의 만료가 멈춘 것과 봇을 지워 끝내는 것을 적는다.

보유의 목록이 끝까지 오지 않은 잔고 동기화가 하는 일은 [treasury/04](../treasury/04-treasury-interface.md) 「끝까지 오지 않은 보유」가 정한다.

### 5. 목록 조회 회복

> 소스: `src/ante/broker/unfinished_lists.py` — UnfinishedLists

**트리거**: 4를 알린 조회가 다시 끝까지 왔을 때 한 번

**발행 메시지**:

```
level: info
title: 증권사의 목록 조회 회복
category: broker

계좌 `{account_id}` · {조회의 이름}
```

한계: 셈과 알린 기억은 메모리에만 있다. 서버를 다시 띄우면 사라지고, 그 뒤에 끝까지 오면 회복을 알리지 않는다. 셈과 알린 기억은 누가 어느 기간으로 불렀는지를 가리지 않는다 — 사람이 짧은 기간으로 부른 `broker order-history`가 끝까지 오면 폴링의 셈과 기억도 지워지고 회복의 알림이 난다. 폴링이 다시 세 번 이어서 끝나지 못하면 다시 알린다.

### 6. 정정한 주문의 번호를 모름

> 소스: `src/ante/broker/fill_scheduler.py` — FillReconcileScheduler

**트리거**: 정정한 주문의 살아 있는 번호를 이어진 두 폴에서도 찾지 못했을 때([18](18-fill-recovery.md) §6.5) 주문마다 한 번

**발행 메시지**: level `error`, category `trade`, 제목 「정정한 주문의 번호를 모름 — 직접 확인 필요」. 본문은 계좌, 봇, 주문, 마지막으로 아는 주문번호, 종목과 방향과 수량이다.

### 7. 정정한 주문의 체결이 겹쳐 보임

> 소스: `src/ante/trade/fill_applier.py` — FillApplier

**트리거**: 두 번호의 체결이 겹친 것인지 나뉜 것인지 가를 수 없을 때([18](18-fill-recovery.md) §5.3) 주문마다 한 번

**발행 메시지**: level `error`, category `trade`, 제목 「정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요」. 본문은 계좌, 봇, 주문, 종목과 방향과 원래의 수량이다.

### 8. 체결의 통보의 보류

> 소스: `src/ante/broker/unfit_fills.py` — UnfitFills (9와 10도 같다)

**트리거**: 보류([18](18-fill-recovery.md) §5.4)가 남은 채 끝난 폴이 주문과 번호마다 세 번 이어질 때. 6시간마다 다시 낸다. 이력을 읽지 못한 폴은 세지 않는다. 내역에 보이지 않는 오늘의 주문의 보류도 같다. 지난 날의 주문이면 보류한 폴에서 바로 낸다. 이미 반영한 체결은 반영되지 않은 것으로 적지 않는다. 보지 못한 날의 보류는 그 날을 물은 폴만 세고, 10의 제목으로 그 날과 주문을 적는다.

**발행 메시지**: level `error`, category `trade`, 제목 「체결을 반영하지 못하고 있음 — 직접 확인 필요」. 본문은 주문과 까닭과 할 일([18](18-fill-recovery.md) §5.4의 「사람이 끝내는 길」)이다. 풀리면 level `info`, 제목 「보류한 체결의 회복」을 한 번 낸다. 봇의 삭제로 끝난 것은 알리지 않는다.

### 9. 값이 빠진 체결의 반영

**트리거**: 드러내며 반영([18](18-fill-recovery.md) §5.4)했을 때 주문마다 한 번

**발행 메시지**: level `error`, category `trade`, 제목 「값이 빠진 체결을 반영함 — 직접 확인 필요」. 본문은 주문과 모르는 것 모두다.

### 10. 체결 내역을 읽지 못함

**트리거**: 같은 계좌의 체결의 폴이 세 번 이어서 실패할 때. 까닭(요청, 해석, 반영, 모의투자의 메우기, 만료의 저장)을 가리지 않는다. 6시간마다 다시 낸다. 끝까지 오지 않은 목록은 셈을 바꾸지 않고 4의 알림이 맡는다. 셈은 읽은 폴([rule-engine/07](../rule-engine/07-rule-engine-core.md) 「빠진 체결이 있는 동안의 매수」)의 끝이 지우고, 번호 없는 체결만 있는 목록이면 반영의 뒤에 지운다. 물을 주문이 없는 폴은 알리지 않고 지운다. 기동 카치업이 세 번 모두 실패하면 바로 난다.

**발행 메시지**: level `error`, category `broker`, 제목 「체결 내역을 읽지 못함 — 직접 확인 필요」. 다시 읽히면 level `info`, 제목 「체결 내역의 읽기 회복」을 한 번 낸다.

8부터 10의 셈과 기억은 메모리에만 있고, 계좌의 폴러를 다시 등록하면 새 폴러가 이어받는다. 발행이 실패하면 다음 폴에서 다시 낸다.
