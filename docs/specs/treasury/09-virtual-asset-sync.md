# Treasury 모듈 세부 설계 - Virtual 모드 자산 평가 동기화 배경 (D-TRS-01)

> 인덱스: [README.md](README.md)

# Virtual 모드 자산 평가 동기화 배경 (D-TRS-01)

> 기본 인터페이스 계약은 [04-treasury-interface.md](04-treasury-interface.md#자산-평가-동기화-계약)가 SSOT다.
> 이 문서는 Virtual 모드 동기화 계약을 채택한 배경과 영향 범위를 설명한다.

### 배경

Live 모드에서 `_do_sync()`는 브로커 API(`get_account_balance()`, `get_positions()`)를 호출하여 `_purchase_amount`, `_eval_amount`를 갱신한다. 이 값들이 `get_summary()`의 `ante_purchase_amount`, `ante_eval_amount`, `ante_profit_loss`를 결정한다.

Virtual 모드에서는 브로커 동기화가 없으므로 이 필드들이 **항상 0.0**에 머문다. 결과적으로 관리자산 평가/손익과 DailyReport의 unrealized_pnl이 0으로 표출된다.

### Live 모드가 브로커 API를 쓰는 이유

| 요인 | Live (브로커 API) | Virtual (Trade DB) |
|------|:---:|:---:|
| 외부 매매 반영 (증권사 앱 직접 매매) | O | X — Ante 주문만 기록 |
| 현재가 평가 정확도 | 높음 (증권사 실시간) | 별도 시세 조회 필요 |
| 비거래 변동 (배당, 증자, 분할) | O | X |

Virtual 모드에는 외부 매매와 비거래 변동이 존재하지 않으므로, Trade DB가 유일하고 정확한 포지션 소스다.

### 채택된 해결 방향

Treasury 동기화는 `trading_mode`에 따라 분기한다:

- **Live**: 기존대로 `broker.get_account_balance()` + `broker.get_positions()` 사용
- **Virtual**: Trade DB(`PositionHistory`)에서 해당 `account_id`의 미청산 virtual 포지션을 조회하여 `_purchase_amount`, `_eval_amount` 계산

```
Virtual 모드 동기화 흐름:

PositionHistory(account_id의 미청산 포지션)
  → SUM(avg_entry_price × quantity) → _purchase_amount
  → SUM(current_price × quantity)   → _eval_amount
  → _external_* = 0 (외부 종목 없음)
```

현재가(`current_price`) 조회는 서버 초기화 시 주입된 Gateway/DataProvider 기반
`price_resolver`를 활용한다. 조회 실패 또는 `price_resolver` 미주입 시
`avg_entry_price` fallback을 허용한다.
`price_resolver`가 돌려준 값이 유한한 실수가 아니면(`bool`·수가 아닌 값·NaN·±inf·`float`로 바꿀 수 없는 정수) 조회 실패와 같다 — 그 종목만 `avg_entry_price`로 평가하고 나머지 종목은 그대로 계산한다. 0·음수는 그대로 평가액에 쓴다.
평가액이나 매입 금액의 합계가 유한하지 않으면 그 동기화는 실패하고, 평가액·매입 금액은 이전 값을 유지한다.

평가액의 fallback으로 쓴 `avg_entry_price`는 동기화 시세(`get_synced_price`)로 기록하지 않는다. 시세의 계약은 [04-treasury-interface.md](04-treasury-interface.md#자산-평가-동기화-계약)의 「동기화 시세 (#3103)」가 SSOT다.

### 영향 범위

- `get_summary()`: 수정 없음 — 입력 값(`_purchase_amount`, `_eval_amount`)이 갱신되면 기존 산식 그대로 동작
- `DailyReportScheduler`: 수정 없음 — `get_summary()` 값에 의존
- `take_snapshot()`: 수정 없음 — `get_summary()` 값에 의존
- T-1/T-2 조회: 수정 없음 — 스냅샷 데이터에 의존

### 기본 계약 위치

`start_sync`의 퍼블릭 계약은 `src/ante/treasury/treasury.py`의 `Treasury.start_sync` 독스트링과 [04 「자산 평가 동기화 계약」](04-treasury-interface.md#자산-평가-동기화-계약)에 둔다.
이 문서는 더 이상 별도 변경안이 아니며, 기본 인터페이스에 반영된 설계 배경이다.

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|----------|--------|------|
| `start_sync` | broker \| None, position_history, interval_seconds=300, trading_mode, price_resolver=None | `None` | 자산 평가 주기적 동기화 시작. Live: 브로커 API 기반. Virtual: Trade DB(PositionHistory) + Gateway/DataProvider 기반 |

### 설계 원칙

- **Treasury는 포지션을 소유하지 않는다** — 이 원칙은 유지된다. Virtual 동기화에서도 PositionHistory를 *조회만* 하며, 포지션 관리 책임은 Trade 모듈에 있다.
- **get_summary() 하위 로직은 모드 무관** — 동기화 경로만 다르고, 산출 로직은 동일하다.

### 동기화 시세의 알려진 한계 (#3103)

1. 재시작 직후 첫 동기화가 끝나기 전에는 시세가 없다. 시세는 메모리에만 있고, readiness `TREASURY_SYNC`의 표시는 첫 동기화의 완료를 뜻하지 않는다.
2. `price_resolver`가 없는 Virtual 계좌(게이트웨이 미주입)에는 시세가 생기지 않는다.
3. 동기화 뒤에 새로 산 종목은 다음 동기화까지 시세가 없다.
4. Live 계좌에서 내부 포지션에는 있지만 브로커의 `get_positions()` 응답에 없는 종목은, 성공한 동기화의 정리로 시세가 없게 된다.
5. 규칙 엔진은 이 시세가 없거나 낡은 보유 종목이 있으면 미실현 손실 한도를 켠 봇의 매수를 거부한다(#3102). 1·2·4의 종목은 거부로 나타난다. 3의 종목은 그 동기화가 내부 포지션을 읽은 뒤에 생긴 포지션이면 다음 성공한 동기화까지 평단으로, 그 전에 생겼으면 거부로 나타난다. 다룬 종목의 범위는 [04-treasury-interface.md](04-treasury-interface.md#자산-평가-동기화-계약)의 「성공한 동기화의 범위 (#3102)」가 SSOT다.
