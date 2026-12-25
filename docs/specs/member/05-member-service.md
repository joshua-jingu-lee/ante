# Member 모듈 세부 설계 - MemberService

> 인덱스: [README.md](README.md)

# MemberService

MemberService는 내부적으로 책임을 분리하여 `AuthService`(인증), `TokenManager`(토큰 라이프사이클), `RecoveryKeyManager`(패스워드/복구키)에 위임한다. 외부에서는 MemberService 단일 인터페이스로 접근한다.

생성자 인자: `src/ante/member/service.py`의 `MemberService.__init__`(시그니처와 설명은 소스의 독스트링이 정본이다).

공개 메서드: `src/ante/member/service.py`의 `MemberService`(시그니처와 설명은 소스의 독스트링이 정본이다).

### 런타임 경계

서버 실행 중 member 상태·토큰·패스워드·복구키 변경은 IPC를 통해 서버
프로세스의 MemberService에서 실행한다. CLI가 서버와 같은 `config_dir`을 쓰고 서버가
실행 중이면 직접 DB 수정 대신 IPC를 사용해야 한다.

서버 런타임 경로는 MemberService 호출 후 다음 후처리를 같은 프로세스에서 수행한다:

| 작업 | 필수 후처리 |
|------|-------------|
| `rotate_token` | 기존 토큰 해시 폐기. 새 토큰은 1회만 반환 |
| `recover_token` | 기존 토큰 해시 폐기 + 보안 알림 + 감사 로그. 새 토큰은 1회만 반환 |
| `reset_password`, `change_password` | 보안 알림 |
| `regenerate_recovery_key` | 기존 recovery key 폐기 + 보안 알림 |
| `register`, `update_emoji`, `update_scopes`, `reactivate` | 감사 로그와 member 이벤트 발행 |

서버 정지 상태에서는 recovery/maintenance 목적으로 CLI가 MemberService를 직접 생성할
수 있다. 이 경우에도 동일한 DB 불변식과 감사 기록을 남겨야 하며, 서버 재시작 후 새
인증 상태가 canonical DB에서 로드된다.

### 불변식 검증

모든 상태 변경 메서드는 다음 불변식을 사전 검증한다:

```python
def _assert_invariants(self, member: Member, action: str) -> None:
    # master는 정지·폐기·역할 변경 불가
    if member.role == "master" and action in ("suspend", "revoke", "change_role"):
        raise PermissionError("master는 정지·폐기·역할 변경할 수 없습니다")

    # agent 타입은 master/admin 역할 불가
    if member.type == "agent" and member.role in ("master", "admin"):
        raise PermissionError("agent 타입은 master 또는 admin 역할을 가질 수 없습니다")
```

### Member admin mutation 권한 모델 (1.0 — master-only)

권한 모델 SSOT는 [02-design-decisions.md — Member admin mutation 권한 모델](02-design-decisions.md#권한-범위-scope)이며, MemberService는 다음을 일관 보장한다.

- `register`, `suspend`, `reactivate`, `revoke`, `rotate_token`, `update_scopes`
  member admin mutation은 **master-only**다. service layer 진입 시점에 `_assert_master(actor)`가 호출자 principal을 검사하고, master가 아니면
  `PermissionError`를 발생시킨다. 매핑 책임은 표면(CLI/IPC)이 진다.
- `member:admin` scope는 vocabulary에 정의되어 있으나 1.0 계약에서는 **reserved
  (현재 미사용)**다. agent token에 `member:admin`이 부여되어 있어도 mutation은
  `_assert_master`에서 거부된다. agent 위임 정책이 마련되기 전까지 본 invariant는
  변경되지 않는다.
- `reset_password`와 `regenerate_recovery_key`는 인증 수단이 recovery key/현재
  패스워드 자체이므로 master 토큰을 요구하지 않는 공개 명령 allowlist 경로다
  ([cli/03-commands.md — 공개 명령 allowlist](../cli/03-commands.md#공개-명령-allowlist--인증-면제) 참조).
- `recover_token`도 공개 명령 allowlist 경로다. 활성인 master의 토큰만, 그 master의 현재
  패스워드로만 재발급한다. 확인한 패스워드가 쓰기 전에 바뀌면 토큰을 쓰지 않는다.
- `change_password`는 호출자 인자 없이 본인의 현재 패스워드를 확인하는 서비스
  메서드이고 `_assert_master`를 거치지 않는다. CLI·IPC 진입점이 없다 — 진입점을
  만들 때 권한 모델을 정한다.

> #1542 (결정 SSOT) 기준의 CLI 표면 가드 master-only 정렬은 #1543 완료
> (`require_master`가 `src/ante/cli/middleware.py`에 정의되고 member admin
> mutation CLI에 적용).
