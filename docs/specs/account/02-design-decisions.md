# Account 모듈 세부 설계 - 설계 결정

> 인덱스: [README.md](README.md)

# 설계 결정

### D-ACC-01: 왜 Account가 최상위 엔티티인가

**문제**: 미국 증시 지원 시 거래소·통화·브로커·수수료 등의 시장별 차이를 어디서 관리할 것인가.

**선택지**:
1. ~~Bot에 exchange 필드 추가~~ — 봇마다 브로커·수수료·통화를 중복 설정해야 함
2. ~~BrokerAdapter에서 exchange로 분기~~ — 어댑터가 비대해지고, 증권사별 규칙 차이를 흡수하기 어려움
3. **Account를 최상위 엔티티로 도입** — 시장 연동 정보를 한곳에 캡슐화, 봇·Treasury·데이터가 계좌에 종속

**결정**: 3번. 각 계좌가 자신의 연동 정보를 완결적으로 소유하면, 특정 증권사의 규칙(예: KIS의 국내/해외 동일 계좌번호)이 시스템 전체로 누출되지 않는다.

Account의 정의는 [D-023](../../decisions/D-023-account-is-a-bankbook.md)이 기준이다. `exchange`를 포함한 지금의 [데이터 모델](03-data-model.md#account)은 그대로이며, 아직 정하지 않은 것은 D-023에 있다. 한국투자증권의 미국 통장의 거래소의 자리는 [D-024](../../decisions/D-024-kis-overseas-account.md)가 정했다.

### D-ACC-02: KIS 국내/해외가 같은 계좌번호인데 왜 분리하는가

KIS에서는 국내·해외 주식이 동일한 계좌번호와 APP KEY를 공유한다. 그러나 Ante에서는 별도 Account로 분리한다. Account는 실제 통장의 개념이기 때문이다([D-023](../../decisions/D-023-account-is-a-bankbook.md)).

**Account가 따로인 이유**: 원화로 한국 거래소를 거래하는 통장과 해외 거래소를 거래하는 통장은 서로 다른 통장이다. 원화 예탁금과 외화 예수금은 따로 잡힌다. D-023은 통화를 Account를 가르는 기준으로 정하지 않는다.

**같은 계좌번호가 기준이 아닌 이유**:
- 번호를 어떻게 주는지는 증권사의 사정이다. 다른 증권사(예: Interactive Brokers)는 완전히 별개의 인증·계좌 체계를 가질 수 있다

**Account를 나누는 이유가 아닌 것**:
- API 경로, TR ID, 필수 파라미터의 차이 (domestic-stock vs overseas-stock) — 어댑터가 따로인 이유다
- credentials 중복 저장 — 나눈 결과로 허용하는, 확장성을 위한 의도적 선택이다

### D-ACC-03: Strategy는 왜 Account 밖인가

**문제**: 전략이 대상 시장 정보(exchange)를 알아야 하는데, Account에 종속시킬지 독립으로 둘지.

**선택지**:
1. ~~Account에 종속~~ — 같은 로직의 전략을 KRX/NYSE 양쪽에서 쓰려면 두 번 등록해야 함. 시장 중립 전략을 표현하기 어려움. 백테스트 시 계좌를 미리 정해야 하는 제약.
2. **글로벌 Registry + `StrategyMeta.exchange`** — 전략 하나를 여러 계좌에서 재사용 가능. 백테스트 시 계좌 없이 자유롭게 실행 가능.

**결정**: 2번. 전략은 글로벌 Registry에 등록하고, `StrategyMeta.exchange`로 대상 시장을 명시한다. 봇 생성 시 계좌의 exchange와 전략의 exchange 호환성을 검증하여 불일치를 방지한다.

```python
# 봇 생성 시 호환성 검증
if strategy.meta.exchange != "*" and strategy.meta.exchange != account.exchange:
    raise IncompatibleExchangeError(
        f"전략 '{strategy.meta.name}'은 {strategy.meta.exchange}용이지만, "
        f"계좌 '{account.account_id}'는 {account.exchange}입니다."
    )
```

`exchange="*"`인 전략은 시장 무관(OHLCV만 있으면 동작)하므로 어떤 계좌에든 배정 가능하다.

### D-ACC-04: Data Store와 Backtest는 왜 Account 밖인가

**문제**: 시세 데이터를 계좌에 종속시킬지 독립 모듈로 둘지.

**결정**: 독립 모듈. 시장 데이터는 계좌 고유 데이터가 아니라 공공 데이터다.

**이유**:
- KRX 삼성전자 일봉은 어떤 KRX 계좌에서 조회하든 동일
- 같은 exchange의 계좌를 추가해도 데이터를 다시 수집할 필요 없음
- 백테스트는 계좌 없이도 실행 가능해야 함 ("이 전략을 NYSE 데이터로 돌려보자"가 계좌 생성 전에도 가능)
- 데이터의 자연 키는 `(exchange, symbol, timeframe)`이지 `account_id`가 아님

Data Store는 exchange, symbol, timeframe으로 나눈다. 봇은 자기 계좌에 저장된 exchange의 봉을 읽고, 그 값이 `TEST`인 계좌의 봇만 `KRX`의 봉을 읽는다(`src/ante/core/exchange.py`의 `bar_exchange`). Data Store의 읽기와 APIGateway의 봉 조회에 같은 값을 넘긴다. 그 거래소의 봉이 없어도 다른 거래소의 경로를 찾지 않는다. `TEST`의 경로에 넣은 봉은 봇이 읽지 않고 백테스트만 읽는다.

### D-ACC-05: ante init에서 계좌를 어떻게 다루는가

**최초 설계**: `ante init` → Master 계정 + KIS 연동 + 알림 + 데이터 API (대화형)

**과도기**: `ante init` → Master + 테스트 계좌 자동 + 실계좌 대화형 등록 옵션 + 알림 + 데이터 API

**현행 (재설계 2026-04, #1125)**: `ante init` → **비대화형** 최소 bootstrap. master 멤버 1개 + default test account(`broker_type="test"`, `trading_mode=VIRTUAL`) 1개만 생성한다.

```bash
ante init [--member-id owner] [--name Owner] [--dir <경로>]
```

`ante init`은 더 이상 KIS 실계좌 / Telegram / DataFeed / 기존 broker→account 마이그레이션을 다루지 않는다. 사용자/Agent가 후속 명령으로 명시적으로 추가한다:

- 실거래 계좌(KIS 등): 서버 정지 상태에서 `ante account create`에 `--broker-type`, `--account-id`,
  `--name`, `--trading-mode`와 credential 옵션(`--credential`/`--credential-env`/`--credential-file`)을
  명시한다. 입력 계약은 [cli/02-design-decisions.md — 비대화형 입력 계약](../cli/02-design-decisions.md#비대화형-입력-계약-cli-non-interactive-input-contract),
  명령 시그니처는 [cli/03-commands.md — `ante account` 계좌 관리](../cli/03-commands.md#ante-account--계좌-관리)를 따른다.
- Telegram: `<config_dir>/secrets.env` 직접 편집 (`TELEGRAM_BOT_TOKEN=`, `TELEGRAM_CHAT_ID=`)
- DataFeed API 키: `ante feed config set ANTE_DATAGOKR_API_KEY <key>` / `ANTE_DART_API_KEY`

`account create`에서 broker 책임 경계는 두 SSOT로 분리된다.

- `BROKER_REGISTRY` (`src/ante/broker/registry.py`): `broker_type` 문자열 → `BrokerAdapter`
  매핑. `--broker-type` enum 검증에 사용한다.
- `BrokerPreset` (`src/ante/account/models.py`의 dataclass): broker별 default 값 + `required_credentials`
  목록을 보유. `--credential*` key 검증의 SSOT다.

`--broker-config key=value`는 1.0 범위에서 free-form pass-through로 받아
`Account.broker_config: dict[str, Any]`에 저장한다. `BrokerPreset`에 `optional_broker_config`
필드를 신설하지 않으며, broker별 known optional key 검증은 broker adapter 초기화
시점으로 위임한다.

**1.0 silent ignore trade-off**: 1.0에서 broker adapter가 unknown `broker_config` key를
거부하지 않고 silent ignore할 수 있다(예: KIS adapter는 `config.get("is_paper", ...)`
형태로 known key만 읽음). 사용자가 오타나 잘못된 key를 `--broker-config`로 넘겨도
검증되지 않는다. 이는 1.0 의도된 trade-off이며, 후속 이슈에서 `BrokerPreset.optional_broker_config`
모델과 `UNKNOWN_BROKER_CONFIG_KEY` 검증을 도입한다.

테스트 계좌(`account_id: "test"`)는 `ante init`이 항상 자동 생성하므로, 사용자는 실계좌 등록 없이도 가상 자금으로 시스템 전체 흐름을 체험할 수 있다.

> 상세 init 계약 (생성 산출물·멱등성·플래그)은 [cli/03-commands.md](../cli/03-commands.md#ante-init--시스템-초기-설정) 참조.

### D-ACC-08: Account ID 계약 (runtime/creation 정책 분리)

**문제**: account-scoped 데이터/이벤트/명령에서 빈 문자열, ``None``,
``"default"`` 같은 fallback 값이 흘러들 때 cross-module 회귀가 발생한다.
또한 ``ante init``이 자동 생성하는 ``"test"`` 계좌는 runtime valid이지만
사용자가 같은 ID로 새 계좌를 만들 수 있어서는 안 된다.

**결정**: runtime invalid와 creation invalid를 분리한 helper를 두고 모든
account-scoped 진입점의 SSOT로 삼는다. 계좌 ID 검증의 단일 정의는
``ante.core.account_id``에 있고 ``ante.account.scoping``이 재수출한다.

- **runtime invalid**: ``None``/``""``/``"default"``/패턴 위반 — 모든 시점에서 거부
- **creation invalid**: 위에 더해 ``"test"`` 추가 거부 (bootstrap seed 전용)
- **bootstrap 우회**: ``AccountService.create_default_test_account``가
  private :meth:`AccountService._create_seed_account` helper를 통해서만
  RESTRICTED 가드를 우회한다. public ``create()`` API에는 우회 플래그가 없고,
  seed helper는 ``(broker_type, default_account_id)`` pair가 ``BROKER_PRESETS``
  와 정확히 일치할 때만 통과시킨다 (#1216 P2). 이 경로 외에는 우회 불가

상세 계약과 helper API는 [14-account-id-contract.md](14-account-id-contract.md)
참조. 후속 적용은 #1240 (SPLIT-1: Event marker + Trade/Treasury/Rule),
#1241 (SPLIT-2: Bot/Main + Approval payload),
#1242 (SPLIT-3: APIGateway/Stream + multi-account lifecycle),
#1218 (Read query / edge resolver), #1219 (DB schema/index)
에서 반영한다.

### D-ACC-09: Runtime readiness 축은 AccountStatus와 직교한다

> 계약 확정: #2396. 실제 동작은 구현 #2397(축 i readiness 모델)·#2398(축 ii active-order gate) 머지 후. 본 절은 스펙 계약만 정의한다.

**배경 (#2395)**: KIS 토큰 압박(`EGW00133`) + timeout으로 startup 중 일부 계좌의 broker / treasury / fill / reconcile 스케줄러가 건너뛰어진 채 기동되었으나, 이후 전략 경로가 별도 broker로 실주문·체결했다. fill scheduler가 부재해 **체결 DB 누락·미추적 포지션**이 발생했다. 근본 원인은 **active 주문 경로와 fill/treasury/reconcile readiness의 디커플링**이다. 주문 가능 여부가 service-health(스케줄러 등록 성공)와 분리되어 있었기 때문이다.

**결정**: `AccountStatus`(user kill-switch 축)와 **직교하는** 별도의 service-health 자동축으로 **per-account runtime readiness**를 도입한다. SSOT는 신규 `RuntimeReadinessRegistry`다.

#### (1) SSOT = `RuntimeReadinessRegistry` (registry-owned)

readiness 권위는 신규 `RuntimeReadinessRegistry` **단독**이다. `Services` 필드 `s.runtime_readiness`로 1개 인스턴스를 만들어 main(등록자)과 gateway / RuleEngine / Treasury(reader)에 **동일 인스턴스**를 주입한다.

- readiness를 `account_service`에 두면 broker 캐시 유무와 다시 결합되어 #2372(포지션 소유·broker 캐시 분리) 의도가 무너진다. authority는 broker 캐시가 아니라 **스케줄러 등록 성공/실패**다.
- `Services`의 `fill_schedulers` / `reconcile_schedulers` / `fill_catch_up_failed_accounts` dict는 **스케줄러 인스턴스 보관용**일 뿐이다. reader가 이 dict들을 직접 보면 state drift가 생기므로, registry가 이들을 **derivation source로 흡수**해 SSOT를 하나로 모은다. reader(gateway / RuleEngine / Treasury)는 registry만 조회한다.

#### (2) 4 플래그 (per-account, 디폴트 = not_ready)

per-account 4개 플래그를 둔다. 디폴트 초기값은 `not_ready`이며, 명시 `mark_ready` 이전에는 차단한다(**fail-closed**).

| 플래그 | ready 조건 | 비고 |
|---|---|---|
| `broker_ready` | `_init_gateway` connect 성공 시점 mark | get_cached_broker live-poll 아님([must_fix F]). 하루의 시간대를 읽지 못하면 연결을 만들지 못한다 |
| `treasury_sync_ready` | `_init_treasury_sync`가 해당 계좌 `treasury.start_sync` 성공 | VIRTUAL은 broker 없이 Trade-DB sync 시작 가능. 하루의 시간대를 읽지 못하면 시작하지 않는다 |
| `fill_reconcile_ready` | `id in s.fill_schedulers` (catch_up_once + start 성공). 이력이나 보유를 끝까지 받지 못한 catch_up_once도 ready다([broker-adapter/18](../broker-adapter/18-fill-recovery.md) §6.1) | 등록 시점 registry mark |
| `reconcile_ready` | `id in s.reconcile_schedulers` (start 성공) | 등록 시점 registry mark |

`active_trading_ready(id)`는 **필요 플래그 전부의 AND**를 계산하는 단일 derive 함수로 정의하며, reader는 이 함수만 호출한다. 4 readiness(broker / treasury_sync / fill_reconcile / reconcile)는 전부 active-trading 전제이므로, 면제 매트릭스로 면제된 플래그를 `true`로 취급한 뒤 AND한다.

#### (3) 단일 mark 경로 ([must_fix F])

4 플래그 전부 등록자(`main._init_*`)가 connect / start **성공·실패 시점**에 `mark_ready(id, flag)` / `mark_not_ready(id, flag, reason)`로 명시 기록하는 단일 경로로 정의한다. main의 `_init_*`은 스케줄러 등록과 **동시에**(등록 직후 1:1, 별도 mirror·지연 동기화 아님) registry를 mark한다.

- `broker_ready`도 `get_cached_broker` live-poll이 아니라 `_init_gateway` connect 성공/실패 mark로 일원화한다. `get_cached_broker`는 per-account lock 조회라 active-order hot-path(매 주문 평가)에 부적합하다([must_fix F]).

#### (4) 면제 매트릭스 ([must_fix A], normative)

면제 키는 코드 실제 분기축에 정렬한다. `trading_mode`가 `virtual`이고 `broker_type`이 [`BROKER_PRESETS`](03-data-model.md#broker_presets)에 있는 계좌는 `treasury_sync_ready`를 뺀 셋이 면제다. 아래 표는 이 정의를 등록된 타입마다 편 것이다. `virtual`은 `broker_type`이 아니라 `TradingMode` 값이다. `treasury_sync_ready`의 분기축은 `trading_mode`(VIRTUAL → broker=None Trade-DB sync / LIVE → get_broker 의존)이고, broker / fill / reconcile_ready의 분기축은 connect 성공 여부다.

| broker_type | trading_mode | broker_ready | treasury_sync_ready | fill_reconcile_ready | reconcile_ready |
|---|---|---|---|---|---|
| test | virtual | 면제(항상 ready) | 요구 | 면제 | 면제 |
| kis-domestic | virtual | 면제 | 요구 | 면제 | 면제 |
| kis-domestic | live | 요구 | 요구 | 요구 | 요구 |
| mock | virtual | 면제 | 요구 | 면제 | 면제 |
| kis-overseas | virtual | 면제 | 요구 | 면제 | 면제 |

- virtual은 broker API를 미호출하므로(주문은 `VirtualExecutor`가 가상 체결, [api-gateway.md](../api-gateway/api-gateway.md) "Virtual 주문 라우팅" 참조) broker / fill / reconcile이 무의미하다. test도 동일하다. **단, virtual broker_ready 면제는 VirtualExecutor의 시장가 가격 안전(가격 조회 실패 시 0원 체결 금지·terminal reject, api-gateway.md 참조)과 짝을 이룬다** — broker 장애 중 virtual 시장가 0원 체결 회귀 방지. **virtual / test fill·reconcile은 broker-backed 스케줄러를 등록하지 않고 registry에 no-op으로 ready mark(면제)한다([must_fix H] 재정의 / R2 정합)** — broker-backed 등록을 유지하면 `_init_fill_recovery_schedulers`/`_init_reconcile_scheduler`이 `get_broker`를 호출해 virtual을 KIS 토큰/connect 실패에 **재노출**하여 readiness 분리 전제가 붕괴되기 때문이다. readiness SSOT는 registry 단독이므로 broker-backed dict에 virtual key가 없어도 drift가 없다(registry no-op mark가 단일 권위). LIVE 계좌만 broker-backed 스케줄러 등록 → registry mark.
- 미래 타입의 default 정책은 **fail-closed**다. 프리셋에 없는 타입은 거래 모드와 무관하게 넷 다 요구다. 프리셋을 더한 타입의 가상 계좌는 면제되고 표에 행을 더한다. 실전은 늘 넷 다 요구다.
- `mock`과 `test`와 `kis-overseas`는 가상 전용이라 `live` 행을 두지 않는다. 그 조합은 계좌 생성과 어댑터 조립에서 거부되며([broker-adapter/12-test-broker-adapter.md](../broker-adapter/12-test-broker-adapter.md#가상-전용)), 매트릭스에서는 위 fail-closed 기본 정책을 따른다. 시나리오 하네스의 테스트 주입으로 열린 `(mock, live)` 계좌도 이 기본 정책(넷 다 요구)을 따른다.

#### (5) 자동전이 ([must_fix B], normative)

- **startup 실패** (`get_broker` / `connect` / `start` 예외 → continue): 해당 플래그 `mark_not_ready(reason=EGW00133 / timeout / ...)`.
- **회복 전이원**: `_reconnect_broker`는 `update()` 가드(`mark_runtime_started` 후 차단)로 런타임 unreachable이라 회복 경로로 쓸 수 없다. 회복 전이원은 (a) `get_broker()` lazy cache-miss connect 성공 hook, 또는 (b) **신규 self-healing background retry loop**(net-new)다.
- **회복 시 self-healing 재등록**: broker 회복 후 fill_recovery + reconcile + treasury_sync를 **idempotent re-register**한 뒤 전부 성공 시 플래그를 ready로 전이한다. `catch_up_once`는 멱등(#1946 barrier `s.fill_catch_up_failed_accounts` 보존)이라 재등록이 안전하다. 준비가 된 계좌에 일일 보고의 스케줄러가 없으면 만든다.
- **회복 알림**: 「Broker 연결 실패」나 「Treasury 잔고 동기화 실패」를 알린 계좌의 `active_trading_ready`가 self-healing으로 참이 되면 「계좌 거래 준비 회복」을 한 번 알린다. 일부 플래그만 ready가 된 동안에는 알리지 않는다. 필요한 플래그가 모두 ready가 된 뒤에는 플래그를 내리는 경로가 없어, 기동마다 계좌당 많아야 한 번이다. 문제의 시각과 길이는 처음 알린 때부터이고, 두 문제를 모두 알렸으면 이른 쪽이다.
  - 거부의 사유가 위 플래그 이름인(예: `account_not_ready: treasury_sync_ready`) 「주문 차단: account not_ready」의 바탕은 이 회복으로 끝난다. 킬 스위치와 거래 규칙의 차단은 풀리지 않는다. 잔고 동기화는 다시 시작했을 뿐 첫 결과는 아직 모른다.
  - 한계: 두 알림 없이 `not_ready`였던 계좌(예: 체결 복구만 실패)의 회복은 알리지 않는다. 서버를 다시 띄우면 그 전에 알린 문제의 회복은 알리지 않는다.

#### (6) self-healing liveness invariant ([must_fix C], R3, normative)

self-healing background retry loop는 broker가 `not_ready`인 동안 **무기한 재시도**를 지속한다(bounded backoff / cooldown, `EGW00133` ~60s에 정렬). `max attempts`는 **계좌 lifetime이 아니라 per-burst / 연결시도 단위에만** 적용한다. 일시 토큰 압박이 영구 `not_ready`로 고착되어서는 안 된다.

> **liveness invariant (normative)**: broker 회복이 가능한 한, `not_ready` 계좌는 **유한시간 내 ready로 전이**한다. 이 invariant가 깨지면 transient 실패가 permanent로 역회귀하여 gate(축 ii) 도입 후 정상 주문이 영구 거부되어 #2395를 다른 형태로 재생산한다. gate soundness(축 ii)는 self-healing liveness(축 i)에 종속하므로, 구현 #2397의 liveness invariant가 구현 #2398 머지 전 검증되어야 한다.

self-healing backoff 주기 / 최대 시도 / startup 타임아웃은 config로 노출한다.

#### (7) 런타임 저하 백스톱 ([must_fix E])

`broker_ready`는 startup snapshot mark다. 런타임 중 broker가 저하(토큰 만료·세션 단절)되어도 `is_connected`가 토글되지 않을 수 있다. 이 경우는 (a) 별도 `mark_not_ready` 경로, 또는 (b) 계층 3 fail-closed 백스톱([11-order-flow.md](../broker-adapter/11-order-flow.md) 참조)이 안전망 역할을 한다.

#### (8) AccountStatus.SUSPENDED와 직교 (normative)

두 축은 **직교**한다.

- `AccountStatus.SUSPENDED`: user-initiated kill-switch([05-eventbus-integration.md](05-eventbus-integration.md), BotManager가 실행 중인 소속 봇을 중지하고 그 계좌의 열린 주문을 취소한다).
- runtime readiness: service-health 자동축. readiness `not_ready`는 봇을 stop하지 않고 active-order만 gate한다.

active-trading 차단 효과는 **일관**한다(둘 중 하나라도 막으면 거부). 단 readiness는 `AccountStatus`를 변경하지 **않는다**(SUSPENDED 자동 전이 금지 — user 결정 침해 방지). `RuleContext.account_status` dead field는 readiness gate와 별개로 유지하며, 정리(제거 vs 유지)는 별 PR로 권고한다(open question; [rule-engine/05-rule-context.md](../rule-engine/05-rule-context.md) caveat 참조).

**SUSPENDED kill-switch 적용 지점 (normative, #2398 attempt4-b / attempt5)**: SUSPENDED는 **계층1 primary + final backstop(in-flight)** 로 적용한다(단일 chokepoint 금지·"둘 중 하나라도 막으면 거부" defense-in-depth와 정합). 계층1(`RuleEngine`)이 1차로 차단하지만, 계층1 통과 후 Treasury(계층2) reserve·rate-limit·broker 획득(또는 VirtualExecutor 가상 체결) await 중 user가 `account suspend`를 실행하면 그 in-flight 주문은 계층1 시점 status를 이미 통과한 상태다.

**final backstop은 경로별로 비대칭이다(attempt5 P2)**: APIGateway는 virtual(`trading_mode != LIVE`) 주문의 `broker.place_order`를 **silent skip**하므로([api-gateway.md](../api-gateway/api-gateway.md) "Virtual 주문 라우팅"), 계층3(`gateway`)의 SUSPENDED 재확인은 **virtual 주문에 도달하지 않는다**. 따라서 in-flight SUSPENDED 차단의 **최종 backstop은 경로별로 다르다**:

- **LIVE 경로 = 계층3 `gateway`**: `gateway.submit_order` → `broker.place_order` **직전** 단일 재확인 지점에서 **readiness AND status(SUSPENDED)** 를 함께 재평가해 in-flight suspend를 잡는다.
- **virtual 경로 = `VirtualExecutor`**: gateway가 virtual을 skip하므로 VirtualExecutor가 virtual 경로의 **유일한 최종 backstop**이다. `FillApplier.apply_direct_fill`/`OrderFilledEvent` **직전**, 기존 G9 readiness 차단과 **동일 지점·동일 단일 fetch**에서 **status(SUSPENDED)도 함께** 재확인한다(LIVE 경로 `account_suspended` 차단과 대칭).

두 경로 모두 status는 **단일 fresh fetch**(await 이후 최신값)로 보며 routing 스냅샷을 재사용하지 않는다(stale 통과 금지). status 3-state(verified / `STATUS_UNAVAILABLE` 검증불가 fail-closed / `None` 소스미구성) 도출은 계층1·계층3·VirtualExecutor가 **동일 공유 헬퍼**(`ante.account.gate.resolve_account_status` / `derive_account_status`)를 써 중복 구현을 금지한다(SSOT). status 차단 reason은 `account_suspended` / `account_status_unavailable`이며 `OrderFailedEvent`로 귀결돼 reserve를 정확 해제하고(G3) G6 운영자 알림(error/system)을 정확히 1회 발행한다([broker-adapter/11-order-flow.md](../broker-adapter/11-order-flow.md) 계층3 census 참조). 도출한 status를 차단 reason으로 바꾸는 것은 한 함수(`ante.account.gate.account_status_block_reason`)이고 새 주문과 정정이 함께 쓴다.

> **구현 분할 anchor**: 구현 #2397(축 i readiness 모델·SSOT·self-healing, 선행 없음·독립)이 registry를 채운다(이 PR은 gate를 켜지 않음 — 관측-only, 주문 동작 불변). 구현 #2398(축 ii active-order gate)은 **#2397 필수 선행**이다. 구현 #2399(축 iii KIS token single-flight)는 독립이다.

### D-ACC-07: Account lifecycle cold-path contract

**결정**: 계좌 구조 변경은 서버 정지 상태에서만 허용한다. 서버 실행 중에는
계좌별 런타임 상태 전이와 조회만 허용하고, Treasury/RuleEngine/Gateway/Bot에 새 계좌나
새 브로커 설정을 hot wiring하는 것을 1.0 범위에서 지원하지 않는다.

**런타임 중 허용**:

명령마다의 실행 분류: [`cli-execution.md`](../../architecture/generated/cli-execution.md), IPC 명령의 대상 서비스: [`ipc-commands.md`](../../architecture/generated/ipc-commands.md) (코드에서 생성된다). 서비스의 메서드와의 대응은 핸들러(`src/ante/ipc/registry.py`의 `_handle_<명령의 점을 밑줄로>`)가 정본이다.

**cold-path 전용**:

서버 실행 중에는 계좌의 `cold_path` 명령과 `src/ante/account/service.py`의 `STRUCTURAL_FIELDS`를 담은 수정(`AccountService.update`)이 `ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER`로 거부된다. `AccountService.IMMUTABLE_FIELDS`는 생성 뒤 바꿀 수 없다 — 서버를 멈추고 새 계좌를 만든 뒤 옛 계좌를 지운다.

**차단 규칙**:

1. cold-path 전용 CLI는 먼저 같은 `config_dir`의 서버 실행 여부를 [정본의 판정](../config/03-design-decisions.md#10-단일-active-runtime-정책)으로 확인한다.
2. 서버가 실행 중이면 DB를 열기 전에 실패한다.
3. cold-path structural mutation은 runtime IPC 대상이 아니다.
4. 서버는 시작 시 DB의 계좌 목록을 로드하고, 그 구조를 해당 프로세스의 계좌 topology로 고정한다. 구조 변경 후에는 서버 재시작이 필요하다.
