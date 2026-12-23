# Rule Engine 모듈 세부 설계 - RuleEngineManager

> 인덱스: [README.md](README.md)

# RuleEngineManager

> 소스: `src/ante/rule/manager.py`

계좌별 RuleEngine 인스턴스를 관리하는 상위 계층.

### 생성자

정의: `ante.rule.manager.RuleEngineManager` (코드가 정본이다).

### 퍼블릭 메서드

공개 메서드: `src/ante/rule/manager.py`의 `RuleEngineManager`(시그니처와 설명은 소스의 독스트링이 정본이다).

### initialize_all 동작

각 계좌에 대해 RuleEngine을 생성하고, 계좌별 룰 설정을 로드한다.
`accounts.{account_id}.rules` 행의 값이 리스트가 아니거나
조회가 예외를 내면, 또는 기본 룰과 합치거나 항목으로 룰을 만들 수 없을 때(룰 생성·정렬의 예외, 없거나 등록되지 않은 `type` 포함)
그 계좌만 `rules_unavailable`로 둔다([09-rule-management.md](09-rule-management.md)
Static TOML seed 참조). `TradingHoursRule`의 시간대와 거래
시간은 Account 모델에서 자동 주입한다.
전략별 룰은 `initialize_all`이 읽지 않는다. 데몬 기동은 `initialize_all` 바로 다음에
`load_stored_strategy_rules`를 불러 계좌 엔진마다 `accounts.{account_id}.strategy_rules`를 싣는다
([09-rule-management.md — 전략별 룰](09-rule-management.md#전략별-룰)). 봇 시작 때 따로 읽지 않는다.
