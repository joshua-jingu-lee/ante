# Rule Engine 모듈 세부 설계 - 룰 정의 및 관리

> 인덱스: [README.md](README.md)

# 룰 정의 및 관리

계좌별 룰의 런타임 SSOT는 SQLite `dynamic_config` 테이블이다.
정적 TOML(`system.toml`)은 초기 bootstrap seed 또는 dynamic_config가 비어 있을 때의
fallback으로만 사용한다. 웹/API에서 룰을 수정하면 `dynamic_config`에 저장하고,
`ConfigChangedEvent`를 통해 해당 계좌의 RuleEngine이 재로드한다.

### DynamicConfig key namespace

| 범위 | key | category | value |
|------|-----|----------|-------|
| 계좌별 룰 | `accounts.{account_id}.rules` | `rule` | `list[RuleConfig]` |
| 전략별 룰 | `accounts.{account_id}.strategy_rules` | `strategy_rule` | `dict[strategy_id, list[RuleConfig]]` |

계좌별 룰 value는 rule config 객체의 리스트다. 개별 rule REST API는 특정 rule을 수정해도
저장 시 같은 `accounts.{account_id}.rules` 리스트 전체를 갱신한다. 따라서
`accounts.{account_id}.rules.{rule_type}` 같은 per-rule dynamic_config key는 사용하지 않는다.

```json
{
  "key": "accounts.domestic.rules",
  "category": "rule",
  "value": [
    {
      "type": "daily_loss_limit",
      "enabled": true,
      "max_daily_loss_percent": 0.05
    },
    {
      "type": "total_exposure_limit",
      "enabled": true,
      "max_exposure_percent": 0.8
    }
  ]
}
```

> `trading_hours` 룰의 시간대와 거래 시간은 Account 모델의 `trading_hours_start`, `trading_hours_end`, `timezone` 필드에서 자동 주입되고, 룰 설정의 `allowed_hours`를 읽는 경우와 받는 형식은 [06](06-rule-catalog.md)의 `TradingHoursRule` 행을 따른다.

### Stored rules vs effective rules

`accounts.{account_id}.rules` config는 사용자/Agent가 명시한 explicit
overrides(stored rules)다. 시스템이 RuleEngine에 적용하는 effective rules는
broker_type별 defaults와 stored overrides의 merge다.

