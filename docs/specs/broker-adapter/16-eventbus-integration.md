# Broker Adapter 모듈 세부 설계 - 이벤트 버스 연동 (EventBus Integration)

> 인덱스: [README.md](README.md)

# 이벤트 버스 연동 (EventBus Integration)

이벤트: [이벤트 카탈로그](../../architecture/generated/event-catalog.md) (코드에서 생성된다).

포지션 불일치와 서킷 브레이커의 차단과 복구 때 `NotificationEvent`(category `broker`)가 발행된다.
