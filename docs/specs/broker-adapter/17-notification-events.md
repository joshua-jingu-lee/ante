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

> 종목 표기는 `InstrumentService.format_label(symbol, markdown=True)`로 생성한다
> ([instrument.md](../instrument/instrument.md#instrumentservice), #2377). 종목명
> 조회가 가능하면 `` 종목: `{symbol}` ({name}) ``로 병기하고, 조회 불가(미적재·
> 테이블 부재·빈 name·`name == symbol`) 시 `` 종목: `{symbol}` ``로 폴백한다.
> `PositionReconciler`에 `instrument_service`가 미주입(`None`)이면 항상
> symbol-only로 표기한다. 종목명은 계좌에 저장된 거래소로 찾고,
> 계좌를 찾지 못하면 `KRX`로 찾는다.

### 2. 서킷 브레이커 차단

> 소스: `src/ante/broker/circuit_breaker.py` — CircuitBreaker

**트리거**: 연속 실패 횟수가 임계치(`failure_threshold`)에 도달하여 CLOSED/HALF_OPEN → OPEN으로 전환될 때

**데이터 수집**:
- `CircuitBreaker._name` → 브로커 이름
- `old_state`, `new_state` → 상태 전환 정보
- `reason` → 전환 사유

**발행 메시지**:

```
level: error
title: 서킷 브레이커 차단
category: broker

브로커 `{broker_name}`
{old_state} → *{new_state}* ({reason})
```

### 3. 서킷 브레이커 복구

> 소스: `src/ante/broker/circuit_breaker.py` — CircuitBreaker

**트리거**: HALF_OPEN 상태에서 API 호출 성공하여 CLOSED로 전환될 때

**데이터 수집**:
- `CircuitBreaker._name` → 브로커 이름
- `old_state`, `new_state` → 상태 전환 정보
- `reason` → 전환 사유

**발행 메시지**:

```
level: info
title: 서킷 브레이커 복구
category: broker

브로커 `{broker_name}`
{old_state} → *{new_state}* ({reason})
```

### 4. 목록 조회가 끝까지 오지 않음

> 소스: `src/ante/broker/unfinished_lists.py` — UnfinishedLists

**트리거**: 같은 계좌의 같은 조회(잔고, 체결 내역, 미체결)가 `IncompleteListError`([07](07-kis-base-adapter.md)의 「연속 조회」)로 세 번 이어서 끝날 때. 이어지는 동안 6시간마다 다시 낸다. 기동 카치업([18](18-fill-recovery.md) §6.1)에서는 한 번에 낸다. 요청의 실패는 셈을 바꾸지 않고, 끝까지 온 목록만 셈을 지운다. 목록이 끝까지 왔는지만 보므로, 받은 행이 깨져 해석 오류로 끝난 조회도 끝까지 오지 않았으면 세고 끝까지 왔으면 지운다. 발행이 실패하면 다음 실패에서 다시 내고, 조회의 결과는 바뀌지 않는다.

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

체결 내역이면 지난 날의 주문이 열린 것으로 남을 수 있음을, 잔고면 대사와 보유의 시세가 갱신되지 않음을 적는다.

보유의 목록이 끝까지 오지 않은 잔고 동기화는 실패한 동기화다. 미실현 손실 한도를 켠 봇의 매수는 [rule-engine/07](../rule-engine/07-rule-engine-core.md) 「보유 종목 시세 (#3102)」대로 판정된다: 기동 뒤 첫 온전한 보유가 오기 전에는 바로 거부되고, 직전의 온전한 동기화가 있으면 요청이 실패한 동기화와 같이 두 주기까지 그 시세로(그 뒤에 산 종목은 평단으로) 평가하다가 거부된다. 거부는 이 알림보다 먼저일 수 있다. 매도는 이 판정을 거치지 않는다. 온전한 동기화 하나로 풀린다.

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
