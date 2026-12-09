# Strategy 모듈 세부 설계 - 설계 결정 - Strategy Registry

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# Strategy Registry

구현: `src/ante/strategy/registry.py` 참조

검증 완료된 전략 목록을 SQLite에 영속화하여 관리한다. 전략 상태는 다음과 같이 전이된다:

```
REGISTERED ──결재 승인──▷ ADOPTED ──폐기──▷ ARCHIVED
     └──────────────────폐기──────────────▷ ARCHIVED
```

- `REGISTERED`: 검증 통과, 등록됨 (결재 대기). 직접 경로(`bot create`·`bot update --strategy`)로 가상 계좌의 봇에만 배정할 수 있다
- `ADOPTED`: 결재 승인, 모든 계좌의 봇에 배정 가능
- `ARCHIVED`: 보관 (더 이상 사용하지 않음). 어느 계좌의 봇에도 새로 배정할 수 없다

> **채택은 결재로만**: `ADOPTED`로의 전이는 `strategy_adopt` 결재의 실행(`StrategyRegistry.adopt_via_approval`)만 한다. 상태 변경 함수 `update_status`는 목표가 `ADOPTED`면 대표 계정의 요청도 `STRATEGY_INVALID_STATUS_TRANSITION`으로 거부한다(전략이 없으면 `STRATEGY_NOT_FOUND`가 먼저) — CLI·IPC `strategy set-status`가 이 함수를 쓴다. 채택이 아닌 목표라도 전이표가 허용하지 않는 전이는 두 경로 모두 같은 `STRATEGY_INVALID_STATUS_TRANSITION`으로 거부한다. `ARCHIVED`로의 전이는 상태 변경과 `strategy_retire` 결재가 둘 다 한다. 같은 전략의 전이가 겹쳐도 결과는 어느 한 순서로 차례로 부른 것과 같다 — 읽은 상태를 조건으로 쓰고, 진 쪽은 바뀐 상태로 전이표를 다시 판정한다.
>
> **봇 배정 규칙**: 봇에 전략을 새로 묶는 시점의 규칙은 경로마다 다르다. 직접 경로(`bot create`·`bot update --strategy`)는 실전 계좌면 `ADOPTED`만, 가상 계좌면 `REGISTERED`·`ADOPTED`를 받고, `ARCHIVED`는 어느 계좌에서도 `STRATEGY_NOT_ADOPTED`로 거부한다. 결재 경로(`bot_create`·`bot_assign_strategy`·`bot_change_strategy`)는 계좌와 무관하게 `ADOPTED`만 받는다 — 결재 쪽의 채택 검증이 먼저 거부한다([결재 서비스](../approval/08-approval-service.md)). 서버 기동의 복원은 이미 묶인 전략을 다시 검사하지 않는다 — [Bot 설계 결정](../bot/03-design-decisions.md) 참조.

> **봇과 전략의 분리**: 봇은 전략을 배정받을 때 전략 파일을 복제(snapshot)하여 독립 관리한다. 따라서 봇의 실행·중지가 전략 상태에 영향을 주지 않으며, 전략이 ARCHIVED되어도 운영 중인 봇에는 영향이 없다.

> **버전 업그레이드 정책**: 동일 name의 새 version 등록 시 이전 version의 상태를 자동 변경하지 않는다. 상태 전환은 사용자가 명시적으로 수행한다(채택은 결재, 보관은 상태 변경 또는 결재).

**SQLite 스키마**:

