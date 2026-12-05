# Rule Engine 모듈 세부 설계 - RuleEngineManager

> 인덱스: [README.md](README.md) | 호환 문서: [rule-engine.md](rule-engine.md)

# RuleEngineManager

> 소스: `src/ante/rule/manager.py`

계좌별 RuleEngine 인스턴스를 관리하는 상위 계층.

### 생성자

정의: `ante.rule.manager.RuleEngineManager` (코드가 정본이다).

### 퍼블릭 메서드

| 메서드 | 시그니처 | 설명 |
|--------|----------|------|
| `create_engine` | `(self, account_id: str, rule_configs: list[dict]) -> RuleEngine` | 계좌별 RuleEngine 생성. EventBus에 자동 구독 |
| `get` | `(self, account_id: str) -> RuleEngine` | 계좌의 RuleEngine 인스턴스 반환 |
| `initialize_all` | `async (self, accounts: list[Account], config: Config) -> None` | 시스템 시작 시 모든 계좌의 RuleEngine 초기화. `config`는 `accounts.{account_id}.rules` seed/fallback source이며, 런타임 SSOT는 `dynamic_config` |
| `load_stored_strategy_rules` | `async (self, dynamic_config) -> None` | 만든 계좌 엔진마다 `accounts.{account_id}.strategy_rules`를 읽어 싣는다. 읽지 못하거나 만들 수 없으면 그 계좌를 전략별 룰 원인으로 막는다 |
| `strategy_rules_unavailable_accounts` | `(self) -> dict[str, str]` | 전략별 룰이 원인으로 막힌 계좌 ID → 원인(`not_dict`·`read_error`·`invalid_item`). `rules_unavailable_accounts`는 계좌 룰의 원인만 돌려준다 |
| `strategy_rules_error` | `(self, account_id: str, rules: object) -> str \| None` | `rule_change` 생성 검증용. 그 계좌의 엔진이 없거나 `rules`가 리스트가 아니거나 룰로 만들 수 없는 항목이 있으면 사유, 아니면 `None` |
| `store_strategy_rules` | `async (self, *, dynamic_config, account_id, strategy_id, rules, changed_by) -> None` | `rule_change` 실행용. 전략별 룰 저장값에 그 전략의 리스트를 저장하고, 그 계좌 엔진이 같은 룰을 실었고 전략별 룰 원인의 차단이 남지 않았는지 확인한다. 아니면 저장을 남긴 채 예외를 낸다 |

### initialize_all 동작

각 계좌에 대해 RuleEngine을 생성하고, 계좌별 룰 설정을 로드한다.
`dynamic_config`에 `accounts.{account_id}.rules` 행이 있으면 그 값이 우선하며,
행이 없을 때만 정적 Config seed를 fallback으로 사용한다. 행의 값이 리스트가 아니거나
조회가 예외를 내면, 또는 기본 룰과 합치거나 항목으로 룰을 만들 수 없을 때(룰 생성·정렬의 예외, 없거나 등록되지 않은 `type` 포함)
그 계좌만 `rules_unavailable`로 둔다([09-rule-management.md](09-rule-management.md)
Static TOML seed 참조). `TradingHoursRule`의 시간대와 거래
시간은 Account 모델에서 자동 주입한다. 런타임 변경은 `ConfigChangedEvent`를 통해 대상
계좌 RuleEngine에 반영한다.
전략별 룰은 `initialize_all`이 읽지 않는다. 데몬 기동은 `initialize_all` 바로 다음에
`load_stored_strategy_rules`를 불러 계좌 엔진마다 `accounts.{account_id}.strategy_rules`를 싣는다
([09-rule-management.md — 전략별 룰](09-rule-management.md#전략별-룰)). 봇 시작 때 따로 읽지 않는다 —
기동 때 저장값 전체를 싣고 이후의 쓰기는 `ConfigChangedEvent`로 그 계좌 엔진에 반영된다.
