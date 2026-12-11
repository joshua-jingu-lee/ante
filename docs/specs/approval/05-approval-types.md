# Approval 모듈 세부 설계 - 결재 유형

> 인덱스: [README.md](README.md)

# 결재 유형

| type | 설명 | params 예시 | 승인 시 실행 내용 | executor 상태 |
|------|------|-------------|------------------|--------------|
| `strategy_adopt` | 전략 채택 | `{"strategy_name": "...", "strategy_id": "...", "report_id": "..."}` | `StrategyRegistry.adopt_via_approval(strategy_id)`를 먼저, 그 뒤에 `ReportStore.update_status(report_id, "adopted")`를 호출(전략의 전이가 거부되면 리포트는 바뀌지 않는다) → 전략이 ADOPTED 상태로 전환되어 실전 계좌의 봇에도 배정 가능해진다(채택의 유일한 경로) | 등록됨 |
| `strategy_retire` | 전략 폐기 | `{"strategy_name": "...", "strategy_id": "...", "report_id": "...", "reason": "성과 부진"}` | `ReportStore.update_status(report_id, "archived")` + `StrategyRegistry.update_status(strategy_id, "archived")` 호출 → 전략이 ARCHIVED 상태로 전환된다. 봇은 전략 복제본을 사용하므로 운영 중인 봇에는 영향 없음 | 등록됨 |
| `bot_create` | 봇 신규 생성 | `{"config": {"bot_id": "...", "strategy_id": "...", "name": "...", "account_id": "domestic-demo", "interval_seconds": 60}}` | `params.config`를 `BotConfig`로 변환하고 `StrategyRegistry`에서 ADOPTED 전략을 조회한 뒤 `StrategyLoader.load(record.filepath)`와 `BotManager.create_bot(config=..., strategy_cls=..., source_path=...)`를 호출한다. 예산 배정은 별도 `budget_change` 요청으로 처리한다. 요청·재상신 때 `config.bot_id`를 새 봇 ID 형식(bot/03-design-decisions.md의 `create_bot`)으로 검사해 어기거나 비었으면 `VALIDATION_ERROR`로 거부한다 | 등록됨 |
| `bot_assign_strategy` | 봇에 전략 배정 | `{"bot_id": "...", "strategy_id": "..."}` | `BotManager.assign_strategy(bot_id, strategy_id)` 호출 → 봇에 채택된 전략을 배정한다. running 상태이면 즉시 새 전략으로 전환된다 | 등록됨 |
| `bot_change_strategy` | 봇 전략 변경 | `{"bot_id": "...", "strategy_id": "..."}` | `BotManager.change_strategy(bot_id, strategy_id)` 호출 → 실행 중·정지 중이 아닌 봇에 다른 전략을 교체 배정한다. 실행 중·정지 중이면 거부된다 | 등록됨 |
| `bot_stop` | 봇 중지 | `{"bot_id": "...", "reason": "손실 누적"}` | `BotManager.stop_bot(bot_id)` 호출 → 봇의 전략 루프가 중지되고, 스탑 주문이 만료되고 미체결 주문이 취소된다. 보유 포지션은 유지된다. 봇이 실행 중·오류 상태가 아니어서 `stop_bot`이 `BotStateConflict`로 거부하면(`ante.approval.handlers._exec_bot_stop_idempotent`) 실패로 치지 않는다 — 결재는 `APPROVED`로 남고 이력에 `executed`가 적힌다(이번 승인으로 정지·주문 정리는 일어나지 않는다). 봇이 목록에 없어 `BotNotFoundError`가 나거나 다른 예외가 나면 실행 실패다 | 등록됨 |
| `bot_resume` | 봇 재개 | `{"bot_id": "...", "reason": "에러 해소 확인"}` | `BotManager.resume_bot(bot_id)` 호출 → 중지 또는 에러 상태의 봇을 재시작한다. Agent가 재개 사유를 판단하여 요청한다 | 등록됨 |
| `bot_delete` | 봇 삭제 | `{"bot_id": "...", "reason": "전략 폐기"}` | `BotManager.delete_bot(bot_id)` 호출 → 중지 상태의 봇을 삭제 상태(`status='deleted'`)로 바꾼다 — 봇 행과 그 봇의 거래·포지션 기록은 남고, 메모리의 봇 등록이 지워지며 시그널 키와 전략 스냅샷 디렉터리(`.running/{bot_id}`)가 정리된다. 보유 포지션이 있으면 거부된다. 그 봇의 남은 예산은 Treasury 미할당으로 돌아간다 — 더하는 금액은 거래 모드에 따른다(가상은 그 봇의 할당액, 실전은 그 봇의 가용과 예약의 합: [treasury/03-treasury-model.md](../treasury/03-treasury-model.md#미할당의-산식-3092)의 「미할당의 산식」) | 등록됨 |
| `budget_change` | 봇 예산 변경 | `{"bot_id": "...", "account_id": "domestic-demo", "amount": 25000000, "current": 10000000}` | `params.account_id`의 계좌의 Treasury(`TreasuryManager.get`)에서 `update_budget(bot_id, amount)` 호출(`ante.approval.handlers._exec_budget_change`) → 해당 봇의 할당 예산이 변경되고, 미할당 잔액이 재계산된다 | 등록됨 |
| `rule_change` | 전략별 규칙 변경 | `{"bot_id": "...", "account_id": "domestic-demo", "rules": [{"type": "..."}]}` | `params.account_id`의 계좌에서 `bot_id`의 봇이 쓰는 전략의 규칙 리스트를 `rules`로 바꿔 동적 설정 `accounts.{account_id}.strategy_rules`에 저장하고 그 계좌의 RuleEngine에 싣는다(`ante.approval.handlers._exec_rule_change`) → 그 계좌에서 같은 전략을 쓰는 봇의 거래 규칙(최대 포지션 비율, 손절선 등)이 바뀌고, 재시작·봇 정지를 넘어 남는다. 빈 리스트는 그 전략의 규칙을 모두 지운다 | 등록됨 |

결재 유형은 열린 구조로, 새로운 유형을 추가할 때 `type` 문자열과 실행 핸들러만 등록하면 된다.

> **구현 현황**: 10개 결재 유형 모두 executor가 등록되어 있다. executor와 사전 검증기는 `ante.approval.handlers`에 정의되고, `main.py`가 초기화 때 `ApprovalService`에 등록한다. `bot_create`의 `params.config`는 `bot_id`·`strategy_id`·`name`·`account_id`·`interval_seconds`만 받고, 그 밖의 키나 정수가 아닌 `interval_seconds`가 있으면 요청·재상신 때 거부하며 승인 실행 때도 실패한다(`BotConfig`의 다른 필드는 봇을 만든 뒤 `ante bot update`로 바꾼다). `mode`, `budget`, `strategy_cls`를 params에 저장하지 않는다. `budget_change`는 `bot_id`·`amount`의 형식을 요청·재상신 때와 승인 실행 때 모두 검사하고, `current`의 형식은 요청·재상신 때만 검사한다. 봇 유형 다섯(`bot_stop`·`bot_resume`·`bot_delete`·`bot_assign_strategy`·`bot_change_strategy`)은 `bot_id`(배정·교체는 `strategy_id`도)가 null이 아닌 값으로 있으면 문자열인지를 요청·재상신 때와 승인 실행 때 같은 모델로 검사한다. `strategy_adopt`·`strategy_retire`는 `strategy_id`가 null이 아닌 값으로 있으면 문자열인지를 요청·재상신 때와 승인 실행 때 같은 모델로 검사하고, `report_id`는 요청·재상신 때만 검사한다.
