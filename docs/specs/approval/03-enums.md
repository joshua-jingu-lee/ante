# Approval 모듈 세부 설계 - Enum 정의

> 인덱스: [README.md](README.md)

# Enum 정의

### ApprovalStatus (StrEnum)

값과 전이: `src/ante/approval/models.py`의 `ApprovalStatus`·`APPROVAL_STATUS_TRANSITIONS`(소스가 정본이다). 거절 사유는 거절 상태 동안 `reject_reason`에 남고, 재상신(`reopen`)은 요청자 본인만 한다(`_check_reopen`).

### ApprovalType (StrEnum)

| 값 | 설명 | 승인 시 실행 내용 |
|----|------|------------------|
| `STRATEGY_ADOPT` | 전략 채택 | `StrategyRegistry.adopt_via_approval(strategy_id)`를 먼저, 그 뒤에 `ReportStore.update_status(report_id, "adopted")`(전략의 전이가 거부되면 리포트는 바뀌지 않는다) → 전략이 ADOPTED 상태로 전환되어 실전 계좌의 봇에도 배정 가능해진다(채택의 유일한 경로). 전결 대상에서 제외된다 |
| `STRATEGY_RETIRE` | 전략 폐기 | `ReportStore.update_status(report_id, "archived")` + `StrategyRegistry.update_status(strategy_id, "archived")` → 전략이 ARCHIVED 상태로 전환된다. 봇은 전략 복제본을 사용하므로 운영 중인 봇에는 영향 없음. 전결 대상에서 제외된다 |
| `BOT_CREATE` | 봇 신규 생성 | `params.config`를 `BotConfig`로 변환하고 `StrategyRegistry`에서 ADOPTED 전략을 조회한 뒤 `StrategyLoader.load(record.filepath)`와 `BotManager.create_bot(config=..., strategy_cls=..., source_path=...)`를 호출한다. 예산 배정은 별도 `budget_change` 요청으로 처리한다. 전결은 Account 조회 결과 `trading_mode == "virtual"`일 때만 가능하다 |
| `BOT_ASSIGN_STRATEGY` | 봇에 전략 배정 | `BotManager.assign_strategy(bot_id, strategy_id)` → 봇에 채택된 전략을 배정한다. 쉬는 봇(생성됨·중지됨)은 전략만 바꾸고, 실행 중인 봇은 정지(주문 정리 포함)한 뒤 바꿔 새 전략으로 다시 시작한다(그 사이에 다른 의도가 들어왔으면 다시 시작하지 않고, 계좌가 정지면 다시 시작하지 않고 실행 실패). 정지 중·재시작 대기(에러)·삭제 중인 봇은 실행 때 `BOT_STATE_CONFLICT`로 실행 실패가 된다 |
| `BOT_CHANGE_STRATEGY` | 봇 전략 변경 | `BotManager.change_strategy(bot_id, strategy_id)` → 쉬는 봇(생성됨·중지됨)에 다른 전략을 교체 배정한다. 실행 중·정지 중인 봇은 사전 검증에서 거부되고, 재시작 대기(에러)이거나 삭제 중인 봇은 실행 때 `BOT_STATE_CONFLICT`로 실행 실패가 된다 |
| `BOT_STOP` | 봇 중지 | `BotManager.stop_bot(bot_id)` → 봇의 전략 루프가 중지되고, 스탑 주문이 만료되고 미체결 주문이 취소된다. 보유 포지션은 유지된다 |
| `BOT_RESUME` | 봇 재개 | `BotManager.resume_bot(bot_id)` → 생성됨·중지됨·에러(재시작 대기) 상태의 봇을 시작한다. 실행 중이면 그대로 성공하고, 정지 중이면 그 정지가 끝난 뒤 시작한다. Agent가 재개 사유(에러 해소, 시장 안정화 등)를 판단하여 요청한다 |
| `BOT_DELETE` | 봇 삭제 | `BotManager.delete_bot(bot_id)` → 중지 상태의 봇을 삭제 상태(`status='deleted'`)로 바꾼다 — 봇 행과 그 봇의 거래·포지션 기록은 남고, 메모리의 봇 등록이 지워지며 시그널 키와 전략 스냅샷 디렉터리(`.running/{bot_id}`)가 정리된다. 보유 포지션이 있으면 거부된다. 그 봇의 남은 예산은 Treasury 미할당으로 돌아간다 — 더하는 금액은 거래 모드에 따른다(가상은 그 봇의 할당액, 실전은 그 봇의 가용과 예약의 합: [treasury/03-treasury-model.md](../treasury/03-treasury-model.md#미할당의-산식-3092)의 「미할당의 산식」) |
| `BUDGET_CHANGE` | 봇 예산 변경 | `params.account_id`의 계좌의 Treasury(`TreasuryManager.get`)에서 `update_budget(bot_id, amount)`(`ante.approval.handlers._exec_budget_change`) → 해당 봇의 할당 예산이 변경되고, 미할당 잔액이 재계산된다 |
| `RULE_CHANGE` | 전략별 규칙 변경 | `params.account_id`의 계좌에서 `bot_id`의 봇이 쓰는 전략의 규칙 리스트를 `rules`로 바꿔 동적 설정 `accounts.{account_id}.strategy_rules`에 저장하고 그 계좌의 RuleEngine에 싣는다(`ante.approval.handlers._exec_rule_change`) → 그 계좌에서 같은 전략을 쓰는 봇의 거래 규칙(최대 포지션 비율, 손절선 등)이 바뀌고, 재시작·봇 정지를 넘어 남는다 |
