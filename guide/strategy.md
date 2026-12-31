# Strategy Guide

Ante에서 전략을 작성하고, 백테스트하고, 실제 거래에 투입하기까지의 과정을 안내합니다.

## 전략이란?

전략은 **"언제, 무엇을, 얼마나 사고팔 것인가"를 코드로 표현한 것**입니다. Ante에서 전략은 하나의 Python 파일(`.py`)이며, `Strategy` 기본 클래스를 상속하여 작성합니다.

전략 파일의 핵심은 `on_step()` 메서드입니다. Ante가 주기적으로 이 메서드를 호출하면, 전략은 현재 시장 상황을 판단하여 매매 시그널을 반환합니다. 시그널이 없으면 빈 리스트를 반환합니다.

```python
from ante.strategy.base import Strategy, StrategyMeta, Signal


class MyStrategy(Strategy):
    meta = StrategyMeta(
        name="my_strategy",
        version="1.0.0",
        description="간단한 전략 예시",
        symbols=["005930"],
        timeframe="1d",
    )

    async def on_step(self, context: dict) -> list[Signal]:
        price = await self.ctx.get_current_price("005930")

        if price < 50000:
            return [Signal(symbol="005930", side="buy", quantity=10, reason="저가 매수")]

        return []
```

### 전략 메타데이터

모든 전략은 `meta` 클래스 변수에 메타데이터를 선언해야 합니다.

| 필드 | 필수 | 기본값 | 설명 |
|------|------|--------|------|
| `name` | O | — | 전략 고유 이름. 영문 대소문자·숫자·`_`·`-` 1~30자 |
| `version` | O | — | 점으로 나눈 숫자 1~3마디 버전, 마디당 1~6자리 (예: `1.0.0`). 꼬리표(`-rc` 등)는 붙이지 않는다 |
| `description` | O | — | 전략 설명 |
| `author` | - | `"agent"` | 작성자 |
| `symbols` | - | `None` | 대상 종목 코드 (`None`이면 봇 설정에서 지정) |
| `timeframe` | - | `"1d"` | 기본 타임프레임 |
| `exchange` | - | `"KRX"` | 대상 거래소. `"KRX"`, `"US"`(미국 통장), `"NYSE"`, `"NASDAQ"` 또는 `"*"`(모든 거래소) |
| `accepts_external_signals` | - | `False` | 외부 시그널 수신 여부 |

### 시그널

`on_step()`이 반환하는 `Signal`은 하나의 주문 의도를 표현합니다.

| 필드 | 필수 | 기본값 | 설명 |
|------|------|--------|------|
| `symbol` | O | — | 종목 코드 |
| `side` | O | — | `"buy"` 또는 `"sell"` |
| `quantity` | O | — | 수량 |
| `order_type` | - | `"market"` | `"market"`, `"limit"`, `"stop_limit"`. 계좌마다 받는 유형이 다르다(아래) |
| `price` | - | `None` | 지정가 (limit/stop_limit) |
| `stop_price` | - | `None` | 트리거 가격 (stop_limit) |
| `reason` | - | `""` | 매매 사유 (로깅·리포트용) |

**계좌가 받는 주문 유형:**

| 계좌 | 받는 유형 |
|------|-----------|
| 실전 모드의 `kis-domestic`, 실전투자(`is_paper=false`) | `market`, `limit`, `stop_limit` |
| 실전 모드의 `kis-domestic`, 모의투자 | `market`, `limit` |
| 가상 모드의 계좌(`kis-overseas` 밖) | `market`, `limit` |
| `kis-overseas`(미국 통장. 가상 모드만) | `limit` |

미국 통장에는 `order_type="limit"`과 `price`를 꼭 적습니다. 유형을 적지 않은 시그널은 시장가라 이 통장에서 모두 거부됩니다. 전략의 `exchange`는 `"US"`나 `"*"`, 수량은 정수, 종목은 `BRK.B`의 꼴이어야 합니다. 가격은 1달러 이상이면 센트, 아래면 소수 넷째 자리에 맞춥니다(증권사의 거래설명서). 수량이나 종목의 꼴이 틀린 매도의 거부에는 「매도가 거부됨 — 직접 확인 필요」 알림이 오고, 매수의 거부에는 알림이 없습니다. 가상의 지정가는 시세와 무관하게 적은 가격으로 곧바로 체결되므로, 이 통장의 결과는 모두 그렇게 체결된 것입니다.

받지 않는 유형의 주문은 예산을 잡기 전에 거부됩니다. 전략은 `on_order_update`의 `rejected`로 알고, 사람에게는 「받지 않는 주문 유형 — 주문을 내지 않음」 알림을 냅니다. 같은 주문은 6시간이 지나야 다시 알립니다. 무음 시간대 등으로 보내지 못한 알림도 그때까지 다시 가지 않고, 거부가 늘 무음 시간대 안에서만 나면(예: 하루에 한 번 밤에만 도는 봇) 다시 낸 알림도 매번 버려질 수 있습니다.

