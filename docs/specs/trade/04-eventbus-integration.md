# Trade 모듈 세부 설계 - 이벤트 버스 연동 (EventBus Integration)

> 인덱스: [README.md](README.md)

# 이벤트 버스 연동 (EventBus Integration)

| 구분 | 이벤트 | 처리 |
|------|--------|------|
| 구독 | `OrderFilledEvent` | 체결 완료 → 체결 알림(거래 기록·포지션은 FillApplier가 발행 전에 반영) |
| 구독 | `OrderRejectedEvent` | 거부 기록 |
| 구독 | `OrderFailedEvent` | 주문 실행 실패 → 실패 기록 |
| 구독 | `OrderCancelledEvent` | 주문 취소 완료 → 취소 기록 |
| 구독 | `OrderCancelFailedEvent` | 취소 실패 알림. `retry`가 참이면(멈춘 봇의 남은 주문을 다시 낸 취소) 알리지 않는다 |
| 구독 | `OrderModifyExecutedEvent` | 주문 정정 완료 → `MODIFIED` 별도 row 기록(trade_id PK 멱등, price=신규 정정가, quantity=원주문 수량) |
| 발행 | `DailyReportEvent` | 장 마감 후 매일 무조건 발행 — Treasury가 일별 스냅샷을 저장한다(규칙 엔진은 구독하지 않고 일일 손실 판정 때 전일 스냅샷을 읽는다) |
| 발행 | `NotificationEvent` | 매수/매도 체결, 주문 취소 실패, 일일 성과 요약 시 (category: "trade") |

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조
