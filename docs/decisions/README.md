# Ante Design Decisions

> 프로젝트 진행 중 내려진 주요 설계 결정을 기록합니다.
> 각 결정은 개별 `D-xxx.md` 문서로 관리하며, 이 문서는 인덱스 역할을 합니다.

## 목록

| ID | 제목 | 날짜 | 핵심 결정 |
|----|------|------|-----------|
| [D-001](D-001.md) | 개발 언어 선택 | 2026-03-12 | Python |
| [D-002](D-002.md) | 아키텍처 패턴 선택 | 2026-03-12 | 이벤트 드리븐 모듈러 모놀리스 |
| [D-003](D-003.md) | 봇 단위 예외 격리 | 2026-03-12 | 봇 단위 예외 격리 적용 |
| [D-004](D-004.md) | 백테스트 엔진 subprocess 분리 | 2026-03-12 | 백테스트를 별도 subprocess로 실행 |
| [D-005](D-005.md) | EventBus 적용 범위 | 2026-03-12 | 핵심 흐름만 EventBus, 나머지는 직접 호출 |
| [D-006](D-006.md) | DB 엔진 및 데이터 저장 전략 | 2026-03-12 | SQLite(WAL) + Parquet 이원 구조 |
| [D-007](D-007.md) | 외부 AI Agent 연동 방식 | 2026-03-12 | CLI 인터페이스 중심 연동 |
| [D-008](D-008.md) | 웹 대시보드 프레임워크 | 2026-03-12 | D-018로 대체된 역사 기록 |
| [D-009](D-009.md) | 프로젝트 디렉토리 구조 | 2026-03-12 | 모듈 경계가 드러나는 디렉토리 구조 |
| [D-010](D-010.md) | Agent 친화적 설계 원칙 | 2026-03-12 | Agent가 독립적으로 탐색·학습·사용 가능한 구조 |
| [D-011](D-011.md) | 설정 관리 전략 | 2026-03-12 | 정적 설정 / 비밀값 / 동적 설정의 3계층 분리 |
| [D-012](D-012.md) | 포지션 소유권 및 자금/리스크 관심사 분리 | 2026-03-12 | 포지션은 Trade, 예산은 Treasury, 리스크는 Rule Engine |
| [D-013](D-013.md) | Stop Order 에뮬레이션 | - | D-025로 대체됨. Stop/Stop-Limit 주문을 시스템 내에서 에뮬레이션 |
| [D-014](D-014.md) | 설정 API 구조 — Config API 단일화 | 2026-03-23 | 설정 화면은 기존 Config API로 일원화 |
| [D-015](D-015-default-deny-auth-gate.md) | default-deny 인증 게이트 | 2026-05-11 | Web/CLI 모두 default-deny + allowlist (opt-out), middleware=인증·dependency=scope |
| [D-016](D-016-canonical-exchange-vocabulary.md) | canonical exchange vocabulary | 2026-05-15 | Ante 전역 canonical exchange 집합·wildcard·legacy 호환 계약 SSOT |
| [D-017](D-017-canonical-symbol-timeframe-vocabulary.md) | canonical symbol/timeframe vocabulary | 2026-05-16 | symbol/timeframe canonical 집합·다축 구분·legacy 호환 계약 SSOT |
| [D-018](D-018-core-interface-cli-ipc.md) | Core Interface CLI/IPC 중심화 | 2026-05-22 | React/HTTP 런타임 제거, CLI/IPC를 활성 운영 인터페이스로 고정 |
| [D-019](D-019-review-gate-redesign.md) | 리뷰 게이트 재설계 | 2026-07-06 | Codex 의존 제거 — @plan-reviewer·/code-review 재배선, 이슈 검증 @issue-reviewer 신설 |
| [D-020](D-020-tool-neutral-contribution-governance.md) | 도구 중립 개발·기여 원칙 | 2026-08-22 | 특정 AI 도구를 필수화하지 않고 내부 이슈·외부 PR 경로와 외부 코드 안전 경계를 단순하게 분리 |
| [D-021](D-021-trust-pyramid-governance.md) | 신뢰 피라미드 기반 개발 거버넌스 | 2026-11-18 | 교정은 검사·구조로 남기고, 변경 파일이 전부 문서·AST 불변·값이 늘지 않은 주석 기준선이면 Gate A 미적용, 주석 금지·지침 산문 동결 |
| [D-022](D-022-bot-lifecycle-single-ownership.md) | 봇 수명주기의 단일 소유 | 2026-12-11 | 봇마다 감독자 하나가 수명주기의 상태를 쓰고 바깥은 바라는 상태만 적으며, 판정은 순수 전이 함수 하나에 둔다 |
| [D-023](D-023-account-is-a-bankbook.md) | Account는 통장이다 | 2026-12-26 | Account를 API의 단위가 아니라 실제 통장의 개념으로 보며, 거래소는 Account를 가르는 기준이 아니다 |
| [D-024](D-024-kis-overseas-account.md) | 한국투자증권 해외 주식 통장(미국)의 일곱 결정 | 2026-12-26 | 이 통장의 거래소는 미국 시장 전체를 이르는 한 값이다. 모든 계좌와 어댑터의 원칙 둘: 하루는 계좌의 시간대의 달력 날짜, 어댑터는 증권사가 받는 주문 유형만 받는다 |
| [D-025](D-025-order-types-follow-the-broker.md) | 주문 유형은 증권사가 주는 것을 따른다 | 2026-12-26 | D-013을 대체한다. 받지 않는 유형은 예산을 잡기 전에 거부하고, 일반 스탑을 없애고, 스톱지정가는 증권사의 주문 구분으로 낸다 |

## 사용 규칙

- 새 결정은 `D-016.md` 같은 새 문서로 추가한다.
- 이 인덱스에는 새 문서 링크와 한 줄 요약만 추가한다.
- 과거 결정을 수정할 때는 해당 `D-xxx.md` 문서를 직접 수정한다.
