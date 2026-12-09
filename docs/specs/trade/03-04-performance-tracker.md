# Trade 모듈 세부 설계 - 설계 결정 - PerformanceTracker — 성과 지표 산출

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# PerformanceTracker — 성과 지표 산출

구현: `src/ante/trade/performance.py` 참조

#### PerformanceMetrics 필드

| 필드 | 타입 | 설명 |
|------|------|------|
| **기본 지표** | | |
| `total_trades` | `int` | 총 거래 수 |
| `winning_trades` | `int` | 수익 거래 수 |
| `losing_trades` | `int` | 손실 거래 수 |
| `win_rate` | `float` | 승률 (winning / total) |
| **수익 지표** | | |
| `total_pnl` | `float` | 총 실현 손익 |
| `total_commission` | `float` | 총 수수료 |
| `net_pnl` | `float` | 순 손익 — 수수료를 거래마다 한 번 뺀 값 (total_pnl - (total_commission - 이력 행이 있는 매도의 수수료의 합)). 이력 행이 있는 매도의 수수료는 그 `pnl`에 이미 빠져 있으므로 다시 빼지 않는다 |
| `avg_profit` | `float` | 평균 수익 (수익 거래만) |
| `avg_loss` | `float` | 평균 손실 (손실 거래만) |
| `profit_factor` | `float` | 수익 팩터 (총 수익 / 총 손실) |
| **리스크 지표** | | |
| `max_drawdown` | `float \| None` | MDD — 고점 대비 최대 하락률. 시작 자본을 알 수 없으면 `None` (아래 「MDD의 시작 자본」) |
| `max_drawdown_amount` | `float` | MDD 금액 |
| `sharpe_ratio` | `float \| None` | 샤프 비율 — 백테스트와 같은 정의(일간 수익률, `√252` 연환산, 무위험 이자율 0). 값을 내지 않는 경우는 아래 「샤프 비율」 |
| **기간 지표** | | |
| `first_trade_at` | `datetime \| None` | 첫 거래 시각 |
| `last_trade_at` | `datetime \| None` | 마지막 거래 시각 |
| `active_days` | `int` | 거래일 수 |

#### 매도의 실현 손익

- 매도 거래의 실현 손익은 그 거래 번호(`trade_id`)의 포지션 이력 매도 행의 `pnl`이다.
- 이력 행이 있는 매도의 `pnl`에는 그 매도의 수수료가 빠져 있다(매수 수수료는 평단에 들지 않아 빠져 있지 않다). `net_pnl`의 식은 이 규칙에 기대므로, 이력 `pnl`의 수수료 규칙이 바뀌면 그 식도 함께 바꾼다.
- 이력 행이 없는 매도(포지션 이력에 거래 번호가 실리기 전에 쌓인 매도)는 손익 0으로 센다. 그 매도는 `total_trades`에 들고 `winning_trades`·`losing_trades`에는 들지 않으며, 수수료는 `total_commission`에 든다. 일·주·월 요약도 이력 행이 없는 매도를 같은 규칙으로 센다(손익 0, 거래 수에 듦, 승 아님).
- 포지션 이력 테이블이 없으면 `calculate`는 매도를 모두 위와 같이 손익 0으로 세고, 일·주·월 요약은 빈 목록을 돌려준다.

#### MDD의 시작 자본

- 곡선은 시작 자본에서 출발해 매도 거래의 실현 손익을 차례로 더한다. 시작 자본이 첫 고점이다.
- 비율은 각 시점의 `(그때까지의 고점 − 값) / 그 고점`의 최댓값, 금액은 `(그때까지의 고점 − 값)`의 최댓값이다.
- 시작 자본은 성과에 잡힌 체결 거래의 봇들의 현재 할당 예산(`allocated_budgets`)의 합이다. `ante strategy performance`는 그 계좌의 예산 표(`bot_budgets`)를 계좌로 걸러 읽어 넘긴다.
- 그 봇들 가운데 예산이 없는 봇이 있거나 합이 0 이하면 시작 자본을 알 수 없어 비율은 `None`(text 출력 `N/A`)이다. 금액은 0에서 시작한 곡선으로 낸다. 실현 손익이 없으면 비율·금액 모두 `0.0`이다.
- 알려진 한계: 현재 할당 예산을 쓰므로 과거의 재할당을 반영하지 않는다. 계좌 값이 비어 있는 옛 예산 행의 봇은 시작 자본을 알 수 없어 비율이 `None`이다.

