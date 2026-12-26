# Strategy 모듈 세부 설계 - 설계 결정 - OrderAction 핵심 필드

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# OrderAction 핵심 필드

구현: `src/ante/strategy/base.py` 참조

필드: [`OrderAction`](../../architecture/generated/dataclass-fields.md#orderaction) (코드에서 생성된다).

**근거**:
- Signal(신규 주문)과 OrderAction(기존 주문 관리)을 분리 — 역할이 다르므로 타입도 분리
- 전략이 `ctx.cancel_order()` / `ctx.modify_order()` 호출 시 내부 큐에 쌓이고, Bot이 on_step() 종료 후 일괄 처리(봇의 주문이 닫힌 뒤는 bot 03 「나가는 것의 판정」)
- 취소/정정도 EventBus를 통해 RuleEngine 검증을 거침
- **`action="modify"` v1=price-only (#2391)**: 정정 액션은 **`open` 주문의 가격 정정(수량 불변)을 지원**한다. 룰 위반·판정의 길의 예외·v1 가격 preflight 실패 시 RuleEngine(priority=100)이 사유로 먼저 거부(`_consumed` 설정)하고, 룰 통과 시 Gateway(priority=50)가 fail-closed 게이트 후 broker 위임 → 성공 시 `OrderModifyExecutedEvent`(`on_order_update` status=`modified`), 거부 시 사유별 `OrderModifyRejectedEvent`. 계좌가 정지됐거나 상태를 조회할 수 없으면 새 주문과 같은 사유(`account_suspended`, `account_status_unavailable`)로 거부한다. **고급 케이스는 fail-closed로 거부(후속 #2393)**: 수량 변경(`modify_qty_change_unsupported`), 예산증가 buy 가격↑(`modify_budget_increase_unsupported`), 부분체결/터미널(`modify_partial_or_terminal_unsupported`), 타 봇 주문(`modify_not_owner`), 비지정가 주문(`modify_unsupported_order_type`), 무효 인자(`modify_invalid_args`), orgno 미상(`modify_orgno_unavailable`). 이들 케이스가 필요하면 `cancel` 후 재주문으로 대체한다. 정정의 실전 확인 상태는 [broker-adapter/08 「정정 바디 계약」](../broker-adapter/08-kis-domestic-adapter.md#order-rvsecncl-정정-바디-계약-2391-v1price-only)이 적는다.
