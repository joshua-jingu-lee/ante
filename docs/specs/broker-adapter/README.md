# Broker Adapter 모듈 세부 설계


> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/broker/` 를 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) 증권사 연동, [treasury/README.md](../treasury/README.md) 자금 관리 연동

이 디렉토리는 300줄을 넘던 모듈 스펙을 주제별 문서로 분할해 관리한다.
계약 SSOT는 이 README의 문서 목록과 주제별 하위 문서다.

| 문서 | 내용 |
|---|---|
| [01-overview.md](01-overview.md) | 개요 |
| [02-reference-implementations.md](02-reference-implementations.md) | 참고 구현체 분석 |
| [03-adapter-layer.md](03-adapter-layer.md) | 어댑터 계층 구조 |
| [04-broker-adapter-interface.md](04-broker-adapter-interface.md) | BrokerAdapter 인터페이스 (ABC) |
| [05-broker-registry.md](05-broker-registry.md) | BROKER_REGISTRY — 브로커 타입 레지스트리 |
| [06-broker-presets.md](06-broker-presets.md) | BROKER_PRESETS — 브로커 기본값 프리셋 |
| [07-kis-base-adapter.md](07-kis-base-adapter.md) | KISBaseAdapter — KIS 공통 레이어 |
| [08-kis-domestic-adapter.md](08-kis-domestic-adapter.md) | KISDomesticAdapter — 국내주식 전용 |
| [09-kis-overseas-adapter.md](09-kis-overseas-adapter.md) | KISOverseasAdapter — 해외주식 전용 (1.1 범위) |
| [10-commission-info.md](10-commission-info.md) | CommissionInfo |
| [11-order-flow.md](11-order-flow.md) | 주문 처리 흐름 |
| [12-test-broker-adapter.md](12-test-broker-adapter.md) | TestBrokerAdapter — 개발/검증용 테스트 브로커 |
| [13-setup-and-initialization.md](13-setup-and-initialization.md) | 설정 및 초기화 |
| [14-cli.md](14-cli.md) | CLI 인터페이스 |
| [15-reconciliation.md](15-reconciliation.md) | 대사 (Reconciliation) |
| [16-eventbus-integration.md](16-eventbus-integration.md) | 이벤트 버스 연동 (EventBus Integration) |
| [17-notification-events.md](17-notification-events.md) | 알림 이벤트 정의 (Notification Events) |
| [18-fill-recovery.md](18-fill-recovery.md) | 체결 반영 경로 (Fill Recovery) — REST(백스톱), OrderTracker/FillApplier 멱등 |
| [19-scope-out.md](19-scope-out.md) | 스펙 아웃 (Scope-out) |

## 브로커 타입을 하나 더할 때 고칠 문서

| 더하는 것 | 문서 |
|---|---|
| 프리셋의 행 | [account/03](../account/03-data-model.md#broker_presets)의 `BROKER_PRESETS` 표 |
| 두 레지스트리의 키(프리셋과 같은 집합) | [05](05-broker-registry.md) |
| 가상 전용인지 | [05](05-broker-registry.md), [12 「가상 전용」](12-test-broker-adapter.md#가상-전용), [account/02](../account/02-design-decisions.md), [account/03](../account/03-data-model.md#broker_registry), [account/04](../account/04-account-service.md#가상-전용-브로커-타입) |
| 어댑터의 API, 인증, 호출 한도 | 새 어댑터 문서와 이 README의 목록 |
| 받는 주문 유형 | [04 「받는 주문 유형」](04-broker-adapter-interface.md#받는-주문-유형)의 표, [strategy/03-02 「주문 유형과 계좌」](../strategy/03-02-signal-fields.md#주문-유형과-계좌) |
| `stop_limit`을 받으면 주문 내역의 칸 넷과 감시의 기준(장의 끝, 보낸 값의 꼴) | [04](04-broker-adapter-interface.md)의 스톱지정가의 칸의 표, [18 6.4절](18-fill-recovery.md#64-스톱지정가의-감시-3858) |
| 당일 주문이 아닌 `stop_limit` | [18 8절](18-fill-recovery.md#8-eod-만료), [strategy/03-01](../strategy/03-01-strategy-interface.md), [03-02](../strategy/03-02-signal-fields.md), [03-04](../strategy/03-04-provider-and-views.md), [treasury/04](../treasury/04-treasury-interface.md), [bot/03](../bot/03-design-decisions.md), [api-gateway](../api-gateway/api-gateway.md) |
| 실전 타입의 잔고 키 `cash_d2` | [04 「`cash_d2` 키」](04-broker-adapter-interface.md) |
| 주문 이력의 `timestamp` 어휘와 기간 인자를 쓰는지 | [cli/03](../cli/03-commands.md)의 `broker order-history`(도움말도 함께) |
| 준비 면제의 행 | [account/02](../account/02-design-decisions.md)의 D-ACC-09 매트릭스 |
| 자동으로 붙일 기본 룰 | [account/03](../account/03-data-model.md#broker_presets)의 `BROKER_PRESETS` 표의 `default_rule_types` |
| 매수가능액을 물을 대표 종목(`purchasable_probe_symbol`) | [04](04-broker-adapter-interface.md)의 `get_buyable()`, 새 어댑터 문서 |
| 프리셋이 제공하는 거래소 | [core](../core/core.md#canonical-known-vs-10-runtimeaccount-supported)의 제공 여부의 표 |
| 마감 시각(실행 시각이 자정을 넘는지) | [trade/07 「일별 성과 산식」](../trade/07-notification-events.md#일별-성과-산식)의 한계의 문장 |
