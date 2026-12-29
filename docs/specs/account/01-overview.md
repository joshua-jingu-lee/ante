# Account 모듈 세부 설계 - 개요

> 인덱스: [README.md](README.md)

# 개요

Account는 **거래소·통화·브로커·수수료·인증 정보를 하나로 묶는 최상위 엔티티**다.
Account는 실제 통장의 개념이다([D-023](../../decisions/D-023-account-is-a-bankbook.md)).
봇, Treasury, Rule Engine이 계좌에 종속되어 배타적으로 관리되며, 시장별 차이는 계좌 안에 캡슐화된다.

**주요 기능**:
- **시장 연동 정보의 완결적 소유**: 거래소·통화·브로커 유형·인증 정보·수수료 등
- **BrokerAdapter 인스턴스 생성·관리**: 계좌에 종속된 브로커 어댑터의 lazy init + 캐싱
- **계좌 CRUD 및 상태 관리**: ACTIVE / SUSPENDED / DELETED 상태 전이
- **Kill Switch 통합**: 계좌 정지/활성화를 통한 거래 중단 메커니즘

### Account가 하지 않는 것

- 주문 실행 → BrokerAdapter (Account가 생성한 인스턴스)
- 잔고·예산 관리 → Treasury (Account에 종속)
- 전략 정의·검증 → Strategy Registry (글로벌, 봇을 통해 계좌에 연결)
- 전략 성과·거래 기록 → Trade 모듈 (account_id로 scoping)
- 결재 처리 → Approval (account_id를 참조하여 맥락 구분)
- 룰 평가 → Rule Engine (Account에 종속)

### Account 중심의 모듈 구조

**Member만이 여러 Account에 걸쳐 존재하는 유일한 엔티티다.** Strategy, Data, Backtest는 계좌에 종속되지 않는 독립 모듈이다. 나머지 실행·자금·리스크 모듈은 Account 안에서 완결된다.

```
Member (owner, agent-01, ...)         ← 여러 Account에 연결
│
├── Account "test"
│   ├── BrokerAdapter (TestBroker)
│   ├── Treasury (KRW)
│   ├── Rule Engine (룰 인스턴스 + 설정값)
│   ├── Bot [...]
│   └── Instrument (TEST 종목)
├── Account "domestic"
│   ├── BrokerAdapter (KISDomestic)
│   ├── Treasury (KRW)
│   ├── Rule Engine (MDD 15%, 일일 손실 5%)
│   ├── Bot [...]
│   └── Instrument (KRX 종목)
└── Account "us-stock"              ← 가상 모드만
    ├── BrokerAdapter (KISOverseas)
    ├── Treasury (USD)
    ├── Rule Engine (MDD 10%, 일일 손실 3%)
    ├── Bot [...]
    └── Instrument (미국 종목)

독립 모듈 (Account 밖)
├── Strategy Registry (전략 정의, exchange 메타데이터)
├── Data Store (exchange/symbol/timeframe 기준, 여러 계좌가 공유)
└── Backtest Engine (계좌 없이 독립 실행)
```

| Account에 종속 | Account로 scoping | Account 밖 (독립) |
|---------------|-------------------|-------------------|
| BrokerAdapter 인스턴스 | Strategy 성과/실행 이력 | Member (여러 Account에 연결) |
| Treasury (잔고, 예산) | Approval (account_id 참조) | Strategy Registry (정의 + exchange 메타) |
| Rule Engine (룰 인스턴스 + 설정값) | Trade 기록 | Data Store (시세 데이터, exchange 기준) |
| Bot (실행 단위) | | Backtest Engine |
| Instrument (종목 마스터) | | EventBus |
| Commission / Settlement 규칙 | | Audit Log |
| | | Notification |

**종속 vs scoping vs 독립 구분**:
- **종속**: 계좌가 삭제되면 함께 삭제되어야 하는 데이터. 계좌 없이 존재할 수 없음.
- **scoping**: 데이터 자체는 독립적이나 `account_id`로 범위가 지정됨. 조회·필터링·집계 시 계좌 단위로 분리.
- **독립**: 계좌와 무관하거나, 여러 계좌가 공유하는 모듈. 계좌 생성 전에도 사용 가능.

#### 1.0 시점 계좌 구성

| | 테스트 계좌 | 국내 KIS 계좌 |
|---|---|---|
| 생성 경로 | `ante init`이 자동으로 만든다 | 서버 정지 상태에서 `ante account create`로 추가한다 ([D-ACC-05](02-design-decisions.md#d-acc-05-ante-init에서-계좌를-어떻게-다루는가)) |
| `broker_type` / 계좌 id | `test` / `test`(고정 시드 — 새로 만들 수 없다) | `kis-domestic` / `--account-id`로 지정한다(예: `domestic`) |
| 거래 모드 | 가상(`virtual`) 전용 | `--trading-mode`로 가상(`virtual`) 또는 실전(`live`) |
| 인증 정보 | 프리셋의 필수 키(`app_key`·`app_secret`)를 `"test"` 값으로 채운다 | `app_key`·`app_secret`·`account_no` |
| 계좌 안의 모듈 | Treasury·Rule Engine·Bot | Treasury·Rule Engine·Bot |

거래소·통화·거래 시간의 기본값은 [데이터 모델의 프리셋 표](03-data-model.md#broker_presets)를 따르고, 두 수수료율의 기본값은 0이다. Strategy Registry·Data Store·Backtest Engine은 두 계좌 밖에 있다.