테이블 정의: [`strategies`](../../architecture/generated/db-schema.md#strategies) (코드의 DDL에서 생성된다).

- `strategies.filepath`: 로드하는 파일 — 관리 사본의 절대 경로(아래 [관리 사본](#관리-사본))
- `strategies.source_filepath`: 제출 때 받은 원본 경로. 이행 전의 행은 `''`
- `strategies.validation_warnings`: JSON array
- `strategies.rationale`: 투자 논거
- `strategies.risks`: 주요 리스크

#### StrategyStatus (StrEnum)

| 값 | 설명 |
|----|------|
| `REGISTERED` | 검증 통과, 등록됨 (결재 대기). 직접 경로로 가상 계좌의 봇에만 배정 가능 |
| `ADOPTED` | 결재 승인, 모든 계좌의 봇에 배정 가능 |
| `ARCHIVED` | 보관 (폐기). 봇에 새로 배정 불가 |

#### StrategyRecord 필드

| 필드 | 타입 | 기본값 | 설명 |
|------|------|--------|------|
| `strategy_id` | `str` | — | 고유 ID (`{name}_v{version}`) |
| `name` | `str` | — | 전략 이름 |
| `version` | `str` | — | 버전 |
| `filepath` | `str` | — | 로드하는 전략 파일 경로(관리 사본) |
| `status` | `StrategyStatus` | — | 상태 |
| `registered_at` | `datetime` | — | 등록 시각 |
| `description` | `str` | `""` | 설명 |
| `author_name` | `str` | `"agent"` | 작성자 표시 이름 |
| `author_id` | `str` | `"agent"` | 작성자 ID |
| `validation_warnings` | `list[str]` | `[]` | 검증 경고 목록 |
| `rationale` | `str` | `""` | 투자 논거. Agent가 전략 제출 시 작성 |
| `risks` | `str` | `""` | 주요 리스크. Agent가 전략 제출 시 작성 |
| `source_filepath` | `str` | `""` | 제출 때 받은 원본 경로. 이행 전의 행은 `""` |

**근거**:
- `strategy_id`는 `{name}_v{version}` 형식 — 동일 전략의 다른 버전 공존 가능
- SQLite 영속화로 시스템 재시작 후에도 등록 정보 유지
- 상태(status)로 전략 생명주기 관리: 등록 → 채택 → 보관

### 관리 사본

**등록된 전략의 내용은 바뀌지 않는다 — 바꾸려면 새 버전으로 제출한다.** 제출([03-11](03-11-registration-flow.md))은
원본을 한 번 읽은 바이트를 관리 사본으로 쓰고, 그 사본을 검증·로드 테스트한 뒤 `filepath`=사본,
`source_filepath`=원본 경로로 등록한다. 등록부의 경로로 로드하는 곳(봇 생성·결재 실행의 봇 생성·서버 기동의
복원·전략 배정/교체/봇 수정·봇 meta 조회·`strategy info`)은 모두 `filepath`를 읽으므로, 원본의 편집·삭제는
등록된 전략에 영향이 없다.

- 위치: `<DB 파일의 디렉터리>/strategy_store/<무작위 이름>/<원본 파일 이름>`. 디렉터리 이름은 사용자 입력(전략
  이름·버전)에서 만들지 않는다. `filepath`에는 해석한 절대 경로를 저장한다.
- 사본은 DB 디렉터리와 함께 옮긴다 — DB 파일만 다른 곳으로 옮기면 `filepath`가 옛 위치를 가리킨다.
- 출력: `strategy submit`·`strategy info`의 `filepath` 키는 `source_filepath`를 내고, 그 값이 비어 있으면
  `filepath`를 낸다(사본 경로를 출력에 새로 내지 않는다).
- 범위: 사본을 쓴 뒤의 무결성은 작업 흐름의 범위다. 서버와 같은 운영체제 사용자가 사본을 직접 고치는 것은
  막지 않는다. 프로세스가 죽어 남은 사본은 청소하지 않는다.

### 기존 등록의 이행

`source_filepath = ''`인 행(관리 사본 이전의 등록)은 서버 기동 때 등록부의 초기화 직후, 봇 복원보다 먼저
이행한다. 행마다 best-effort이고 서버 기동을 막지 않으며, 기동할 때마다 남은 행을 다시 시도한다. 이행은 전략
모듈을 실행하지 않는다(정적 검증만).

- 원본을 읽을 수 있으면 그 내용을 사본으로 쓰고 `filepath`←사본, `source_filepath`←옛 경로로 고정한다. 정적
  검증에 실패해도 고정하고, 그런 전략 ID의 목록을 경고로 남긴다 — 지금의 원본은 재시작이 로드하던 내용과 같으므로
  돌던 봇이 이행 뒤에도 같은 내용으로 뜬다. 등록 당시의 내용은 알 수 없으므로 되살리지 않는다: 같은 원본을
  가리키는 행이 여럿이면 모두 지금의 내용으로 고정한다.
- 원본이 없거나 읽을 수 없으면 행을 그대로 두고 경고를 남긴다. 그 행은 원본 경로를 그대로 가리킨다.
- 상대 경로의 옛 `filepath`는 서버의 작업 디렉터리 기준으로 읽는다(이행 전의 로드와 같은 해석).
- 되돌림: 옛 경로는 `source_filepath`에 남는다. 이전 판은 `filepath`(사본의 절대 경로)를 그대로 로드한다.
