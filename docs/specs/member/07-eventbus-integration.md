# Member 모듈 세부 설계 - 이벤트 버스 연동 (EventBus Integration)

> 인덱스: [README.md](README.md)

# 이벤트 버스 연동 (EventBus Integration)

이벤트: [이벤트 카탈로그](../../architecture/generated/event-catalog.md) (코드에서 생성된다).

`MemberAuthFailedEvent`를 낼 때마다 같은 이벤트 버스에 `NotificationEvent`(category `member`)를 함께 낸다([알림 이벤트](09-notification-events.md)). `MemberService`의 `suspend`와 `revoke`도 `NotificationEvent`(category `member`)를 내고, `recover_token`은 `NotificationEvent`(category `security`)를 낸다.
서버 실행 중 member 변경 CLI는 IPC로 서버 프로세스에서 실행되어 member 이벤트가
같은 런타임 안에서 처리되어야 한다. 서버 정지 상태의 maintenance fallback은
DB 감사 기록을 남기고, 서버 재시작 후 변경된 member 상태를 canonical DB에서 로드한다.
로그인 세션은 없다 — CLI의 토큰 인증은 요청마다 멤버의 상태를 본다.
