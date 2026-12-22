# Config 모듈 세부 설계 - 시스템 초기화 순서에서의 위치

> 인덱스: [README.md](README.md)

# 시스템 초기화 순서에서의 위치

```
1. Config.load() + Config.validate()
2. Instance path resolver 확정
3. Logging 초기화 (`logging.directory` 참조)
4. Database 초기화 (`db.path` 참조)
5. EventBus + EventHistoryStore 초기화
6. DynamicConfigService 초기화 (DB + EventBus 주입)
7. DB migration 적용
8. 나머지 모듈 초기화 (NotificationService 구독부터)
```

8단계의 순서는 [core.md 「시스템 초기화 순서」](../core/core.md#시스템-초기화-순서)를 따른다.

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조
