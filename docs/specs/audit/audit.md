# Audit 모듈 세부 설계

> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/audit/` 를 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) 감사 로그, [member/README.md](../member/README.md) 멤버 인증

## 개요

Audit 모듈은 **멤버(사용자/에이전트) 액션의 감사 로그를 기록하고 조회하는 모듈**이다.
누가, 언제, 무엇을 했는지 추적하여 시스템 운영의 투명성과 보안을 보장한다.

**주요 기능**:
- **감사 로그 기록**: 멤버 ID, 액션, 리소스, 상세 정보, IP 주소를 기록
- **감사 로그 조회**: 멤버별, 액션별 필터링 + 페이지네이션 지원
- **건수 조회**: 조건별 로그 건수 반환

## AuditLogger 인터페이스

### 생성자

정의: `ante.audit.logger.AuditLogger` (코드가 정본이다).

### 퍼블릭 메서드

공개 메서드: `src/ante/audit/logger.py`의 `AuditLogger`(시그니처와 설명은 소스의 독스트링이 정본이다).

### 조회 제약 및 필터

필터 인자와 페이지네이션의 기본값과 상한: `src/ante/audit/logger.py`의 `AuditLogger.query`(시그니처와 설명은 소스의 독스트링이 정본이다).
CLI `ante audit list`의 `--limit`의 기본값은 서비스의 기본값과 다르다 — [CLI 레퍼런스의 `ante audit list`](../../../guide/cli.md#ante-audit-list) (코드에서 생성된다).

```python
# 조회 예시: 최근 7일간 봇 관련 감사 로그
await audit_logger.query(
    action="bot.",
    from_date="2026-03-12",
    to_date="2026-03-19",
    limit=100,
)
```

## 데이터베이스 스키마

테이블 정의: [`audit_log`](../../architecture/generated/db-schema.md#audit_log) (코드의 DDL에서 생성된다).

## 감사 로그 조회 인터페이스

CLI 명령 시그니처의 SSOT는
[cli/03-commands.md](../cli/03-commands.md#ante-audit--감사-로그-조회)다.

`--format`은 root 전역 옵션(`--format text|json`, `table` 미지원)이므로
`ante` 바로 뒤에 둔다.

```
ante --format json audit list \
  [--member agent-01] \
  [--action "bot."] \
  [--from-date 2026-03-12] \
  [--to-date 2026-03-19] \
  [--limit 100] [--offset 0]
