# Member 모듈 세부 설계 - Member 모델

> 인덱스: [README.md](README.md)

# Member 모델

정의: `ante.member.models.Member` (코드가 정본이다).

- `member_id`: 고유 식별자 (예: "owner", "strategy-dev-01")
- `type`: "human" | "agent"
- `role`: "master" | "admin" | "default"
- `org`: 소속 조직 (예: "default", "strategy-lab")
- `name`: 표시 이름 (예: "대표", "전략 리서치 1호")
- `emoji`: 아바타 이모지 (단일 이모지, 멤버 간 고유)
- `status`: "active" | "suspended" | "revoked"
- `scopes`: 권한 범위 (예: ["strategy:write", "report:write"])
- `token_hash`: 토큰 해시 (SHA-256)
- `password_hash`: 패스워드 해시 (human만, PBKDF2-SHA256)
- `recovery_key_hash`: 복구 키 해시 (human만, PBKDF2-SHA256)
- `created_at`: 생성 시각
- `created_by`: 생성자 member_id
- `last_active_at`: 마지막 활동 시각
- `suspended_at`: 정지 시각
- `revoked_at`: 폐기 시각
- `token_expires_at`: 토큰 만료 시각 (기본 90일 TTL)

### 공개 응답 노출 계약

CLI/IPC member 응답은 Member 필드 중 `member_id, type, role, org, name, emoji, status, scopes, created_at, created_by, last_active_at, suspended_at, revoked_at, token_expires_at`만 노출한다. `token_hash`, `password_hash`, `recovery_key_hash`는 credential verifier material이므로 응답 body에서 **항상 제외**한다. raw token은 create/rotate-token/recover-token 응답에서 member 필드와 같은 층의 `token` 키로 1회만 반환한다(IPC `result`에서는 최상위, CLI `--format json`에서는 `data.token`).

### 토큰 만료 관리

토큰 인증 시 만료 상태를 3단계로 판별한다:

| 상태 | 조건 | 동작 |
|------|------|------|
| 정상 | 만료까지 7일 초과 | 정상 인증 |
| `expiring_soon` | 만료까지 7일 이내 | 인증 성공 + 경고 로그 |
| `expired` | 만료 시각 경과 | 인증 거부 (`PermissionError`) |

만료된 토큰은 master가 `ante member rotate-token`으로 재발급한다. master 자신의 토큰은 `ante member recover-token`으로 다시 받는다.

### Member 상태 흐름

```
active ──→ suspended ──→ active (재활성화)
  │              │
  │              └──→ revoked (영구 폐기)
  │
  └──→ revoked (즉시 폐기)
```

- `suspended`: 일시 정지. 토큰이 유효하지만 인증 시 거부. 재활성화 가능.
- `revoked`: 영구 폐기. 토큰 해시 삭제. 복원 불가. 감사 이력은 보존.

**상태 전이 제약:**
- `suspend`: `active` 상태에서만 가능
- `reactivate`: `suspended` 상태에서만 가능
- `revoke`: `active` 또는 `suspended` 상태에서만 가능. 이미 `revoked`된 멤버에 대한 재폐기는 거부
- 같은 멤버에 대한 `suspend`·`reactivate`·`revoke`·`rotate_token` 가운데 둘이 겹쳐도 결과는 어느 한 순서로 차례로 부른 것과 같다 — 쓰기는 판정이 허용한 상태를 조건으로 하고, 조건이 맞지 않은 쪽은 다시 읽은 상태로 `MEMBER_STATE_CONFLICT`를 낸다. `recover_token`은 확인한 패스워드의 해시가 그대로인 것도 쓰기의 조건이고, 조건이 맞지 않으면 `MEMBER_INVALID_RECOVERY_CREDENTIAL`을 낸다.
