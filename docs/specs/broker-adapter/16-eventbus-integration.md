# Broker Adapter 모듈 세부 설계 - 이벤트 버스 연동 (EventBus Integration)

> 인덱스: [README.md](README.md)

# 이벤트 버스 연동 (EventBus Integration)

이벤트: [이벤트 카탈로그](../../architecture/generated/event-catalog.md) (코드에서 생성된다).

서킷 브레이커의 차단과 복구, 목록 조회가 끝까지 오지 않음과 그 회복, 포지션 불일치와 계좌 단위 포지션 불일치와 포지션 동기화 지연(대사가 낸다)의 알림은 `NotificationEvent`(category `broker`)다([알림 이벤트](17-notification-events.md)). 체결의 초과 귀속 의심의 알림은 category `reconcile`이다.
