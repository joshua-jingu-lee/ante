# DataStore 모듈 세부 설계


> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/data/` 를 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) §7 데이터 저장소, [data-feed/README.md](../data-feed/README.md) 배치 수집, [api-gateway.md](../api-gateway/api-gateway.md) DataProvider

이 디렉토리는 300줄을 넘던 모듈 스펙을 주제별 문서로 분할해 관리한다.
계약 SSOT는 이 README의 문서 목록과 주제별 하위 문서다.

| 문서 | 내용 |
|---|---|
| [01-overview.md](01-overview.md) | 개요 |
| [02-write-ownership.md](02-write-ownership.md) | 쓰기 소유권 |
| [03-design-decisions.md](03-design-decisions.md) | 설계 결정 |
| [04-dependencies.md](04-dependencies.md) | 의존 관계 |
| [05-datafeed-relationship.md](05-datafeed-relationship.md) | DataFeed와의 관계 |
| [07-cross-module-notes.md](07-cross-module-notes.md) | 타 모듈 설계 시 참고 |