일반 스탑(`"stop"`)은 없습니다. 손절은 둘 가운데 하나로 냅니다.

- **`stop_limit`**: `price`(지정가)와 `stop_price`(조건 가격)가 모두 있어야 합니다. 증권사에 걸리는 주문이라 전략의 스텝 사이에도 발동합니다. 급락해서 가격이 지정가 아래로 지나가면 체결되지 않을 수 있습니다. 장이 끝나면 사라지므로 날마다 다시 내야 합니다([스톱지정가로 손절 걸기](#스톱지정가로-손절-걸기)).
- **스텝에서 가격을 보고 시장가를 내기**: 지정가만 받는 `kis-overseas`를 뺀 계좌에서 됩니다. 봇이 멈춰 있으면 이것도 듣지 않습니다.

백테스트의 `stop_limit`은 시그널을 낸 봉의 가격으로 한 번만 판정합니다. 걸어 두고 뒤의 시세로 발동하는 실전투자와 결과가 다릅니다. 가상 모드로도 미리 볼 수 없습니다.

#### 스톱지정가로 손절 걸기

- **내는 시간**: 계좌의 거래 시간 안에서 냅니다. 실전 국내 계좌에는 거래 시간 규칙이 기본으로 켜져 있고 기본 시간은 09:00에서 15:30입니다. 그 밖에 내면 증권사에 닿기 전에 규칙이 거부합니다. 매도이면 「매도가 거부됨 — 직접 확인 필요」 알림이 오고, **매수의 이 거부에는 알림이 없습니다**(전략의 `rejected`와 거래 내역에만 남습니다). 규칙을 끄거나 시간을 넓힌 계좌에서도 증권사가 받는 시간(08:30에서 15:30. 증권사들의 고객 안내로 확인한 수준입니다) 밖이면 증권사가 거부하고 「스톱지정가를 내지 못함 — 직접 확인 필요」 알림이 옵니다.
- **발동과 만료는 알리지 않습니다.** 발동해도 체결되지 않으면 같은 주문이 지정가로 남아 열려 있습니다. 장이 끝나 사라진 주문은 `get_open_orders()`에 다음 날까지 남으므로 `submitted_date`가 오늘인지 봅니다.
- **매수**는 낼 때 지정가로 예산을 잡습니다.
- **정정은 거부됩니다.** 취소하고 다시 냅니다.
- **걸어 둔 매도는 매도 가능 수량을 묶습니다.** 같은 보유의 시장가 매도가 증권사에서 거부될 수 있습니다(추론입니다. 증권사의 문장으로 확인하지 못했습니다). 먼저 취소하고, `on_order_update`의 `cancelled`를 본 뒤 팝니다. 그 사이에는 손절이 없습니다.
- **봇을 멈추면 취소를 요청하고 취소되지 않으면 1분마다 다시 취소하지만, 도는 채로 서버를 끄면 증권사에 남습니다.** 다시 띄운 뒤 시작하지 않은 봇을 멈추는 것으로는 취소되지 않습니다. 그 주문에 취소가 닿는 길은 계좌 정지, 봇 삭제, 봇을 시작한 뒤 정지, 증권사에서 직접 하는 것입니다. 계좌가 정지돼 있는 동안에는 남은 주문을 스스로 다시 취소합니다.

아래는 **매도를 스톱지정가로만 내는 전략의 예**입니다. `open_at`과 `close_at` 사이에서, 오늘의 손절이 걸려 있지 않을 때만 냅니다. 전략은 계좌의 거래 시간을 읽을 수 없으므로 두 값에 기본 시간을 적었습니다. 계좌의 거래 시간이나 거래 시간 규칙을 바꿨으면 함께 바꾸세요. 규칙보다 이르게 내면 거부되고 그날 멈춥니다.

```python
from datetime import time, timedelta, timezone

from ante.strategy.base import Signal, Strategy, StrategyMeta


class DailyStopLoss(Strategy):
    meta = StrategyMeta(
        name="daily_stop_loss",
        version="1.0.0",
        description="보유 종목에 날마다 손절을 건다",
        symbols=["005930"],
    )
    kst = timezone(timedelta(hours=9))
    open_at, close_at = time(9), time(15, 30)  # 계좌의 거래 시간에 맞춘다
    stops = {"005930": (57000, 56500)}  # 종목: (조건 가격, 지정가). 호가 단위에 맞춘다

    def __init__(self, ctx):
        super().__init__(ctx)
        self.today = ""
        self.tried = {}  # 종목: 매도가 접수되거나 거부된 날

    async def on_step(self, context):
        now = context["timestamp"].astimezone(self.kst)
        self.today = now.strftime("%Y%m%d")
        if not self.open_at <= now.time() < self.close_at:
            return []
        placed = {
            order["symbol"]
            for order in self.ctx.get_open_orders()
            if order["side"] == "sell"
            and order["order_type"] == "stop_limit"
            and order["submitted_date"] == self.today
        }
        signals = []
        for symbol, (stop, limit) in self.stops.items():
            quantity = self.ctx.get_positions().get(symbol, {}).get("quantity", 0)
            if quantity <= 0 or symbol in placed:
                continue
            if self.tried.get(symbol) == self.today:
                continue
            signals.append(
                Signal(
                    symbol=symbol,
                    side="sell",
                    quantity=quantity,
                    order_type="stop_limit",
                    price=limit,
                    stop_price=stop,
                    reason="오늘의 손절",
                )
            )
        return signals

    async def on_order_update(self, update):
        counted = ("submitted", "rejected", "failed")
        if update["side"] == "sell" and update["status"] in counted:
            self.tried[update["symbol"]] = self.today
```

거부되거나 실패한 날에는 그 종목의 손절을 다시 내지 않습니다. 까닭을 고치기 전에 스텝마다 같은 주문을 되풀이해 내지 않으려는 것입니다. **대가는 그날 손절이 없는 것입니다.** 규칙이 거부한 매도는 알림이 옵니다. 그 밖의 거부와 실패에는 알림이 없는 것도 있고, 무음 시간대에 막힌 알림은 다시 오지 않으며, 같은 까닭으로 거부된 같은 주문은 6시간이 지나야 다시 알립니다. `ante trade list --bot <봇 ID>`에서 `rejected`와 `failed`를 확인하고 직접 정하세요.

`on_order_update`에는 주문 유형이 없습니다. 시장가 매도를 섞으면 그 매도가 접수되거나 거부된 날에도 손절을 다시 걸지 않습니다. 종목마다 하루에 하나만 걸므로 건 뒤에 더 산 수량은 덮지 않고, 취소된 뒤나 다 판 뒤 같은 날 다시 산 것에도 그날은 다시 걸지 않습니다. 전략이 취소하고 다시 걸게 고치려면 `cancelled`에서 그 종목의 기억(`tried`)을 지웁니다.

그 밖에 손절이 비는 때가 있습니다. 장이 시작한 뒤 그날의 첫 스텝까지, 그리고 밤사이와 시간외에는 걸려 있지 않습니다. 예시는 휴장일과 늦게 여는 날을 모르므로 첫 시도가 거부되면 그날 내내 비고, 그런 날마다 알림이 옵니다.

접수된 날도 적어 두는 것은, 추적 기록이 저장되지 않은 주문이 `get_open_orders()`에 보이지 않아 스텝마다 같은 손절을 또 내는 것을 막기 위해서입니다. 이 기억은 메모리에만 있습니다. 봇을 다시 시작하면 `get_open_orders()`로만 판단하므로, 거부된 날이면 한 번 더 내고, 추적 기록이 없는 주문이 증권사에 걸려 있으면 같은 손절을 하나 더 냅니다. 「주문의 추적 기록이 없음 — 직접 확인 필요」 알림을 받았으면 봇을 다시 시작하기 전에 증권사에서 확인하세요.

### 전략에서 사용할 수 있는 API

전략은 `self.ctx`를 통해 데이터를 조회하고 주문을 관리합니다. 시스템 내부에는 직접 접근할 수 없습니다.

**데이터 조회:**

```python
ohlcv = await self.ctx.get_ohlcv("005930", timeframe="1d", limit=100)
price = await self.ctx.get_current_price("005930")
indicator = await self.ctx.get_indicator("005930", "rsi", {"length": 14})
```

**포트폴리오 조회:**

```python
positions = self.ctx.get_positions()       # {"005930": {"quantity": 10, "avg_price": 58200, ...}}
balance = self.ctx.get_balance()           # {"total": ..., "available": ..., "reserved": ...}
orders = self.ctx.get_open_orders()        # 미체결 주문 목록
history = await self.ctx.get_trade_history(symbol="005930", limit=50)
```

증권사와의 대사가 종목의 보유를 고치지 못하고 미룬 동안, 증권사의 보유가 장부보다 적으면 `get_positions()`는 마지막 대사가 본 증권사의 수량과 평단에서 셈한 값을 줍니다. 그동안은 `ante bot positions`가 보이는 장부와 다를 수 있습니다.

미체결 주문 하나는 `order_id`, `symbol`, `side`, `ordered_qty`, `recorded_filled_qty`, `remaining_qty`, `status`, `submitted_at`, `order_type`, `stop_price`, `submitted_date`의 사전입니다. `submitted_date`는 주문을 낸 날짜(`YYYYMMDD`)이고 계좌의 하루의 시간대로 셉니다. 국내 계좌는 한국 날짜이고, 하루의 시간대가 다른 계좌에서는 그 시간대의 오늘과 견줍니다. `stop_price`는 `stop_limit`이 아니면 `None`입니다. `signal connect`의 `open_orders`도 같은 칸을 냅니다.

**주문 관리:**

```python
self.ctx.cancel_order(order_id="ORD-001", reason="전략 조건 변경")
```

봇의 주문이 닫힌 뒤(정지, 계좌 정지, 실행 오류, 삭제, 서비스 종료) `on_fill`과 `on_order_update`에서 넣은 정정은 버려집니다. 삭제 중인 봇에서는 취소도 버려지고 그 주문은 삭제의 정리가 취소합니다.

한 스텝에서 낸 스톱지정가의 취소와 다른 유형의 취소는 나란히 나가므로 그 `on_order_update`의 차례는 정해지지 않습니다.

접수 여부를 모르는 채 `failed`가 온 주문을 뒤에 증권사의 체결 내역에서 찾으면 같은 `order_id`로 `submitted`가 오고, 체결이 있으면 `on_fill`이 옵니다. 그 사이에 서버가 멈췄거나 다시 뜨면서 찾았으면 `submitted` 없이 `on_fill`만 올 수 있습니다. 거래 기록에는 실패와 체결의 행이 함께 남습니다.

`cancel_failed`의 `reason`이 `Circuit breaker OPEN`으로 시작하면 차단기가 열려 있고 주문이나 취소가 방금 실패해, 취소가 증권사로 나가지 않은 것입니다. 조회의 실패만으로 열린 차단기는 취소를 막지 않습니다. 시스템이 다시 내지 않으므로, 아직 취소하려면 다음 스텝에서 `cancel_order()`를 다시 부릅니다. `cancel_failed`를 보지 않고 새 손절 주문을 내면 옛 주문과 함께 살거나, 옛 주문이 수량을 묶어 새 주문이 수량 부족으로 거부될 수 있습니다.

미국 통장(`kis-overseas`)은 지금 가상 모드뿐이라 아래가 일어나지 않습니다. 증권사로 주문을 내게 되면 취소의 통보가 이렇게 옵니다. 증권사가 취소를 받은 뒤 확인이 끝날 때까지 통보가 오지 않으며, 1분 남짓 걸릴 수 있습니다. `cancel_failed`의 `reason`이 `취소를 보냈으나 확인하지 못함`으로 시작하면 취소가 처리되는 중일 수 있고, 뒤에 `cancelled`가 올 수 있습니다. 다른 사유의 `cancel_failed`여도 앞에 보낸 취소가 처리됐을 수 있으니, 주문이 살아 있다고 단정하지 않습니다. 다시 취소해도 됩니다. 새 주문은 `cancelled`를 본 뒤에 냅니다. 증권사의 안내로는 정규장 직전에 취소가 막힙니다. 나스닥은 2분, 아멕스는 1분입니다.

> **주문 정정(`modify_order`)은 v1=가격 정정만 지원합니다(price-only, #2391).** `self.ctx.modify_order(order_id, price=신규가격, reason=...)`로 **미체결(`open`) 지정가 주문의 가격을 정정**할 수 있습니다(매수는 신규가 ≤ 원주문가, 매도는 가격 정정). 성공하면 `on_order_update` 알림에 `status="modified"`로 통보됩니다. **다음 경우는 거부되며**(`on_order_update`의 `reason` 필드로 사유 전달), 이때는 **`cancel_order()`로 취소한 뒤 새 주문을 다시 제출**하세요: 수량 변경(`modify_qty_change_unsupported`), 매수 가격 인상(`modify_budget_increase_unsupported`), 부분체결/종료 주문(`modify_partial_or_terminal_unsupported`), 다른 봇의 주문(`modify_not_owner`), 비지정가(시장가) 주문(`modify_unsupported_order_type`), 무효 가격(`modify_invalid_args`). 계좌가 정지됐거나 계좌 상태를 조회할 수 없으면 새 주문처럼 정정도 거부됩니다(`account_suspended`, `account_status_unavailable`). 사유 `modify_interrupted`는 정정됐을 수 있으니 열린 주문을 다시 읽으세요. 수량 변경 등 고급 정정과 실전 KIS 정정 검증은 후속 작업(#2393, oracle)으로 분리되어 있습니다.

**기술 지표:** `get_indicator()`로 기술 지표를 사용할 수 있습니다. 내부적으로 [pandas-ta](https://github.com/twopirllc/pandas-ta)를 사용하며, **아래 15종**을 지원합니다. 파라미터 키는 pandas-ta 규약(`length` 등)을 따르며, 등록되지 않은 지표 이름은 `ValueError: Unknown indicator`로 거부됩니다.

지원 지표(15종):

| 지표 | 이름 | 주요 파라미터 |
|------|------|-------------|
| SMA | 단순이동평균 | `length` |
| EMA | 지수이동평균 | `length` |
| RSI | 상대강도지수 | `length` |
| MACD | 이동평균수렴확산 | `fast`, `slow`, `signal` |
| BBANDS | 볼린저밴드 | `length`, `lower_std`, `upper_std` |
| ATR | 평균진폭 | `length` |
| STOCH | 스토캐스틱 | `k`, `d`, `smooth_k` |
| ADX | 평균방향지수 | `length` |
| CCI | 상품채널지수 | `length` |
| OBV | 거래량잔고 | — |
| WMA | 가중이동평균 | `length` |
| DEMA | 이중지수이동평균 | `length` |
| TEMA | 삼중지수이동평균 | `length` |
| WILLR | 윌리엄스 %R | `length` |
| MFI | 자금흐름지수 | `length` |

> TA-Lib 규약 키(`timeperiod`, `nbdev`, `fastk`/`slowk`/`slowd`)는 pandas-ta가 조용히 무시하므로 `get_indicator()`가 `ValueError`로 거부합니다. 위 표의 정식 키를 사용하세요. VWAP·Ichimoku·Supertrend·ROC·CMF 등 위 15종에 없는 지표는 현재 미지원입니다.

### 라이프사이클 메서드

`on_step()` 외에 선택적으로 구현할 수 있는 메서드입니다.

| 메서드 | 호출 시점 | 반환 |
|--------|----------|------|
| `on_start()` | 봇 시작 시 1회 | — |
| `on_stop()` | 실행이 끝날 때마다 한 번(정지, 오류, 삭제, 서버 종료), 또는 전략 교체로 인스턴스를 버릴 때. 인스턴스마다 많아야 1회. 이때 낸 취소·정정은 버려지고, 예외는 로그로만 남습니다 | — |
| `on_fill(fill)` | 주문 체결 시. `quantity`와 `price`는 그 체결분의 수량과 단가입니다. 한 번의 확인에 든 체결이 여럿이면 그 평균 단가입니다. 증권사가 체결 금액을 빼거나 덜 준 뒤의 체결분에서는 누적 금액을 맞추는 값이라 실제 체결가에서 크게 벗어날 수 있습니다. 취소·만료를 통보받은 주문에 `on_fill`이 뒤따를 수 있습니다(취소 전에 체결된 수량이 나중에 확인된 경우). 취소 뒤 다시 낸 주문과 노출이 겹칠 수 있습니다. `on_stop`을 받은 뒤에도(정지, 실행 오류, 시작 실패) 그 봇의 체결이면 불릴 수 있고 후속 주문도 룰을 거쳐 나갈 수 있습니다(삭제 중인 봇은 내지 않습니다). 끊는 시간 제한은 없습니다. 끝나지 않으면 이 봇의 다음 `on_fill`이 밀리고, 120초를 넘기면 「전략의 훅이 끝나지 않음」 알림이 옵니다. 봇을 삭제하거나 서버를 다시 띄우면 풀립니다 | `list[Signal]` (후속 주문 가능) |
| `on_order_update(update)` | 주문 상태 변경 시 (접수/거부/취소/정정완료/정정거부). 정지나 계좌의 정리가 취소한 주문의 갱신은 봇이 멈춘 뒤나 다시 시작한 뒤에 올 수 있습니다. 끝나지 않으면 `on_fill`과 같은 알림이 오고, 봇을 다시 시작해도 풀립니다 | — |
| `on_data(data)` | 외부 시그널 수신 시 (`accepts_external_signals=True`) | `list[Signal]` |
| `get_rules()` | 전략별 거래 룰 반환 | `dict` |
| `get_params()` | 백테스트 최적화 파라미터 | `dict` |

## 전략이 거래로 연결되는 흐름

전략 파일이 실제 매매로 이어지는 전체 과정입니다.

```
전략 파일 (.py)
  ↓ ante strategy submit — 검증 후 Registry에 등록
  ↓
봇 생성 (ante bot create --id <bot_id> --name <name> --strategy <strategy_id>)
  ↓ 봇 가동 — `ante bot start <bot_id>`
  ↓
주기적 루프 (interval_seconds마다)
  ├─ on_step(context) 호출
  ├─ 반환된 Signal → OrderRequestEvent 발행
  ├─ Rule Engine 검증 (전역 룰 + 전략별 룰)
  └─ 통과 시 → 증권사 API로 실제 주문 실행
         ↓
    체결 통보 → on_fill() 호출 → 후속 주문 가능
```

핵심은 **전략은 시그널만 반환하고, 실제 주문은 시스템이 처리한다**는 점입니다. 전략이 반환한 시그널은 Rule Engine을 거치며, 전역 손실 한도, 포지션 크기 제한 등의 안전 규칙에 위배되면 주문이 차단됩니다.

봇은 계좌에 연결되어 동작합니다. 계좌의 거래 모드(TradingMode)에 따라 실제 주문이 나가거나(`LIVE`) 가상으로 체결됩니다(`VIRTUAL`). 전략 코드는 어떤 모드에서든 동일하게 동작합니다.

## 백테스팅

작성한 전략을 과거 데이터로 시뮬레이션하여 성과를 검증합니다. 전략 코드 수정 없이 그대로 사용합니다.

### 실행

```bash
ante backtest run strategies/my_strategy.py \
  --start 2025-01-01 \
  --end 2025-12-31 \
  --symbols 005930,000660 \
  --balance 10000000 \
  --timeframe 1d
```

| 옵션 | 필수 | 기본값 | 설명 |
|------|------|--------|------|
| `<strategy_path>` | O | — | 전략 파일 경로 |
| `--start` | O | — | 시작일 (YYYY-MM-DD) |
| `--end` | O | — | 종료일 (YYYY-MM-DD) |
| `--symbols` | - | 전략 meta | 종목 코드 (쉼표 구분) |
| `--balance` | - | 10,000,000 | 초기 자금 (원) |
| `--timeframe` | - | 전략 meta | 타임프레임 |

백테스트는 별도 프로세스에서 실행되어 운영 중인 시스템에 영향을 주지 않습니다. 미래 데이터 참조가 구조적으로 차단되어 있어, 라이브 환경과 동일한 조건으로 시뮬레이션됩니다.

### 성과 지표

백테스트가 완료되면 다음 지표가 산출됩니다.

| 지표 | 설명 |
|------|------|
| 총 수익률 | 전체 기간 수익률 (%) |
| 연환산 수익률 | 252 거래일 기준 연환산 (%) |
| Sharpe Ratio | 위험 대비 수익 (일간 수익률 기준) |
| 최대 낙폭 (MDD) | 고점 대비 최대 하락폭 (%) |
| MDD 지속 기간 | 최대 낙폭이 지속된 일수 |
| 총 거래 횟수 | 매도 기준 |
| 승률 | 수익 거래 / 전체 거래 (%) |
| Profit Factor | 총 수익 / 총 손실 |
| 평균 수익·손실 | 거래당 평균 금액 (원) |
| 총 수수료 | 시뮬레이션 중 발생한 수수료 합계 (원) |

### 이력 조회

```bash
ante backtest history my_strategy --limit 10
```

이전 백테스트 결과를 조회합니다. 파라미터를 바꿔가며 반복 실행한 뒤 결과를 비교할 수 있습니다.

## 예제 전략

### 기본 전략 — 자체 로직으로 매매

전략이 시장 데이터를 직접 분석하고 매매 시그널을 생성합니다.

```python
from ante.strategy.base import Strategy, StrategyMeta, Signal


class MomentumBreakout(Strategy):
    meta = StrategyMeta(
        name="momentum_breakout",
        version="1.0.0",
        description="전일 고가 돌파 시 매수, RSI 과매수 시 매도",
        symbols=["005930"],
        timeframe="1d",
    )

    async def on_step(self, context: dict) -> list[Signal]:
        ohlcv = await self.ctx.get_ohlcv("005930", limit=20)
        rsi = await self.ctx.get_indicator("005930", "rsi", {"length": 14})
        positions = self.ctx.get_positions()

        current_close = ohlcv.iloc[-1]["close"]
        yesterday_high = ohlcv.iloc[-2]["high"]

        # 전일 고가 돌파 → 매수
        if current_close > yesterday_high and "005930" not in positions:
            return [Signal(
                symbol="005930",
                side="buy",
                quantity=10,
                order_type="market",
                reason=f"전일 고가({yesterday_high}) 돌파",
            )]

        # RSI 70 이상 → 매도
        if "005930" in positions and rsi["rsi"][-1] > 70:
            qty = positions["005930"]["quantity"]
            return [Signal(
                symbol="005930",
                side="sell",
                quantity=qty,
                order_type="market",
                reason=f"RSI {rsi['rsi'][-1]:.1f} 과매수",
            )]

        return []

    def get_rules(self) -> dict:
        return {
            "max_position_size": 1_000_000,
            "max_loss_per_trade": 500_000,
        }

    def get_params(self) -> dict:
        return {"rsi_period": 14, "rsi_threshold": 70}

    def get_param_schema(self) -> dict:
        return {
            "rsi_period": "RSI 계산 기간",
            "rsi_threshold": "매도 트리거 RSI 값",
        }
```

### 외부 시그널 중계 전략 — AI 에이전트 연동

전략 자체는 판단하지 않고, 외부 AI 에이전트가 보낸 시그널을 그대로 주문으로 전환합니다.

```python
from ante.strategy.base import Strategy, StrategyMeta, Signal


class AgentRelay(Strategy):
    meta = StrategyMeta(
        name="agent_relay",
        version="1.0.0",
        description="외부 에이전트 시그널을 주문으로 중계",
        accepts_external_signals=True,
    )

    async def on_step(self, context: dict) -> list[Signal]:
        return []  # 자체 판단 없음

    async def on_data(self, data: dict) -> list[Signal]:
        return [Signal(
            symbol=data["symbol"],
            side=data["side"],
            quantity=data["quantity"],
            order_type=data.get("order_type", "market"),
            reason=data.get("reason", "external_signal"),
        )]
```

이 전략을 사용하면 AI 에이전트가 시그널 채널(`ante signal connect`)을 통해 직접 매매 지시를 내릴 수 있습니다.

#### 시나리오: AI 에이전트가 뉴스를 분석해 매매하기

리서치 에이전트가 뉴스와 공시를 실시간으로 분석하고, 투자 판단이 서면 Ante에 시그널을 보내 매매를 실행하는 시나리오입니다.

**준비: 전략 등록 → 봇 생성**

```bash
# 1. 중계 전략 등록
ante strategy submit strategies/agent_relay.py

# 2. 봇 생성 (VIRTUAL 계좌에 연결, 시그널 키 자동 발급)
ante bot create \
  --id news-trader-01 \
  --name "뉴스 트레이더" \
  --strategy agent_relay_v1.0.0 \
  --account test \
  --interval 60

# 3. 시그널 키 확인
ante bot signal-key news-trader-01
# sk_a1b2c3d4e5f6...
```

**에이전트 동작: 뉴스 분석 → 시그널 전송**

에이전트는 별도 프로세스에서 실행되며, 시그널 채널에 접속하여 Ante와 양방향 통신합니다.

```bash
# 에이전트가 시그널 채널에 연결 (stdin/stdout JSON Lines)
ante signal connect --key sk_a1b2c3d4e5f6...
```

연결이 수립되면 에이전트는 다음과 같은 흐름으로 동작합니다.

```
에이전트                              Ante
  │                                    │
  │  ── 현재 보유 포지션 조회 ──────→  │
  │  {"type":"query",                  │
  │   "method":"positions"}            │
  │                                    │
  │  ←── 포지션 응답 ──────────────   │
  │  {"type":"result",                 │
  │   "method":"positions",            │
  │   "data":{"005930":{...}}}         │
  │                                    │
  │  (뉴스 분석: "삼성전자 반도체       │
  │   수주 역대 최대" → 매수 판단)     │
  │                                    │
  │  ── 매수 시그널 전송 ──────────→  │
  │  {"type":"signal",                 │
  │   "symbol":"005930",               │
  │   "side":"buy",                    │
  │   "quantity":50,                   │
  │   "reason":"반도체 수주 호재"}      │
  │                                    │
  │  ←── 시그널 접수 확인 ─────────   │
  │  {"type":"ack",                    │
  │   "signal_id":"sig-abc123"}        │
  │                                    │
  │  ←── 체결 통보 ────────────────   │
  │  {"type":"fill",                   │
  │   "order_id":"ORD-001",            │
  │   "symbol":"005930",               │
  │   "side":"buy",                    │
  │   "quantity":50,                   │
  │   "price":58200,                   │
  │   "commission":873}                │
  │                                    │
  │  (다음 뉴스 대기...)               │
```

에이전트가 사용할 수 있는 메시지 타입을 정리하면 다음과 같습니다.

**에이전트 → Ante:**

| 타입 | 용도 | 예시 |
|------|------|------|
| `signal` | 매수/매도 지시 | `{"type":"signal", "symbol":"005930", "side":"buy", "quantity":10}` |
| `query` | 데이터 조회 | `{"type":"query", "method":"positions"}` |
| `ping` | 연결 상태 확인 | `{"type":"ping"}` |

조회 가능한 `query` method: `positions`, `balance`, `open_orders`, `current_price`, `ohlcv`

**Ante → 에이전트:**

| 타입 | 용도 |
|------|------|
| `ack` | 시그널 접수 확인 |
| `fill` | 주문 체결 통보 (종목, 수량, 체결가, 수수료). 수량과 체결가는 그 체결분의 것입니다 |
| `order_update` | 주문 상태 변경 (접수, 거부, 취소, 정정완료, 정정거부, 실패) |
| `result` | query 응답 |
| `pong` | ping 응답 |

이 구조에서 에이전트의 역할은 **시장 분석과 판단**에 집중하고, 주문 실행·포지션 관리·리스크 통제는 Ante 시스템이 담당합니다. 에이전트가 보낸 시그널도 Rule Engine을 거치므로, 전역 손실 한도나 포지션 크기 제한에 위배되면 주문이 차단됩니다.

## 전략 제출 및 승인

### 1단계: 검증

전략 파일의 안전성을 정적 분석으로 검증합니다. 코드를 실행하지 않고 AST를 분석합니다.

```bash
ante strategy validate strategies/my_strategy.py
```

**검증 항목:**

- `Strategy` 클래스를 상속하고 있는가
- `meta` 클래스 변수와 `on_step()` 메서드가 있는가
- 금지된 모듈을 import하지 않는가 (`os`, `sys`, `subprocess`, `socket`, `requests` 등)
- `eval()`, `exec()` 같은 위험한 함수를 호출하지 않는가
- import·클래스·함수 정의 외의 최상위 실행 코드가 없는가
- `meta`의 `name`·`version`이 [전략 메타데이터](#전략-메타데이터)의 형식을 지키는가 (문자열 상수로 적은 값만 봅니다. 식으로 만든 값은 제출할 때 확인합니다)

금지 모듈 목록은 시스템 접근(`os`, `sys`, `subprocess`), 네트워크(`socket`, `requests`, `aiohttp`), DB 직접 접근(`sqlite3`, `sqlalchemy`) 등을 포함합니다. 반면 `numpy`, `polars`, `pandas-ta` 같은 데이터 분석 라이브러리는 자유롭게 사용할 수 있습니다.

### 2단계: 제출

검증을 통과한 전략을 Registry에 등록합니다.

```bash
ante strategy submit strategies/my_strategy.py
```

제출 시 검증이 자동으로 다시 실행되고, 이어서 실제 import 테스트까지 수행합니다. import 테스트 뒤 `name`·`version`의 형식을 한 번 더 확인합니다. 모두 통과하면 `{name}_v{version}` 형식의 ID로 등록됩니다.

```
✅ 전략 등록 완료
  전략 ID: momentum_breakout_v1.0.0
  이름: momentum_breakout
  버전: 1.0.0
```

동일 이름의 다른 버전을 등록할 수 있어, 여러 버전이 공존할 수 있습니다.

제출한 내용은 등록 때 서버가 관리하는 사본으로 고정됩니다. 제출 뒤 원본 파일을 편집하거나 지워도 등록된 전략에는 영향이 없으며, 바꾼 내용을 실행하려면 버전을 올려 새로 제출합니다.

### 3단계: 봇에 배정

등록된 전략을 봇에 연결하여 실행합니다.

```bash
# VIRTUAL 계좌로 먼저 검증
ante bot create \
  --id bot-momentum-01 \
  --name "모멘텀 봇 1호" \
  --strategy momentum_breakout_v1.0.0 \
  --account test \
  --interval 60
```

| 옵션 | 설명 |
|------|------|
| `--id` | 봇 ID (필수). 영문·숫자·밑줄·하이픈 3~30자. 생략하거나 형식을 어기면 서버가 `VALIDATION_ERROR`로 거부한다(자동 생성하지 않는다) |
| `--name` | 봇 이름 (필수) |
| `--strategy` | 등록된 전략 ID. VIRTUAL 계좌는 등록된(`registered`)·채택된(`adopted`) 전략을, LIVE 계좌는 채택된 전략만 받는다. 폐기된(`archived`) 전략은 어느 계좌에서도 `STRATEGY_NOT_ADOPTED`로 거부된다 |
| `--account` | 연결할 계좌 ID. 활성 계좌가 1개면 자동 선택. 0개면 `BOT_MISSING_REQUIRED_ACCOUNT` 에러로 실패. 2개 이상이면 `--account <id>`로 명시 지정 필수 |
| `--interval` | `on_step()` 호출 주기 (초, 10~3600) |

봇의 거래 모드는 연결된 계좌의 TradingMode에 의해 결정됩니다. VIRTUAL 계좌에 연결하면 모의투자, LIVE 계좌에 연결하면 실투자가 됩니다.

### 4단계: 실투자 전환

VIRTUAL 계좌에서 충분히 검증한 뒤, LIVE 계좌에 연결된 봇을 만들어 투입합니다. 실투자 전환은 결재(Approval)를 거칩니다.

```bash
# 에이전트가 결재 요청
ante approval request \
  --type strategy_adopt \
  --title "momentum_breakout v1.0.0 실투자 채택" \
  --body "VIRTUAL 계좌 30일 운용 결과: 수익률 +12.3%, MDD -3.1%"

# 사용자가 승인
ante approval approve <approval_id>
```

`strategy_adopt` 결재는 자동 승인이 불가능하며, 반드시 사용자가 직접 판단해야 합니다. 채택 결재는 등록(`REGISTERED`) 상태의 전략에만 요청할 수 있으며, 이미 채택됐거나 보관된 전략에 대한 요청은 요청 단계에서 거부됩니다.

### 전략 상태

| 상태 | 설명 |
|------|------|
| `REGISTERED` | 검증 통과, Registry에 등록됨. `bot create`·`bot update --strategy`로 VIRTUAL 계좌의 봇에만 배정 가능(결재로 하는 봇 생성·전략 배정은 채택된 전략만) |
| `ADOPTED` | `strategy_adopt` 결재로 채택됨. LIVE 계좌의 봇에도 배정 가능 |
| `ARCHIVED` | 보관 (더 이상 사용 안 함). 봇에 새로 배정 불가 |

채택은 `strategy_adopt` 결재로만 합니다. `ante strategy set-status --status adopted`는 거부되며(`STRATEGY_INVALID_STATUS_TRANSITION`), `set-status`로는 보관(`archived`)만 할 수 있습니다. 이미 봇에 묶인 전략을 보관해도 그 봇은 그대로 운영됩니다.

```bash
# 전략 목록 조회
ante strategy list --status adopted

# 전략 상세 정보
ante strategy info momentum_breakout

# 전략 성과 조회 (지정 계좌의 모든 봇 합산)
ante strategy performance momentum_breakout --account-id domestic
```
