# Strategy 모듈 세부 설계 - 설계 결정 - StrategySnapshot — 전략 파일 스냅샷 관리

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# StrategySnapshot — 전략 파일 스냅샷 관리

구현: `src/ante/strategy/snapshot.py` 참조

전략을 봇에 묶을 때(생성·배정·교체) 등록부의 `filepath`가 가리키는 파일(관리 사본 — [03-10](03-10-strategy-registry.md#관리-사본))을 `strategies/.running/{bot_id}/`에 복사하여, 실행 중 코드를 보호한다. 봇은 시작할 때 그 파일을 다시 읽지 않는다. 제출한 원본 파일의 편집은 등록된 전략에 영향이 없다 — 바꾸려면 새 버전으로 제출한다.

| 메서드 | 파라미터 | 반환값 | 설명 |
|--------|---------|--------|------|
| `create` | `bot_id: str, source_path: Path` | `Path` | 스냅샷 생성, 복사된 경로 반환 |
| `cleanup` | `bot_id: str` | `None` | 봇의 스냅샷 삭제 |
| `cleanup_all` | — | `int` | 잔존 스냅샷 전체 정리 (시스템 시작 시), 삭제에 성공한 수 반환 |
| `get_snapshot_path` | `bot_id: str` | `Path \| None` | 스냅샷 경로 조회, 없으면 None |

**설계 근거**:
- Agent가 전략을 수정 중일 때 봇이 영향 받지 않도록 방어 — 스냅샷은 실행 중 봇을, 관리 사본은 다음 생성·복원·교체를 지킨다
- 봇 종료 시 자동 정리, 시스템 시작 시 잔존 스냅샷 일괄 정리
- 정리는 best-effort — 봇 디렉터리의 검사·삭제에서 난 운영체제 오류는 경로·원인을 경고로 남기고 진행한다(봇 삭제·서버 기동을 멈추지 않는다). `cleanup_all`은 디렉터리마다 따로 정리한다.
- 경로 방어(#3270) — 봇 ID로 만든 경로가 `.running/` 바로 아래가 아니면(봇 ID가 빈 값·`.`·`..`이거나 경로 구분자를 포함) 쓰지도 지우지도 않는다: `create`는 `ValueError`(복원은 그 봇만 건너뛴다), `cleanup`은 경고를 남기고 지우지 않은 채 반환한다(봇 삭제는 계속 진행), `get_snapshot_path`는 `None`. 판정은 문자열로 하며 링크를 해석하지 않는다. 다음 생성·복원·전략 교체는 등록부의 `filepath`가 가리키는 파일을 그 봇의 스냅샷 디렉터리에 다시 복사하고, 로더는 `create`가 돌려준 그 경로만 읽는다.
