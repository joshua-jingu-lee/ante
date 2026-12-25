# Member 모듈 세부 설계 - 설계 결정

> 인덱스: [README.md](README.md)

# 설계 결정

### Member 타입과 역할

| 타입 | 역할 | 설명 |
|------|------|------|
| `human` | `master` | 시스템 소유자 (대표). 최고 권한. 시스템에 1명만 존재 |
| `human` | `admin` | 관리자. 향후 파트너/운영자 추가 시 사용 (초기에는 미사용) |
| `agent` | `default` | AI 에이전트. 할당된 scope 내에서 활동 |

**불변식 (Invariant):**

1. `role="master"`는 `type="human"`인 멤버에게만 허용된다. 코드에서 검증한다 — 최초 master 생성(`bootstrap_master`)은 타입을 `human`으로 고정하고, 멤버 등록(`register`)은 `agent` 타입의 `master`·`admin` 역할을 거부하며 `master` 역할의 등록은 타입과 무관하게 거부한다. `members` 테이블에는 타입·역할의 CHECK 제약이 없다.
2. master는 시스템에 정확히 1명이다. 추가 생성·양도·삭제 불가.
3. master 역할로의 변경 API는 존재하지 않는다 (코드에 아예 없음).
4. `ante_hk_` 토큰은 `type="human"` 멤버에만 발급·매칭된다.
5. `ante_ak_` 토큰은 `type="agent"` 멤버에만 발급·매칭된다.

### 조직 (org)

멤버는 `org` 필드로 논리적 소속을 표현한다. 초기에는 단순 문자열로 관리하며, 별도 테이블은 두지 않는다.

```
org 예시:
├── default          → 기본 소속 (초기 멤버)
├── strategy-lab     → 전략 리서치 에이전트
├── risk             → 리스크 감시 에이전트
├── treasury         → 자금 관리 에이전트
└── operations       → 봇 운영 에이전트
```

향후 org별 권한 정책이 필요해지면 별도 `organizations` 테이블을 추가한다.

### 인증 체계

**타입별 인증 분리:**

human과 agent의 인증 경로를 물리적으로 분리하여, 한쪽의 인증 수단이 탈취되더라도 다른 쪽으로의 권한 상승을 차단한다.

```
접근 경로              인증 방식                   토큰 접두어
────────────────────────────────────────────────────────────
CLI (human)        → ANTE_MEMBER_TOKEN 환경변수    ante_hk_
CLI (agent)        → ANTE_MEMBER_TOKEN 환경변수    ante_ak_
```

**토큰 접두어에 의한 타입 강제:**

```python
def authenticate(token: str) -> Member:
    if token.startswith("ante_hk_"):
        member = lookup_by_token_hash(token)
        if member.type != "human":
            raise AuthError("human key로 agent 멤버 인증 불가")
    elif token.startswith("ante_ak_"):
        member = lookup_by_token_hash(token)
        if member.type != "agent":
            raise AuthError("agent key로 human 멤버 인증 불가")
    else:
        raise AuthError("유효하지 않은 토큰 형식")
    return member
```

agent가 서버 파일 시스템에 접근할 수 있더라도:
- DB에는 토큰 해시만 저장되므로 human 토큰 원문을 복원할 수 없다.
- 자신의 `ante_ak_` 토큰으로는 master 권한이 필요한 작업을 실행할 수 없다.

### Authorization SSOT

Member 모듈은 Ante의 principal, credential type, scope vocabulary, permission
판정 규칙의 SSOT다. 다른 인터페이스 문서는 인증 전달 방식과 적용 지점만 설명하고,
scope 문자열의 의미와 판정 규칙은 이 문서를 따른다.

| 영역 | SSOT 책임 |
|------|-----------|
| Member | `human`/`agent`/`master` 모델, 토큰 접두어, scope vocabulary, human bypass, agent scope 제한 |
| CLI | `ANTE_MEMBER_TOKEN`을 canonical instance DB에서 검증. **default-deny group factory가 1차 차단(인증)**, `@require_scope` decorator는 command별 required scope 검증 책임. 공개 명령은 `_AUTH_EXEMPT_COMMAND_PATHS` allowlist(SSOT: [cli/03-commands.md](../cli/03-commands.md))로 명시. |
| IPC | 별도 인증/권한 모델을 두지 않음. CLI에서 검증된 `actor`와 command payload를 서버 런타임 실행 경로로 전달 |

> default-deny 정책 결정의 SSOT는 [D-015](../../decisions/D-015-default-deny-auth-gate.md)다.
> middleware/factory는 scope를 검사하지 않으며 dependency/decorator는 인증된 principal을
> 전제로 한다.

