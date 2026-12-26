# Strategy 모듈 세부 설계 - 설계 결정 - StrategyContext — 전략에 노출되는 제한된 API

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# StrategyContext — 전략에 노출되는 제한된 API

구현: `src/ante/strategy/context.py` 참조

Bot이 생성하여 전략에 주입하는 제한된 시스템 API이다. 전략은 StrategyContext를 통해서만 데이터 조회, 포트폴리오 조회, 주문 관리, 파일 접근, 로깅에 접근한다.

#### StrategyContext 추가 메서드

공개 메서드: `src/ante/strategy/context.py`의 `StrategyContext`(시그니처와 설명은 소스의 독스트링이 정본이다).

**파일 접근 보안**:
- `strategies/` 디렉토리 하위만 접근 허용
- 절대 경로 차단, `../` 등 경로 탈출 시도 시 `StrategyFileAccessError` 발생
- 전략이 학습 데이터, 설정 파일 등을 읽을 때 사용

**설계 근거**:

1. **전략은 StrategyContext를 통해서만 시스템과 상호작용**
   - EventBus, BrokerAdapter, Config 등 시스템 내부에 직접 접근 불가
   - NautilusTrader도 유사 패턴: Strategy가 trading node의 cache/portfolio에 접근하되, 직접 코어를 건드리지 않음

2. **신규 주문은 Signal 반환, 취소/정정은 StrategyContext 메서드**
   - 신규 주문: on_step() → Signal 반환 → Bot이 OrderRequestEvent 발행
   - 취소/정정: ctx.cancel_order() / ctx.modify_order() → 내부 큐 → Bot이 일괄 처리
   - 두 경로 모두 EventBus를 통해 RuleEngine 검증을 거침
   - NautilusTrader는 submit/cancel/modify 모두 전략 메서드로 직접 호출 — Ante도 취소/정정은 메서드 방식 채택 (기존 order_id를 참조해야 하므로 Signal 반환보다 자연스러움)
   - **v1=price-only (#2391)**: `ctx.modify_order()`는 **`open` 주문의 가격 정정(수량 불변)을 지원**한다. 룰 위반·판정의 길의 예외·v1 가격 preflight 실패 시 RuleEngine이 사유로 먼저 거부하고, 룰 통과 시 Gateway가 fail-closed 게이트 후 broker 위임 → 성공 시 `OrderModifyExecutedEvent`(`on_order_update` status=`modified`), 고급 케이스(수량변경·예산증가 buy·부분체결/터미널·무효 인자·orgno 미상)는 사유별 `OrderModifyRejectedEvent`로 거부한다(후속 #2393). 고급 정정이 필요하면 `ctx.cancel_order()` 후 재주문 패턴을 사용한다. 정정의 실전 확인 상태는 [broker-adapter/08 「정정 바디 계약」](../broker-adapter/08-kis-domestic-adapter.md#order-rvsecncl-정정-바디-계약-2391-v1price-only)이 적는다.

3. **DataProvider 추상화**
   - 라이브 모드: API Gateway를 통한 실시간 데이터
   - 백테스트 모드: Parquet에서 로드한 과거 데이터
   - 전략 코드 수정 없이 두 모드에서 동일하게 동작

4. **PortfolioView (읽기 전용)**
   - 전략이 포지션/잔고를 조회만 가능, 직접 변경 불가
   - 변경은 주문 체결 시 Treasury가 자금 정산, Trade 모듈이 포지션 업데이트 수행