#### 샤프 비율

- 정의는 백테스트의 `sharpe_ratio`([backtest 설계 결정](../backtest/02-design-decisions.md)의 성과 지표 표)와 같고 백테스트와 같은 함수로 계산한다. 일간 수익률 `(그날 값 − 전날 값) / 전날 값`(전날 값이 0 이하인 날은 건너뛴다)의 평균을 표본 표준편차로 나누고 `√252`를 곱한다. 무위험 이자율은 0이고 반올림하지 않는다.
- 곡선은 시작 자본(「MDD의 시작 자본」과 같은 값)의 점에서 출발하고, 날마다 `시작 자본 + 그날까지의 누적 실현 손익`의 점을 하나씩 더한다. 날은 KST 달력 날짜다(「날짜의 시간대」).
- 날의 집합은 시각이 있는 체결 거래의 KST 날짜의 처음부터 끝까지의 평일과 체결 거래가 있는 날이다. 매도가 없는 날은 수익률 0의 날이다. 조회 기간이나 현재 시각까지 늘리지 않는다.
- 값이 `None`인 경우: 매도 거래가 30건 미만, 시작 자본을 알 수 없음, 시각이 없는 매도 거래가 있음, 일간 수익률이 2개 미만이거나 표준편차가 0. `ante strategy performance`의 text 출력은 매도 거래가 30건 미만이면 `N/A (거래 30건 미만)`, 그렇지 않고 MDD 비율이 `None`이면 `N/A (할당 예산 없음)`, 그 밖은 `N/A`다.
- 백테스트와의 차이: 실현 손익만 쓴다(백테스트의 곡선은 평가손익을 포함한다). 백테스트의 곡선의 첫 점은 첫날의 자산이고 시작 자본의 점을 따로 두지 않지만, 운용 성과는 시작 자본의 점을 앞에 두어 첫날의 수익률을 포함한다.
- 알려진 한계: 휴장일 달력이 없어 휴장 평일도 수익률 0의 날로 센다.

#### DailySummary 필드 (frozen dataclass)

| 필드 | 타입 | 설명 |
|------|------|------|
| `date` | `str` | 날짜 (YYYY-MM-DD) |
| `realized_pnl` | `float` | 일 실현 손익 |
| `trade_count` | `int` | 거래 수 |
| `win_rate` | `float` | 승률 |

#### MonthlySummary 필드 (frozen dataclass)

| 필드 | 타입 | 설명 |
|------|------|------|
| `year` | `int` | 연도 |
| `month` | `int` | 월 |
| `realized_pnl` | `float` | 월 실현 손익 |
| `trade_count` | `int` | 거래 수 |
| `win_rate` | `float` | 승률 |

#### WeeklySummary 필드 (frozen dataclass)

| 필드 | 타입 | 설명 |
|------|------|------|
| `week_start` | `str` | 주 시작일 (YYYY-MM-DD, 월요일) |
| `week_end` | `str` | 주 종료일 (YYYY-MM-DD, 일요일) |
| `realized_pnl` | `float` | 주간 실현 손익 |
| `trade_count` | `int` | 거래 수 |
| `win_rate` | `float` | 승률 |