- broker_type별 defaults: 프리셋의 `default_rule_types`가 정하고 값은
  [account/03](../account/03-data-model.md#broker_presets)의 표를 따른다. 국내의
  까닭은 KIS 모의투자/실거래 모두 KRX 장중에만 주문을 수용하는 것이다.
  프리셋에 없는 타입은 기본 룰이 없다.
- merge 정책: type-key 기반. stored 항목이 default와 같은 `type`이면 stored가
  default를 override한다. 사용자/Agent는 `enabled: false`로 default를 명시
  비활성화할 수 있으며, audit/CLI 응답에서 그 결정이 드러나야 한다
  (`rule list`에는 `enabled: false` 행으로 나온다).
- reload: `ConfigChangedEvent` 처리 시에도 같은 merge 정책이 적용되어, update
  이후 reload 결과가 default를 잃지 않는다.

CLI `rule update`는 stored rules만 갱신한다. `rule list`·`rule info`는 서버 기동과
같은 해석으로 만든 effective rules를 보인다 — 계좌 룰은 동적 저장값(없으면 정적 seed)
위에 broker_type별 defaults를 merge한 것이고(scope `global`), 이어서 저장된 전략별 룰이다
(scope `strategy:<strategy_id>`). 값의 출처(저장값·seed·default)는 보이지 않는다. 정적
TOML의 `rules.global`·`rules.strategy`는 읽지 않는다. 계좌 룰이나 전략별 룰을 싣지 못해
막힌 계좌는 `RULE_CONFIG_ERROR`로 끝나고(메시지에는 범위와 원인 이름만 싣는다), 삭제된
계좌는 룰이 없다. 두 명령은 데몬이 떠 있어도 DB와 설정 파일에서 다시 푼다. 알려진 한계:
실행 중 재적재가 실패했거나 목록이 아닌 값이 저장돼 데몬이 재적재를 건너뛰고 이전 규칙을
쓰는 동안, 또는 기동 뒤 설정 파일을 고친 동안에는 명령의 화면 또는 오류가 다음 기동의
결과다.
`enabled`(CLI `--enabled/--disabled`, IPC `rule.update.enabled`)를 생략하거나
`null`로 보내면 동적 설정(`accounts.{id}.rules`)에 저장된 같은 type의 항목의 값을
유지하고, 그 항목이 없으면 `true`다(동적 설정이 비어 있으면 정적 TOML seed에 있는 같은
type 항목의 값을 쓴다).

`rule update`의 params는 병합이다. 저장된 같은 type의 첫 항목(동적 설정이 비어 있으면 seed의 항목) 위에
요청에 있는 key만 요청의 값으로 덮어쓰고, 요청에 없는 key와 그 항목의 `id`는 저장된 값을 유지한다. 파라미터
하나를 지우는(기본값으로 되돌리는) 표현은 없다. 병합한 항목을 규칙의 파라미터 검증으로 다시 보고, 실패하면
저장하지 않고 요청의 파라미터 검증 실패와 같은 오류로 끝난다. 응답의 `rule`은 병합해 저장한 항목이다. 예외로
그 첫 항목이 룰로 만들 수 없거나 `priority`가 정수·실수가 아니면(아래 「Static TOML seed」에서 그 type으로
`rule update`를 해 푸는 항목) 병합하지 않고 요청의 값으로 다시 쓴다.

`rule update`의 params(CLI `--param`·`--params-json`, IPC `rule.update.params`)는 규칙
항목의 `type`·`id`·`enabled`를 담을 수 없다 — 담으면 저장하지 않고 요청을 거부한다(규칙
종류는 명령의 인자로, 켜고 끄기는 `enabled`로 지정한다). 이 세 key는 API 응답에서 params와
분리되는 key와 같다.

params의 `priority`는 규칙의 평가 순서([03-two-layer-evaluation.md](03-two-layer-evaluation.md))로
항목에 저장되며, 정수(bool 제외)가 아니면 저장하지 않고 거부한다.

params에는 공통 key(`name`·`description`·`priority`)와 그 규칙이 읽는 key만 담을 수 있다. 그 밖의
key(오타, 다른 규칙의 key 등)가 있으면 저장하지 않고 거부한다. 규칙별 key는
[06-rule-catalog.md](06-rule-catalog.md)에 있고, 정본은 코드다.

### Static TOML seed

정적 TOML은 운영 중 룰 수정의 저장소가 아니다. 초기 계좌 seed나 복구용 기본값이 필요할
때만 같은 key shape를 만들 수 있는 TOML 구조를 둔다.

```toml
[accounts.domestic]
rules = [
  { type = "daily_loss_limit", enabled = true, max_daily_loss_percent = 0.05 },
  { type = "total_exposure_limit", enabled = true, max_exposure_percent = 0.8 },
]

[accounts.us-stock]
rules = [
  { type = "daily_loss_limit", enabled = true, max_daily_loss_percent = 0.03 },
  { type = "total_exposure_limit", enabled = true, max_exposure_percent = 0.7 },
]
```

시스템 시작 시 dynamic_config에 `accounts.{account_id}.rules`가 있으면 그 값을 우선한다.
행이 없을 때만 정적 TOML seed를 읽어 RuleEngine 초기화에 사용한다. 행이 있는데 값이
리스트가 아니거나 읽지 못하면 seed나 기본 룰로 가지 않는다 — 그 계좌의 RuleEngine은
계좌 룰 없이 `rules_unavailable` 상태로 떠서 그 계좌의 신규 주문과 정정을
`account_not_ready: rules_unavailable`로 거부하고, 알림 서비스가 켜져 있으면 기동 뒤
운영자 알림을 한 번 보낸다. 다른 계좌와 데몬은 정상으로 뜬다. 그 계좌에 `ante rule update`로
룰을 한 번 저장하면 저장값이 그 룰을 담은 리스트로 다시 쓰이고 차단이 풀린다(데몬이 떠
있으면 재기동 없이). 깨지기 전의 다른 룰은 복원되지 않는다 —
`ante config history accounts.<account_id>.rules`로 이전 값을 확인해 다시 저장한다.
리스트 안의 항목으로 룰을 만들거나 정렬하다 예외가 나도(사전이 아닌 항목, 비교할 수 없는
`priority`, 규칙이 읽지 않는 key, 범위 밖·NaN·Inf 값, 문자열이 아닌 `id`, 없거나 등록된 문자열이 아닌
`type` 등 — `enabled`와 무관)
그 계좌만 같은 방식으로 막히고 다른 계좌와 데몬은 뜬다. 이때 다른 항목은 저장값에 그대로 남는다.
등록된 type마다 첫 항목의 원인(규칙이 읽지 않는 key, 범위 밖 값, 비교할 수 없는 `priority`, 문자열이 아닌
`id`)은 그 type으로 `ante rule update`를 한 번 하면 풀린다(그런 type이 여럿이면 type마다 한 번).
이때 그 항목은 요청의 값으로 다시 쓰여 저장된 값이 남지 않는다(유효한 파라미터와 `id`도 — 알려진 한계).
`rule update`는 저장하기 전에 사전이 아닌 항목, `type`이 없거나 등록된 문자열이 아닌 항목(첫 항목이어도),
등록된 같은 type의 둘째 이후 항목 가운데 룰로 만들 수 없는 것을 저장값에서 버리므로, 이 셋으로 막힌
계좌는 어느 type으로든 한 번 하면 풀린다. 같은 type의 멀쩡한 둘째 이후 항목은 남는다. 버린 항목은
경고 로그(데몬 경로에서는 운영자 알림도)와 `rule update`의 응답으로 드러나고, 원문은 `ante config history`의
이전 값(seed에서 읽었으면 설정 파일)에 남는다(판정의 세부는 [07-rule-engine-core.md](07-rule-engine-core.md)).
`rule update`의 응답(데몬 없는 CLI와 IPC `rule.update`가 같은 모양)에는 기존 키에 더해 `dropped_items`가
늘 실린다. 버린 항목마다 `{"stored_index": <읽은 목록에서의 위치>, "rule_type": <type이 문자열이면 그 값, 아니면 null>}`을
읽은 순서대로 담고, 버린 것이 없으면 `[]`이다. 저장값의 다른 내용(파라미터 값)은 싣지 않는다. text 출력은
`dropped_items`가 비어 있지 않을 때만 둘째 줄에 그 수와 위치·유형 이름(repr로 이스케이프)과 원문의 위치를 알린다.
`rule update`는 동적 저장값이 없으면 데몬 경로(IPC)·직접 경로 모두 seed 위에 한 유형을 갱신해
저장한다(broker_type 기본 룰은 저장값에 넣지 않는다).
저장값 읽기가 해석 불가(JSON 구문 오류·NaN·Inf)가 아닌 오류로 끝나면 `rule update`는 저장하지 않고
오류로 끝난다(다시 실행한다). 저장값이 리스트가 아니거나 그 해석 불가에 해당해 저장값 전체를 쓰지 않고
다시 쓸 때는 저장값을 싣지 않은 경고 로그를 남긴다.
한 프로세스 안에서 같은 계좌의 `rule update`는 저장값 읽기부터 저장·엔진 재로드까지 한 번에 하나씩 진행해,
겹친 두 갱신이 모두 저장값에 남는다. 다른 계좌의 갱신은 서로 기다리지 않는다.
데몬이 꺼진 채 CLI 프로세스 둘이 같은 계좌를 동시에 갱신하는 경우는 직렬화하지 않는다(알려진 한계).
런타임 수정은 항상 dynamic_config에 기록한다.
전략별 룰 저장값을 읽지 못한 계좌도 같은 사유로 막힌다(원인과 해제는 아래 「전략별 룰」).

### 전략별 룰

전략별 룰은 계좌마다 key 하나(`accounts.{account_id}.strategy_rules`)에 전략 ID별 룰 리스트의 사전으로 저장한다:

```json
{
  "key": "accounts.domestic.strategy_rules",
  "category": "strategy_rule",
  "value": {
    "momentum_v1.0.0": [
      {
        "type": "position_size",
        "enabled": true,
        "max_position_percent": 0.10,
        "max_position_amount": 1000.0
      }
    ]
  }
}
```

- **단위와 수명**: 단위는 전략이다. 한 봇에 대한 `rule_change` 결재는 그 계좌에서 같은 전략을 쓰는 봇 모두에 적용되고,
  저장값은 봇 정지·재시작·삭제와 무관하게 남는다. 다른 계좌의 엔진은 이 key를 싣지 않는다.
- **쓰는 길**: 승인된 `rule_change` 결재의 실행뿐이다(`ante config set`은 이 key를 거부한다 — [config 03](../config/03-design-decisions.md)).
  한 프로세스 안에서 같은 key의 쓰기는 저장값 읽기부터 저장과 그 계좌 엔진의 적재 상태를 읽는 것까지 한 번에 하나씩 진행한다(프로세스 사이는 직렬화하지 않는다).
  저장값 읽기가 값을 해석하지 못하는 것 밖의 오류로 끝나면 저장하지 않는다. 저장값이 없으면 빈 사전에서 시작하고,
  사전이 아니거나 해석할 수 없는 값이면 빈 사전에서 시작하며 그것을 버림으로 알린다. 같은 계좌의 다른 전략의 항목
  가운데 사전이 아니거나 룰로 만들 수 없는 것(정수·실수가 아닌 `priority` 포함)은 저장값에서 버린다. 저장할 사전 전체를
  룰로 만들 수 있을 때만 저장한다. 버린 것은 위치·전략 ID·유형 이름만 담은 경고 로그와 운영자 알림
  (`NotificationEvent(level="warning", category="system")`)으로 드러나고, 원문은
  `ante config history accounts.<account_id>.strategy_rules`의 이전 값에 남는다(결재 이력에는 남지 않는다).
- **기동**: 모든 계좌의 RuleEngine을 만든 뒤 계좌마다 이 key를 읽어 그 계좌 엔진에 싣는다. 행이 없으면 전략별 룰 없이 뜬다.
  값이 사전이 아니거나(`not_dict`) 읽지 못했거나(`read_error`) 룰로 만들 수 없는 항목이 있으면(`invalid_item`) 그 계좌의
  전략별 룰을 싣지 않고, 계좌 룰을 읽지 못했을 때와 같은 사유(`account_not_ready: rules_unavailable`)로 그 계좌의 신규 주문과
  정정을 거부하며, 알림 서비스가 켜져 있으면 기동 뒤 운영자 알림(제목 「전략 규칙을 읽지 못함 — 주문 차단」)을 한 번 보낸다.
  다른 계좌와 데몬은 정상으로 뜬다. 이 차단은 그 계좌의 봇에 대한 `rule_change` 결재의 실행이 성공하면 풀린다 — 위의 버림으로
  쓸 수 없는 항목과 해석할 수 없는 값이 저장값에서 빠지고 엔진이 다시 싣는다. 엔진이 다시 싣지 못해 이 차단이 남으면
  그 결재는 실행 실패로 끝난다. 계좌 룰의 차단과 원인을 따로 두므로, `rule update`는 이 차단을
  풀지 않고 이 key의 재로드는 계좌 룰의 차단을 풀지 않는다. 봇이 없는 계좌는 봇을 만든 뒤 결재로 푼다.
- **정적 seed 없음**: 정적 TOML의 `rules.strategy.*`와 옛 `rules.strategy.{strategy_id}` 동적 설정 행은 서버가 읽지 않는다.
  `ante rule list`·`rule info`는 이 저장값으로 푼 전략별 룰을 보인다([Stored rules vs effective rules](#stored-rules-vs-effective-rules)).
  저장값 원문은 `ante config get`과 결재 이력으로 볼 수 있다.

API 응답에서는 rule type, enabled, params를 분리해 반환하지만 저장 value는
RuleEngine이 로드하는 flat rule config list를 유지한다.

```json
{
  "rules": [
    {
      "type": "position_size",
      "enabled": true,
      "params": {
        "max_position_percent": 0.10,
        "max_position_amount": 1000.0
      }
    }
  ]
}
```