필요 scope의 연결표는 각 표면의 계약 문서에 둘 수 있다. CLI의 연결표는
`guide/cli.md`의 scope 열이다. 단, `bot:admin`이나
`backtest:run` 같은 scope 문자열의 의미와 human/agent 판정 규칙은 Member 문서가
소유한다.

### 비밀번호 복구 — Recovery Key

human 멤버의 패스워드 분실 시 **외부 인프라(이메일, SMS) 없이** 자체 복구할 수 있는 메커니즘.

**생성 시점**: `ante init` 실행 시 master 계정과 함께 1회 생성 (재설계 2026-04: 기존 `ante member bootstrap`은 `ante init`으로 통합됨)

```
$ ante init --member-id owner --name "홈트레이더"

── Master 계정 생성 완료 ──────────────────────
  Member ID   : owner
  이름        : 홈트레이더
  이모지      : 🦊

  패스워드     : gX7mKq2nPvR8sT4uWxYzA3bF
  토큰         : ante_hk_8k2m9p4q...
  Recovery Key : ANTE-RK-7F3X-9K2M-P4QW-8J5N-R6TV-2Y1H

  ⚠ 위 3개 값은 이 화면에만 표시됩니다. 안전한 곳에 보관하세요.
```

**설계:**

| 항목 | 설명 |
|------|------|
| 저장 | PBKDF2-SHA256 해시로 DB 저장. 원문은 시스템 내 어디에도 남기지 않음 |
| 용도 | `ante member reset-password --recovery-key ANTE-RK-...` |
| 재발급 | 현재 패스워드 입력 시에만 가능 (기존 키 폐기 + 신규 발급) |
| agent 방어 | 원문이 시스템에 없으므로 agent가 탈취 불가. `ante init`은 최초 1회만 실행 가능 |

**복구 흐름:**

```
1. 사용자가 서버 CLI에서 실행 (새 패스워드는 환경변수 또는 파일로 전달):
   $ export ANTE_NEW_PASSWORD='새-패스워드-원문'
   $ ante member reset-password \
       --recovery-key ANTE-RK-7F3X-... \
       --new-password-env ANTE_NEW_PASSWORD

2. 시스템이 recovery key 해시를 검증

3. 사용자가 --new-password-env 또는 --new-password-file로 새 패스워드를 전달
   (stdin prompt 없음. 누락 시 CLI_MISSING_REQUIRED_INPUT으로 실패)

4. 패스워드 갱신 + 텔레그램 알림: "master 패스워드가 변경되었습니다"

5. 기존 토큰 무효화

6. 새 패스워드로 `ante member recover-token`을 실행해 새 토큰을 받는다
```

