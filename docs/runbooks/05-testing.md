# 05. 테스트 전략

> 테스트 프레임워크, 구조, 커버리지 기준을 정의한다.

---

## 1. 테스트 프레임워크

| 도구 | 용도 |
|------|------|
| `pytest` | 테스트 실행 |
| `pytest-asyncio` | async 테스트 지원 |
| `pytest-cov` | 커버리지 측정 |

## 2. 테스트 구조

테스트는 `tests/` 아래에 단위(`unit/`), 통합(`integration/`), e2e(`e2e/`), 공용
픽스처(`fixtures/`)로 구성된다. `unit/`은 규모가 커지면서 도메인별 서브패키지로도 나뉜다. 워크플로 스크립트는 `.github/scripts/*.js`로 두고 같은 자리의 `*.test.js`를 CI `lint` 잡이 `node --test`로 돌리며, post-merge 워크플로의 배선은 `tests/unit/test_post_merge_workflow.py`가 잠근다.

```
tests/
├── conftest.py       # 공통 fixture
├── fixtures/         # 공용 테스트 픽스처
├── unit/             # 단위 테스트 (pytest + pytest-asyncio)
│   ├── cli/          # CLI 커맨드 단위 테스트
│   ├── contracts/    # 계약/레지스트리 테스트
│   ├── feed/         # 실시간 피드 테스트
│   ├── ipc/          # IPC 서버/핸들러 테스트
│   ├── specs/        # 스펙 기반 테스트
│   ├── strategy/     # 전략 테스트
│   └── test_*.py     # 모듈별 평면 단위 테스트
├── integration/      # 통합 테스트 (EventBus 연동 흐름)
└── e2e/              # 데몬 하위 프로세스 시나리오
```

> 생성 문서 [`docs/architecture/generated/project-structure.md`](../architecture/generated/project-structure.md)의
> `tests/` 절은 디렉터리까지만 싣는다. 파일 단위 최신 목록은 `git ls-files tests/`로 본다 —
> 개별 파일명을 문서에 고정하면 드리프트하므로 나열하지 않는다.
> 재생성: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_project_structure.py`.

## 3. 테스트 유형별 가이드

### 3.1 단위 테스트

- 모듈 하나의 로직을 격리하여 테스트
- 외부 의존성(DB, API, 파일)은 mock/fixture로 대체한다. loopback과 유닉스 소켓 밖의 연결과 이름 풀이, `pip`의 `install`과 `download`와 `wheel`은 `tests/conftest.py`의 격리 장치가 막고, 예외가 삼켜져도 그 테스트를 실패시킨다. 끄는 표시는 없다
- 각 모듈 구현 시 함께 작성

```python
# tests/unit/test_eventbus.py 예시
import pytest
from ante.eventbus import EventBus
from ante.eventbus.events import ConfigChangedEvent

@pytest.mark.asyncio
async def test_publish_subscribe():
    bus = EventBus()
    received = []

    async def handler(event):
        received.append(event)

    # EventBus는 이벤트 타입 클래스로 구독한다 (문자열 토픽/이벤트 enum 아님).
    bus.subscribe(ConfigChangedEvent, handler)
    await bus.publish(ConfigChangedEvent(category="risk", key="max_position"))

    assert len(received) == 1
```

### 3.2 통합 테스트

- 복수 모듈이 EventBus를 통해 협력하는 흐름 검증
- 실제 SQLite(임시 DB) 사용, 외부 API는 mock(3.1의 장치가 `tests/` 전부에 선다). 새로 띄운 하위 프로세스의 안은 보지 않으므로, 밖에 닿을 수 있는 명령을 띄우는 시나리오는 자기 가드가 있는 e2e 하네스로 쓴다

```python
# tests/integration/ 통합 흐름 예시
@pytest.mark.asyncio
async def test_order_request_to_fill():
    """주문 요청 → 룰 검증 → 자금 확인 → 체결까지의 전체 흐름"""
    # EventBus + RuleEngine + Treasury + BrokerAdapter(mock) 연동
    ...
