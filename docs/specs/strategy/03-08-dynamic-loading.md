# Strategy 모듈 세부 설계 - 설계 결정 - 전략 파일 동적 로딩

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# 전략 파일 동적 로딩

구현: `src/ante/strategy/loader.py` 참조

`importlib.util` 기반으로 전략 파일을 동적 로드하여 Strategy 하위 클래스를 반환한다.

**근거**:
- FreqTrade와 동일한 `importlib.util` 기반 동적 로딩
- 파일 1개 = 전략 1개 원칙 — 모호함 방지
- 전략은 부를 때마다 디스크의 소스를 컴파일해 실행한다. 바이트코드 캐시(`__pycache__`)를 읽지도 쓰지도 않는다 — 같은 이름·크기·수정 시각의 다른 소스가 옛 코드로 실행되지 않도록(#3269)
- 로더는 검증기([03-09](03-09-strategy-validator.md))와 같은 읽기 함수로 읽은 텍스트를 컴파일한다. 소스 머리의 인코딩 선언을 따르지 않는다 — 파일 내용이 같으면 검증기가 분석한 텍스트와 로더가 실행하는 텍스트가 글자 단위로 같다. 그 읽기에 실패하는 파일(올바른 UTF-8이 아닌 파일)은 로드 오류(`StrategyLoadError`)다
- 백테스트는 전략 파일을 한 번 읽어 그 텍스트를 검증하고 같은 텍스트를 로드한다(`StrategyLoader.load(path, source=텍스트)` — 그 경로를 파일 이름으로 컴파일하고 파일을 다시 읽지 않는다) — 검증과 로드 사이에 파일이 바뀌어도 실행되는 것은 검증한 텍스트다
- 클래스 자체를 반환 (인스턴스가 아닌) → Bot이 StrategyContext 주입하며 인스턴스화