```

## 감사 로그 기록 지점

AuditLogger는 인프라(기록·조회)만 제공한다. 실제 기록은 **CLI/IPC** — 사용자/Agent 액션의 진입점에서 수행한다.

### 기록 원칙

- **상태 변경 액션만 기록**: GET/조회는 기록하지 않는다
- **진입점에서 기록**: 서비스 내부가 아닌, CLI 커맨드 핸들러나 IPC handler에서 호출한다
- **member_id 식별**: CLI는 토큰(`ANTE_MEMBER_TOKEN`)에서 추출하고 IPC에는 검증된 actor를 전달한다

### CLI/IPC 기록 대상

명령과 action의 대응: [`ipc-commands.md`](../../architecture/generated/ipc-commands.md)의 `audit_action` 열 (코드에서 생성된다). 등록 밖에서 직접 남기는 것: `broker.reconcile`(`ante broker reconcile --fix`에서 보정이 있을 때만, 핸들러가), `signal.connect`(아래 문단), 데몬 없이 도는 `ante rule update`의 `account.rule.update`, `ante account set-commission`의 `account.commission.update`(요율이 바뀐 때만, 상세는 바뀐 칸의 앞과 뒤).

| action | resource |
|--------|----------|
| `approval.approve` | `approval:{id}` |
| `approval.reject` | `approval:{id}` |
| `approval.cancel` | `approval:{id}` |
| `approval.cancel_invalid` | `approval:{id}` |
| `system.halt` | `system:kill_switch` |
| `system.clear_halt` | `system:kill_switch` |
| `account.suspend` | `account:{account_id}` |
| `account.activate` | `account:{account_id}` |
| `account.commission.update` | `account:{account_id}` |
| `account.rule.update` | `account:{account_id}:rule:{rule_type}` |
| `bot.create` | `bot:{bot_id}` |
| `bot.start` | `bot:{bot_id}` |
| `bot.stop` | `bot:{bot_id}` |
| `bot.update` | `bot:{bot_id}` |
| `bot.delete` | `bot:{bot_id}` |
| `bot.signal_key.rotate` | `bot:{bot_id}` |
| `broker.reconcile` | `account:{account_id}` |
| `treasury.set_balance` | `treasury:{account_id}` |
| `strategy.set_status` | `strategy:{strategy_id}` |
| `member.register` | `member:{member_id}` |
| `member.set_emoji` | `member:{member_id}` |
| `member.update_scopes` | `member:{member_id}` |
| `member.suspend` | `member:{member_id}` |
| `member.reactivate` | `member:{member_id}` |
| `member.revoke` | `member:{member_id}` |
| `member.rotate_token` | `member:{member_id}` |
| `member.reset_password` | `member:{master_member_id}` |
| `member.regenerate_recovery_key` | `member:{master_member_id}` |
| `member.recover_token` | `member:{master_member_id}` |
| `signal.connect` | `bot:{bot_id}` |

`system.halt`·`system.clear_halt`는 `ACCOUNT_SUSPEND_ALL_FAILED`·`ACCOUNT_ACTIVATE_ALL_FAILED`로 끝나도 같은 action·resource로 한 건을 남긴다(이미 상태가 바뀐 계좌가 있을 수 있다). detail은 `failed=<계좌 id,…>; changed=<수>; reason=<사유>`다.

`_dispatch`가 남기는 감사는 핸들러가 성공한 뒤에 쓴다. 기록이 실패해도 응답은 핸들러의 성공 결과 그대로다(출력 키·오류 코드 변화 없음). 실패는 오류 로그(메시지는 명령·호출자, 트레이스백은 형제 로그 관례대로 포함)와 운영자 알림(`NotificationEvent(level="error", category="system")`, 제목 「감사 기록 실패」, 본문은 명령 이름만, 예외 문자열 없음)으로 남긴다. 알림의 전달은 알림 설정(텔레그램 사용·최소 레벨·조용한 시간)을 따르고, 전달되지 않아도 오류 로그는 남는다. 알림이 실패해도 응답은 바뀌지 않는다. 그래서 감사 기록 없는 변경이 남을 수 있고 그것을 알림과 로그가 알린다. 핸들러가 넘긴 감사 상세가 사전이 아니면 빈 상세로 기록한다. 핸들러가 실패한 명령은 `_dispatch`가 감사를 남기지 않는다(킬 스위치의 일부 실패는 위 문단대로 핸들러가 한 건을 남기고 그 기록의 실패는 로그만 남긴다. `member.recover_token`의 거부도 핸들러가 한 건을 남기고 그 기록의 실패는 로그만 남긴다). 이 정책 밖: `broker.reconcile --fix`는 핸들러가 직접 감사를 쓰고 그 실패가 오류 응답이 된다 / `signal.connect`는 채널을 등록한 뒤 감사를 쓰고, 기록이 실패하면 등록을 빼고 오류로 답하며 스트림을 시작하지 않는다 / 데몬 없이 도는 CLI의 경로는 이 정책 밖이다. 다만 `ante account set-commission`은 요율을 저장한 뒤 기록이 실패하면 성공으로 답하고 오류 로그를 남긴다.

`ante bot start`/`ante bot stop`은 audit action(`bot.start`/`bot.stop`) 이름을
사용한다. 봇 생애주기 변경은 단일 audit action namespace로 모인다.
`ante bot status`는 read-only live 조회이므로 audit 대상이 아니다
(상태 변경 액션만 기록하는 audit 기록 원칙).

`ante member reset-password`/`ante member regenerate-recovery-key`/`ante member recover-token`은 인증 불필요
(auth-exempt) 커맨드다. 대상은 항상 master 멤버이며 그 `member_id`는 서버 handler가
master-lookup으로 해석해 `resource`에 기록한다. 다만 audit row의 `member_id`(행위자)는
client가 보낸 actor(스푸핑 가능)를 신뢰하지 않고 handler가 고정한 sentinel 상수
(`system:recovery`)로 기록한다. 이 sentinel은 `system:kill_switch`와 동일한 reserved
`system:` 네임스페이스에 둬서 사용자/agent `member_id`와 충돌하지 않는다(`member
register`가 `system:` prefix 등록을 거부). recovery key, 새/현재 password 등 비밀값은
audit detail, audit_log, IPC error envelope, server 로그 어디에도 기록하지 않는다.

`ante signal connect`는 외부 에이전트의 JSON Lines 시그널 스트림을 데몬에서 RUNNING 중인 봇에
연결하는 long-lived 커맨드다. audit은 **연결 수립 시 1회만** 기록한다. 데몬 핸들러가
게이트(인증·키 검증·봇 RUNNING 등)를 통과해 채널을 등록한 직후 `signal.connect` / `bot:{bot_id}`로 단일
기록하며, 이후 흐르는 개별 시그널마다 기록하지 않는다(per-signal audit 금지 — flooding 방지).
연결 해제/teardown도 상태 변경 액션이 아니므로 기록하지 않는다. audit row의 `member_id`(행위자)는
client가 핸드셰이크로 보낸 actor(스푸핑 가능)를 신뢰하지 않고, handler가 고정한 sentinel 상수
`ipc`로 기록한다 — client 입력을 권위적 member_id로 신뢰하지 않는다는 `member register`/
`reset-password` sentinel 정책과 동일한 #2113 원칙이다. 다만 `reset-password`의
`system:recovery`와 달리 본 sentinel은 reserved `system:` 네임스페이스를 쓰지 않는 bare
string `ipc`다(스펙 §8 확정값; `server.py`의 `actor` 기본값 `ipc` 정합). `member register`의
`system:` prefix 거부 가드가 bare `ipc` 충돌을 막지 못할 가능성은 본 spec PR 범위 밖이며,
필요 시 별도 후속 이슈로 다룬다. 게이트 실패와 연결 자리의 거부(`BOT_SIGNAL_CHANNEL_BUSY`)에는 audit을
남기지 않는다(fail-without-audit).

### 구현 방식

CLI/IPC는 진입점이 명확하고 커맨드 수가 한정적이므로, 명시적 호출로 기록한다.

```python
# CLI 커맨드 예시 (approval.py)
async def _approve(ctx, approval_id):
    await approval_service.approve(approval_id, resolved_by=ctx.member_id)
    await audit_logger.log(
        member_id=ctx.member_id,
        action="approval.approve",
        resource=f"approval:{approval_id}",
    )
```

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조

## 보존 기간 정책 (Retention)

90일 이전의 감사 로그를 자동 삭제한다. `system.toml`에서 보존 기간을 설정할 수 있으며, 0이면 삭제하지 않는다(무기한 보존).

```toml
[audit]
retention_days = 90    # 기본 90일. 0이면 무기한 보존
```

보존 기간이 0보다 크면 서버는 `AuditLogger.cleanup(retention_days)`를 기동 뒤 한 번, 그 뒤 하루에 한 번 부른다.

정의: `ante.main._retention_cleanup_loop` (코드가 정본이다).

중요 이벤트(킬 스위치, 결재 등)는 감사 로그와 별개로 각 도메인의 소유 저장소에도 남을 수 있다. 결재 상태 전이는 Approval history가 추적하고, 알림 발송 이력은 별도 `notification_history` 테이블을 두지 않고 텔레그램 채팅방 자체를 운영 이력으로 본다.
