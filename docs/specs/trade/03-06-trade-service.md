# Trade 모듈 세부 설계 - 설계 결정 - TradeService — 통합 인터페이스

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# TradeService — 통합 인터페이스

구현: `src/ante/trade/service.py` 참조

#### 퍼블릭 메서드

공개 메서드: `src/ante/trade/service.py`의 `TradeService`(시그니처와 설명은 소스의 독스트링이 정본이다).

**근거**:
- 파사드 패턴 — 외부에서는 TradeService만 사용, 내부 구현(Recorder/History/Tracker) 은닉
- CLI와 내부 서비스가 동일한 인터페이스로 접근
- `get_summary()`: 봇 상세 요약 조회 시 한 번의 호출로 필요 데이터 수집
- `correct_position()`, `insert_adjustment()`: Reconciler 전용 보정 API — 보정 이력을 기록하여 감사 추적 가능