#### 퍼블릭 메서드

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|---------|--------|------|
| `calculate` | `account_id: str`, `bot_id: str \| None`, `strategy_id: str \| None`, `from_date: datetime \| None`, `to_date: datetime \| None`, `allocated_budgets: Mapping[str, float] \| None` | `PerformanceMetrics` | 성과 지표 계산. account_id 필수, bot_id·strategy_id는 선택 필터. allocated_budgets는 봇별 현재 할당 예산(MDD의 시작 자본) |
| `get_daily_summary` | `bot_id: str \| None`, `start_date: str \| None`, `end_date: str \| None`, `account_id: str \| None`, `strategy_id: str \| None` (뒤의 둘은 키워드 전용) | `list[DailySummary]` | 일별 성과 집계. 날짜는 YYYY-MM-DD 형식. 거르는 인자는 주면 AND로 결합하고, `account_id`가 없으면 모든 계좌의 거래를 센다 |
| `get_realized_pnl` | `account_id: str`, `start: datetime`, `end: datetime` (키워드 전용, tz-aware) | `float` | 계좌의 `[start, end)` 체결 매도 실현 손익(`position_history` 매도 행 `pnl`) 합. naive datetime은 `ValueError`, 테이블이 없으면 `0.0` |
| `get_monthly_summary` | `bot_id: str \| None`, `year: int \| None`, `account_id: str \| None`, `strategy_id: str \| None` (뒤의 둘은 키워드 전용) | `list[MonthlySummary]` | 월별 성과 집계. 거르는 인자의 규칙은 `get_daily_summary`와 같다 |
| `get_weekly_summary` | `bot_id: str \| None`, `account_id: str \| None`, `strategy_id: str \| None` (뒤의 둘은 키워드 전용) | `list[WeeklySummary]` | 주별 성과 집계. ISO 주 단위(월요일 시작). 거르는 인자의 규칙은 `get_daily_summary`와 같다 |

기간 요약 함수 셋(`get_daily_summary`·`get_weekly_summary`·`get_monthly_summary`)은 행의 계좌 ID가 유효한지는 거르지 않는다 — 계좌 ID가 비었거나 `default`이거나 형식이 틀린 행이 있으면 `account_id` 없이 낸 요약은 그 행도 세고, 거래 목록(`TradeRecorder.get_trades`)은 그 행을 뺀다.

#### 날짜의 시간대

- 일별 요약의 `date`와 `start_date`/`end_date`, 주별 요약의 주(월요일 시작), 월별 요약의 `year`/`month`와 `year` 필터, `active_days`, 성과 피드백(`PerformanceFeedback`)의 일별 자산 곡선의 날짜는 KST 달력 날짜다. 일일 보고·일일 자산 스냅샷·일일 손실 한도와 같은 하루다.
- 체결 시각은 UTC로 저장된 그대로이고, 날짜를 정할 때만 KST로 옮긴다. 시간대 없이 저장된 시각은 UTC로 본다(서버의 시간대에 기대지 않는다).
- `calculate`의 `from_date`/`to_date`는 날짜가 아니라 시각이라 이 규칙 밖이다.
- 알려진 한계: 계좌의 `timezone`을 읽지 않는다. 다른 시간대의 계좌는 그 계좌가 생길 때 다룬다.
- 알려진 한계: 일·주·월 요약은 SQLite 날짜 함수로 묶고, 그 함수는 시각을 밀리초 정밀도로 다룬다. KST 하루의 마지막 1밀리초 안의 체결은 SQLite 빌드에 따라(3.49.0 전에는 밀리초 아래를 반올림) 요약에서 다음 날로 묶일 수 있다. `active_days`·자산 곡선과 `trade list`의 날짜 경계는 이 한계 밖이다.

**설계 근거**:

1. **조회 시 계산 (캐싱 없음)**
   - 거래 빈도가 높지 않음 (분 단위, 일 수십~수백 건 수준)
   - SQLite 쿼리로 충분한 성능 — N100 환경에서도 수만 건 수준은 밀리초 내 처리
   - 캐싱 도입 시 무효화 로직이 복잡해짐 → YAGNI(You Aren't Gonna Need It) 원칙
   - 향후 성능 문제 발생 시 결과 캐싱 또는 사전 집계 테이블 추가

2. **핵심 지표 선정**
   - 승률(win_rate): 전략의 방향성 정확도
   - 수익 팩터(profit_factor): 수익/손실 비율 — 1 초과면 기대값 양수
   - MDD: 리스크 관리의 핵심 지표
   - 샤프 비율: 리스크 대비 수익률. 백테스트와 같은 정의라 백테스트 리포트의 값과 같은 척도다 (데이터 충분 시에만 계산)
   - FreqTrade도 유사한 지표를 사용 (profit_total, winrate, max_drawdown 등)

3. **매도 거래 기준 승/패 판정**
   - 매수는 포지션 진입, 매도가 실현 손익을 확정
   - 매도 시 (체결가 - 평균매입가) × 수량으로 손익 계산