```

### 3.3 백테스트 테스트

- subprocess 격리 실행 검증
- 작은 샘플 Parquet 데이터로 테스트

### 3.4 CLI dependency-isolation smoke test

- `tests/unit/test_cli_dependency_isolation.py`는 `ante.cli.commands.*` import 시
  `pandas`, `pandas_ta`, `numba`, `numpy`, `polars`, `sklearn`, `talib` 같은
  분석/수치 heavy 의존성이 eager-load되지 않는지 검증한다.
- 같은 pytest 프로세스에서 `sys.modules` 캐시 영향을 받지 않도록 **fresh
  interpreter subprocess**를 띄워 격리된 환경에서 import한다.
- 회귀 차단 시나리오:
  - CLI dispatch 경로(예: `ante.cli.commands.strategy`)에 `import pandas`를
    추가하면 smoke test가 실패한다.
  - `ante.strategy.__init__` 같은 transitive import 체인에 heavy 모듈이
    top-level로 들어와도 실패한다.
- 새 CLI 명령 모듈을 추가했다면 `CLI_COMMAND_MODULES` 튜플에 모듈명을 추가한다.
- 헬퍼 `_run_isolated_import`는 메타-테스트
  `test_isolation_helper_detects_planted_heavy_import`로 자체 회귀를 검증한다.

### 3.5 Test isolation invariants

- 같은 pytest 프로세스 안에서 `del sys.modules[...]`를 **호출하지 않는다**.
  module re-import는 closure-bound reference (예: Click callback의
  `__globals__`)와 `sys.modules` 사이 inconsistency를 만들어, 같은 worker의
  다른 test가 `patch("ante.cli.commands.member._create_service", ...)` 등
  module-level attribute를 mock할 때 wrong module instance를 target하게
  된다. 그러면 real factory가 실행되어 결정적 fail로 이어진다 (#1909).
- import side-effect 자체를 검증해야 한다면 별도 Python subprocess
  (`subprocess.run([sys.executable, "-c", ...], env={..., "PYTHONPATH": ...})`)
  에서 실행한다. 본 패턴 예시는 §3.4의
  `tests/unit/test_cli_dependency_isolation.py`와 `#1909` fix 후의
  `tests/unit/contracts/test_cli_registry_shell.py::
  test_cli_registry_import_does_not_load_cli_main`를 참고한다.
- module-level monkey-patch (autouse fixture 외)는 금지. 필요 시 pytest
  fixture로 감싸 시점·범위를 명시한다.
- `mock.patch(...).start()` 호출은 반드시 동일 scope의 `stop()` 또는
  `addCleanup` / `with` context로 동반한다. `tests/conftest.py`의
  `mock.patch.stopall()` autouse cleanup은 안전망일 뿐 idiomatic 패턴이
  아니다 — start/stop은 test 본문에서 짝을 맞춰 작성한다.

## 4. Fixture 전략

```python
# tests/conftest.py
import pytest
import tempfile

@pytest.fixture
def config(tmp_path):
    """임시 설정 파일 기반 Config 인스턴스"""
    ...

@pytest.fixture
def eventbus():
    """EventBus 인스턴스"""
    ...

@pytest.fixture
def db_path(tmp_path):
    """임시 SQLite DB 경로"""
    return tmp_path / "test.db"
```

## 5. 커버리지 기준

| 대상 | 기준 |
|------|------|
| 신규 코드 | 80% 이상 |
| 핵심 로직 (주문, 자금, 룰) | 90% 이상 |
| 전체 프로젝트 | 80% 이상(CI `--fail-under=80`, 단위 테스트 합산) |

- 단순 데이터 클래스, 설정 로딩 등은 커버리지에서 제외 가능

## 6. 테스트 실행 명령

```bash
# 현재 worktree import sanity check
PYTHONPATH=$PWD/src .venv/bin/python scripts/check_import_path.py

# 단위 테스트만
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/unit/ -v

# 통합 테스트와 e2e 시나리오(데몬을 하위 프로세스로 띄운다)
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/integration/ -v
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/e2e/ -v

# 전체 + 커버리지
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/ -v --cov=src/ante --cov-report=term-missing

# 특정 모듈만, 특정 테스트만
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/unit/test_eventbus.py -v
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/unit/test_eventbus.py::test_publish_subscribe -v
```

CI는 단위 테스트를 `test-shard`에서, e2e를 `e2e-shard`(편집 설치)와 `wheel-e2e`(설치한 휠)에서 파일 단위의 조각으로 나눠 돌린다. 조각의 수는 `.github/workflows/ci.yml`의 matrix가 정하고, 나누는 기준은 `tests/shard_durations.json`의 파일별 소요 시간이다.
e2e의 조각 하나가 6분을 넘으면 CI run의 산출물로 e2e의 행을 갱신한다.

```bash
gh run download <run-id> -p 'e2e-shard-*' -D <새-디렉터리>
PYTHONPATH=$PWD/src .venv/bin/python scripts/update_test_shard_durations.py <새-디렉터리> --suite e2e
```

단위든 e2e든 조각 시간의 갱신에는 성공한 실행의 산출물만 쓴다. 실패한 단위 조각도 산출물을 올리는데, 그 목록과 시간에는 돌기 시작한 테스트만 있다(단계의 제한으로 끊기면 없을 수 있다).

### 6.1 테스트의 시간 제한