입력 계약 SSOT는 [cli/02-design-decisions.md — 비대화형 입력 계약](../cli/02-design-decisions.md#비대화형-입력-계약-cli-non-interactive-input-contract)을 따른다.

**재발급 흐름:**

```
# 사용자가 --password-env 또는 --password-file로 현재 패스워드를 전달 (stdin prompt 없음)
$ export ANTE_PASSWORD='현재-패스워드-원문'
$ ante member regenerate-recovery-key --password-env ANTE_PASSWORD
⚠️  기존 복구 키가 폐기되었습니다.

새 복구 키:
  ANTE-RK-2M8P-Q5WN-K7JR-4F9X-L3HV-6Y0T

  안전한 곳에 보관하세요. 이 키는 다시 표시되지 않습니다.
```

### 권한 범위 (Scope)

agent 멤버에게는 토큰 발급 시 scope를 지정하여 접근 범위를 제한한다.
master(human)는 scope 제한 없이 모든 작업을 수행할 수 있다. scope는 오직 agent 멤버를 제한하기 위한 장치다.

**권한 수준:**

| 수준 | 의미 | 예시 |
|------|------|------|
| `read` | 조회만 가능 | 목록 보기, 상세 보기, 상태 확인 |
| `write` | 데이터 생성/수정 | 전략 등록, 설정 변경, 결재 요청 |
| `admin` | 시스템 제어/위험 작업 | 봇 시그널키 발급, 룰 활성화/비활성화 |
| `run` | 실행성 작업 | 백테스트 실행 |

**도메인별 scope**: scope의 목록은 `src/ante/member/scopes.py`의 `SCOPE_VOCABULARY`다.
명령마다 요구하는 scope는 생성 문서 `guide/cli.md`의 scope 열에 있고, 옵션에 따라 더
요구하는 권한은 `src/ante/contracts/cli_registry.py`의 계약의 `option_scopes`에 있다.
수준의 뜻은 위 권한 수준의 표를 따른다. 어휘 가운데 `member:admin`(아래 reserved 정책)과
`notification:read`는 요구하는 명령이 없다. `notification:read`는 예약이 아니라 그 scope를
쓰는 명령이 아직 없을 뿐이다.

> `signal` 도메인은 봇별 signal key(`sk_`) 인증으로 동작하며, member scope 체계 밖이다.

**Scope vocabulary 코드 SSOT**: `MemberService.register` / `update_scopes`
(defense-in-depth)와 CLI 입력은 scope를 이 어휘로 검증하며, 등록되지 않은 scope 문자열은
입력 시점에 거부된다. CLI 계약 레지스트리의 scope와 `guide/agent.md`의 scope 표가
어휘와 어긋나지 않는지는 테스트가 검사한다.

**`member:admin` scope의 reserved 정책 (1.0)**: `member:admin` scope는
vocabulary에 정의되어 있으나 1.0 계약에서는 **reserved (현재 미사용)**다.
agent에게 위임하지 않으며, 향후 agent 위임 정책(target 제한, self-escalation
금지, token rotation 제한, master/human 보호 규칙)을 별도 이슈에서 설계한 뒤
활성화한다. vocabulary 자체는 후속 활성화 시 호환을 위해 유지한다.

**Member admin mutation 권한 모델 (1.0 — master-only)**: member admin
mutation(`register`, `suspend`, `reactivate`, `revoke`, `rotate-token`,
`update_scopes`)은 1.0 계약에서 **master-only**다. 모든 호출
경로(CLI, IPC)에서 service layer `MemberService._assert_master`가
master 외 호출자를 `PermissionError`로 거부하며, 표면 계약(CLI command)도
이 invariant에 정합한다. `member:admin`
agent token으로의 접근은 1.0에서 허용되지 않는다.

### Member command runtime boundary

`member list/info`는 오프라인 조회가 가능하다. 등록, 정지, 재활성화, 폐기,
토큰 재발급, 패스워드 변경/리셋, recovery key 재발급, scope 변경은 인증 상태를 바꾸는
mutation이므로 서버 실행 중 IPC를 통해 서버 프로세스에서 처리한다.

근거:

- 토큰/패스워드/recovery key 변경은 감사 로그와 security notification을 동반한다.
- 향후 member cache나 권한 cache가 생겨도 CLI 직접 DB 수정이 런타임 상태와 어긋나지
  않도록 단일 실행 경로를 유지한다.

서버 정지 상태에서는 bootstrap, recovery, 비상 revoke 같은 운영 복구를 위해 CLI가
MemberService를 직접 생성하는 maintenance fallback을 허용한다.

**scope 검증 predicate:**

```python
def require_scope(member: Member, required: str) -> bool:
    if member.type == "human":
        return True
    return required in member.scopes
```

human 멤버는 scope 검증을 무조건 통과한다. agent 멤버만 등록된 scope 목록에 대해
검증된다. CLI는 `@require_scope(...)` 데코레이터로 같은 predicate를 적용한다.

**agent 등록 시 scope 조합 예시:**

```
# 전략 리서치 전용 agent — 전략 개발과 백테스트만 가능
scopes: strategy:read, strategy:write, data:read, backtest:run, report:write

# 모니터링 전용 agent — 모든 것을 볼 수 있지만 변경 불가
scopes: bot:read, trade:read, treasury:read, system:read, audit:read

# 운영 agent — 봇 관리와 결재까지 가능
scopes: bot:read, bot:admin, approval:read, approval:write, config:read
```

### 시스템 초기화 흐름

```
$ ante init --member-id owner --name "홈트레이더"
  1. config_dir 생성 + system.toml / secrets.env / db / data / run / logs 골격 생성 (없는 것만 만든다 — CLI 스펙 ante init 절 참조)
  2. members 테이블 생성 (없으면)
  3. master 멤버 생성 (type=human, role=master, org=default)
  4. 패스워드 자동 생성 + 화면 출력 (원문은 저장하지 않음)
  5. Recovery Key 생성 + 화면 출력 (원문은 저장하지 않음)
  6. master 토큰(ante_hk_*) 발급 + 화면 출력
  7. default test account 생성
```

**멱등성 (I4 — 파일 + master 레코드 + test account 기반 재진입)**:

`ante init`은 다음 **5가지 상태가 모두 존재할 때**에만 거부한다:

1. `system.toml`
2. `secrets.env`
3. `db/ante.db`
4. master row (`members` 테이블에 `role="master"` 행이 존재)
5. test account row (`accounts` 테이블에 기본 test 계좌가 `active` 상태로 존재)

위 5가지 중 일부만 존재하는 경우에는 **누락된 것만** 생성하는 재진입 모드로 동작한다:

- 파일(1~3)이 누락 → 누락된 파일만 재생성
- `data/`, `run/`, `logs/` 디렉토리가 누락 → 이 재진입 모드의 실행에서 없는 디렉토리를 만든다 (디렉토리 누락은 위 5가지에 들지 않아 거부를 풀지 않는다 — [CLI 스펙 `ante init` 절](../cli/03-commands.md#ante-init--시스템-초기-설정) 참조)
- master row가 없으면 → master bootstrap 실행 (패스워드 / 토큰 / Recovery Key를 화면에 1회 출력)
- test account row가 없으면 → test account 생성
- test account가 `suspended` 또는 `deleted` 상태로 존재 → 명확한 에러 메시지로 중단 (사용자가 수동으로 정리)

이 5-state 재진입 규칙은 부분 초기화가 실패한 뒤 재실행해도 안전하게 완료되도록 보장한다.

### bootstrap 시 토큰 동시 발급

`MemberService.bootstrap_master()` 완료 시 master 토큰(`ante_hk_*`)을 함께 생성하여 반환한다.
이는 CLI 첫 사용 흐름에서 **순환 의존을 방지**하기 위한 설계다.

**배경**: `ante system start` 등 대부분의 명령은 `ANTE_MEMBER_TOKEN` 환경변수가 필요하다.
그러나 토큰을 발급받으려면 기존 인증 수단이 필요하고, 시스템 시작 이전에는 런타임 인증 경로를 사용할 수 없다.
`ante init`에서 토큰을 함께 발급하면 CLI만으로 전체 초기 설정을 완료할 수 있다.

**출력 예시**:

```
$ ante init --member-id owner --name "홈트레이더"

── Master 계정 생성 완료 ──────────────────────
  Member ID   : owner
  이름        : 홈트레이더
  이모지      : 🦊

  패스워드     : gX7mKq2nPvR8sT4uWxYzA3bF
  토큰         : ante_hk_8k2m9p4q...
  Recovery Key : ANTE-RK-7F3X-9K2M-P4QW-8J5N-R6TV-2Y1H

  ⚠ 위 3개 값은 이 화면에만 표시됩니다. 안전한 곳에 보관하세요.

── 완료 ────────────────────────────────────────
  설정 디렉토리: ~/.config/ante/
  Member ID   : owner
  테스트 계좌 : test (TEST)

  위에 출력된 토큰을 환경변수로 등록하세요:
    export ANTE_MEMBER_TOKEN=<위 토큰>

  이제 시스템을 시작할 수 있습니다:
    ante system start
```

**보안 고려**:
- 토큰과 recovery key 모두 **1회만 표시**된다. 시스템 내에는 해시만 저장.
- 토큰 TTL은 기본 90일.
- 토큰을 분실했거나 토큰이 만료되면 master의 토큰은 `ante member recover-token`으로 다시 받고, 다른 멤버의 토큰은 master가 `ante member rotate-token`으로 재발급한다.

### 이모지 시스템

각 멤버는 고유한 아바타 이모지를 가질 수 있다. CLI 출력 등에서 멤버를 시각적으로 빠르게 식별하는 용도로 사용한다.

**동물 이모지 풀 (ANIMAL_EMOJI_POOL):**

- 35종의 동물 이모지로 구성된 기본 풀을 제공한다.
- 멤버 등록 시 이모지를 지정하지 않으면 풀에서 미사용 이모지를 랜덤으로 자동 배정한다.
- 풀이 모두 소진된 경우 에러 없이 빈 문자열(`""`)로 설정한다.

**검증 규칙:**

- 단일 이모지(grapheme cluster)만 허용한다. 2개 이상의 이모지나 일반 텍스트는 거부한다.
- 멤버 간 이모지 중복은 불가하다. 단, 빈 문자열(`""`)은 중복을 허용한다.
- 알려진 한계: 이모지의 중복 검사와 자동 배정은 저장된 이모지를 읽은 뒤 따로 쓰고 DB에 이모지의 유일 제약이 없다. 그래서 같은 순간 겹친 멤버 생성이나 이모지 변경이 같은 이모지의 멤버를 둘 남길 수 있다. 이모지는 표시용이며 권한과 인증의 판정에 쓰이지 않는다.
- `update_emoji()` 메서드로 등록 이후에도 변경할 수 있다.