테스트 하나(준비와 본문과 정리의 합)의 시간 제한은 600초다. 정의는 `pyproject.toml`의 `[tool.pytest.ini_options]` 한 곳(`faulthandler_timeout`, `faulthandler_exit_on_timeout`)이고, 단위 조각과 통합과 e2e와 로컬의 실행이 모두 그 값을 읽는다. 넘으면 pytest가 모든 스레드의 스택을 표준 오류에 남기고 그 프로세스를 끝낸다. 멈춘 테스트의 이름은 병렬 실행에서는 `crashed while running`의 줄에, 병렬이 아닌 실행에서는 `-v`의 마지막 줄에 있다. 한계는 다음과 같다.

- 비동기 테스트의 스택은 이벤트 루프의 대기까지만 보이고 멈춘 코루틴의 줄은 없다. 테스트의 이름은 남는다.
- 이미 실패한 테스트의 정리 단계에는 제한이 걸리지 않는다. 같은 프로세스에서 안쪽 pytest를 돌린 뒤의 구간에는 걸리지 않을 수 있다(안쪽에 실패한 테스트가 있거나 안쪽이 자기 시간 제한을 가질 때 풀린다). 그런 멈춤은 CI에서는 단계의 제한이 끊고 이름이 남지 않는다.
- 테스트 밖의 멈춤(수집, 세션의 끝)에는 이 제한이 걸리지 않는다. 장치는 테스트 하나의 실행(준비와 본문과 정리)만 감싼다. 그런 멈춤은 단계의 제한이 끊고 이름이 남지 않는다.
- 로컬에도 같은 값이 걸린다. 디버거나 느린 속성 프로필로 오래 돌릴 때는 `-o faulthandler_timeout=0`으로 끈다.
- e2e와 휠 e2e는 예외다. 단계의 제한(10분)이 이 값과 같아 먼저 올 수 있다. 본문의 멈춤은 e2e의 자체 제한(180초)이 먼저 끊고, 준비나 정리에서 멈추면 단계의 제한이 끊어 이름과 스택이 남지 않을 수 있다.
- 단위 조각의 단계의 제한(33분)은 가장 긴 조각의 실측(20분)에 600초를 더한 값보다 길게 잡은 것이다. 느린 러너에서는 단계의 제한이 먼저 올 수 있다.

### 6.2 테스트의 조건 대기

테스트가 조건이 설 때까지 기다릴 때는 공용 도우미 `tests/unit/_async_test_utils.py`의 `until`을 쓴다. `while not 조건: await asyncio.sleep(0)`처럼 헛도는 대기를 새로 쓰지 않는다.

- 까닭: 이벤트 루프의 스레드가 0초의 쉼으로 헛돌면 같은 프로세스의 DB 스레드가 GIL을 얻지 못해 굶을 수 있다. 2026-12-27에 CI에서 헛도는 대기를 쓰던 테스트 하나가 5초에서 10초이던 것이 554초까지 느려졌고, 이것이 유력한 원인이다.
- `until`은 조건이 서지 않았으면 1밀리초를 실제로 쉰다. 테스트가 `asyncio.sleep`을 가짜로 바꿔도 그렇다. 기한을 넘기면 무엇을 기다렸는지 적고 실패한다.
- 정해진 횟수만 차례를 넘기는 `for`의 `sleep(0)`은 조건 대기가 아니다.
- `tests/unit/contracts/test_no_spinning_waits.py`가 본문의 await가 모두 0초의 쉼인 `while`을 막는다. 차례의 수에 기대는 자리는 그 파일의 예외 표에 까닭과 함께 적는다.

## 7. 배포 이미지 시뮬레이션 테스트

기존 repo-local QA 체계는 1.0 테스트 계약에서 제외한다.
저장소는 더 이상 QA 전용 Docker image, QA compose, TC 파일, QA seed script를
제공하지 않는다.

배포 이미지 기반 시뮬레이션 검증은 별도 테스트 전용 프로그램에서 정의한다.
그 프로그램은 외부에서 제공된 Ante Docker image를 입력으로 받아 public API,
CLI, process lifecycle, health endpoint를 검증해야 하며, repo 내부 DB 직접
시딩이나 QA 전용 entrypoint에 의존하지 않는다.

## 8. 에이전트의 테스트 작성 규칙

### 8.1 단위/통합 테스트 (`@backend-dev`)

- 모듈 구현 PR에 해당 모듈의 단위 테스트를 반드시 포함
- 테스트 없는 코드는 내부 `/code-review` 브랜치 리뷰에서 blocking failure로 판정한다
- 테스트 실패 시 구현 코드를 수정하여 통과시킨 후 PR 업데이트
