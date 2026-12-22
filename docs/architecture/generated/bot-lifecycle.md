# Ante Bot Lifecycle

봇의 전이 모델(`src/ante/bot/lifecycle.py`)을 사람이 읽는 요약으로 정리한 문서입니다.

> 이 문서는 `scripts/generate_bot_lifecycle.py`로 자동 생성됩니다. 직접 편집하지 말고 전이 모델을 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_lifecycle.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_lifecycle.py --check`

표의 값은 모델의 자료를 읽거나 대표 상태에서 전이 함수 `step`을 평가해 얻는다. 전이표 전체가 아니라 요약이다. 정책은 따로 적지 않으면 `Policy(1, True)`이다.

## 1. 보이는 상태와 그 전이

보이는 상태: `created`, `running`, `stopping`, `stopped`, `error`, `deleted`. 아래는 `SHOWN_PAIRS`의 쌍이다.

| 에서 | 로 |
| --- | --- |
| `created` | `running` |
| `created` | `deleted` |
| `running` | `stopping` |
| `running` | `error` |
| `stopping` | `stopped` |
| `stopped` | `running` |
| `stopped` | `deleted` |
| `error` | `running` |
| `error` | `stopping` |
| `error` | `deleted` |

## 2. 단계와 사유

단계(`Stage`):

| 단계 | 값 |
| --- | --- |
| `IDLE` | `idle` |
| `RUNNING` | `running` |
| `STOPPING` | `stopping` |
| `RESTART_WAIT` | `restart_wait` |
| `DELETING` | `deleting` |
| `DELETE_STALLED` | `delete_stalled` |
| `DELETED` | `deleted` |

사유(`Reason`):

| 사유 | 값 | 바깥의 입구 |
| --- | --- | --- |
| `COMMAND` | `command` | 입구 |
| `APPROVAL` | `approval` | 입구 |
| `TELEGRAM` | `telegram` | 입구 |
| `RULE_ENGINE` | `rule_engine` | 입구 |
| `ACCOUNT_SUSPENDED` | `account_suspended` | 안에서 생김 |
| `RESTART_EXHAUSTED` | `restart_exhausted` | 안에서 생김 |
| `SERVER_RESTART` | `server_restart` | 안에서 생김 |
| `SHUTDOWN` | `shutdown` | 안에서 생김 |

## 3. 정지의 사유별 단계

`STOP_PLAN`의 행이다.

| 사유 | 단계 |
| --- | --- |
| `command` | `END_RUN`, `EXPIRE_STOPS`, `CANCEL_ORDERS`, `RECLAIM` |
| `approval` | `END_RUN`, `EXPIRE_STOPS`, `CANCEL_ORDERS`, `RECLAIM` |
| `telegram` | `END_RUN`, `EXPIRE_STOPS`, `CANCEL_ORDERS`, `RECLAIM` |
| `rule_engine` | `END_RUN`, `EXPIRE_STOPS`, `CANCEL_ORDERS`, `RECLAIM` |
| `account_suspended` | `END_RUN`, `EXPIRE_STOPS`, `RECLAIM` |
| `restart_exhausted` | `EXPIRE_STOPS`, `CANCEL_ORDERS`, `RECLAIM` |
| `shutdown` | `END_RUN`, `RECLAIM` |

정지의 단계가 없는 사유: `server_restart`.

## 4. 삭제의 단계와 멈춤 단계

`DELETE_PLAN`의 차례다. 멈춤 단계(`HALTING_STEPS`: `DeleteStep.SAVE`)는 효과가 첫 실패에서 멈추고, 실패나 기한으로 끝나면 삭제가 멈춘다.

| 단계 | 멈춤 단계 |
| --- | --- |
| `EXPIRE_STOPS` | 아니오 |
| `CANCEL_ORDERS` | 아니오 |
| `DETACH` | 아니오 |
| `SAVE` | 예 |

## 5. 단계마다의 효과와 기한

`STEP_EFFECTS`와 `step_deadline`이다.

| 단계 | 효과 | 기한 |
| --- | --- | --- |
| `StopStep.END_RUN` | `CloseGate`, `CancelRun` | 실행의 시간 제한(서버 종료 때는 `SHUTDOWN_RUN_DEADLINE_SECONDS` 5초) |
| `StopStep.EXPIRE_STOPS` | `ExpireStops` | 30초 |
| `StopStep.CANCEL_ORDERS` | `CancelOpenOrders` | 30초 |
| `StopStep.RECLAIM` | `ReclaimReservations` | 30초 |
| `DeleteStep.EXPIRE_STOPS` | `ExpireStops` | 30초 |
| `DeleteStep.CANCEL_ORDERS` | `CancelOpenOrders` | 30초 |
| `DeleteStep.DETACH` | `Unsubscribe`, `ReleaseVirtualExecutor`, `RevokeSignalKey`, `ClearSnapshot` | 30초 |
| `DeleteStep.SAVE` | `RefundBudget`, `SaveDeleted` | 30초 |

기한의 상수:

| 상수 | 초 |
| --- | --- |
| `STEP_DEADLINE_SECONDS` | 30 |
| `SHUTDOWN_RUN_DEADLINE_SECONDS` | 5 |
| `SHUTDOWN_TOTAL_DEADLINE_SECONDS` | 10 |

## 6. 대표 상태

생성기가 가진 사건의 열을 `restore`에서 밟아 만든 상태다. 「끝까지 밟으면」은 정지 중이나 삭제 중인 동안 실행 끝냄이면 실행의 취소된 끝을, 아니면 단계의 성공을 넣어 16걸음 안에서 끝낸 결과다. 다른 열은 사건의 열을 밟은 바로 그 상태의 값이다.

| 대표 상태 | 사건의 열 | 단계 · 걸음 | 보이는 상태 | 멈춘 사유 | 끝까지 밟으면 |
| --- | --- | --- | --- | --- | --- |
| 생성됨 | `restore(Saved(STOP, COMMAND, True))` | `IDLE` | `created` | `null` | 밟을 단계 없음 |
| 정지됨 | `restore(Saved(STOP, COMMAND, False))` | `IDLE` | `stopped` | `command` | 밟을 단계 없음 |
| 실행 중 | 생성됨에서 `Intent(RUN, COMMAND, None)` | `RUNNING` | `running` | `null` | 밟을 단계 없음 |
| 정지 중 | 실행 중에서 `Intent(STOP, COMMAND, None)` | `STOPPING` · `StopStep.END_RUN` | `stopping` | `command` | 4걸음, `IDLE` · `stopped` |
| 정지 중, 시작을 기다림 | 정지 중에서 `Intent(RUN, COMMAND, "w")` | `STOPPING` · `StopStep.END_RUN` | `stopping` | `null` | 4걸음, `RUNNING` · `running`, 기다리던 호출 성공 |
| 정지 중, 삭제로 감 | 실행 중에서 `Intent(DELETE, COMMAND, None)` | `STOPPING` · `StopStep.END_RUN` | `stopping` | `null` | 8걸음, `DELETED` · `deleted` |
| 재시작 대기 | 실행 중에서 `RunEnded(1, EXCEPTION)` | `RESTART_WAIT` | `error` | `null` | 밟을 단계 없음 |
| 한도 소진의 정지 중 | 실행 중에서 `RunEnded(1, EXCEPTION)`, 정책 `Policy(1, False)` | `STOPPING` · `StopStep.EXPIRE_STOPS` | `stopping` | `restart_exhausted` | 3걸음, `IDLE` · `stopped` |
| 삭제 중 | 생성됨에서 `Intent(DELETE, COMMAND, None)` | `DELETING` · `DeleteStep.EXPIRE_STOPS` | `created` | `null` | 4걸음, `DELETED` · `deleted` |
| 삭제 멈춤 | `restore(Saved(DELETE, COMMAND, False, SAVE))`에서 `StepEnded(SAVE, 1, FAILED, Tally())` | `DELETE_STALLED` · `DeleteStep.SAVE` | `stopped` | `null` | 밟을 단계 없음 |
| 삭제됨 | `restore(Saved(DELETE, COMMAND, False, SAVE))`에서 `StepEnded(SAVE, 1, OK, Tally())` | `DELETED` | `deleted` | `null` | 밟을 단계 없음 |
| 계좌 정지 중의 쉼 | 정지됨에서 `AccountSuspended()` | `IDLE` | `stopped` | `command` | 밟을 단계 없음 |
| 종료 중의 쉼 | 정지됨에서 `Shutdown()` | `IDLE` | `stopped` | `command` | 밟을 단계 없음 |
| 서버 재시작 뒤 | `restore(Saved(RUN, COMMAND, False))` | `IDLE` | `stopped` | `server_restart` | 밟을 단계 없음 |

## 7. 명령과 사건의 답

대표 상태마다 사건 하나를 `step`에 넣은 한 걸음의 새 단계와 답이다. 명령은 바라는 상태(`Desired`)마다 `Intent(RUN, COMMAND, "q")`, `Intent(STOP, COMMAND, "q")`, `Intent(DELETE, COMMAND, "q")`이다.

칸의 글의 규칙: 새 단계와 걸음, 그다음 답이다. 답은 식별자 `"q"`의 `Reply`(성공, 성공과 집계, 거부의 코드, 실패와 집계)이고, 답이 없고 대기에 오르면 「기다림」이고, 그 뒤에 그 의도를 받은 상태에서 정리를 끝까지 밟은 걸음과 끝의 단계와 그 호출의 답을 「끝까지 밟으면」으로 적는다. 한 걸음의 답에서 집계가 비었으면 「빈 집계」다. 끝까지 밟은 답은 단계마다 빈 집계를 넣어 밟은 것이라 「집계」로만 적는다. 식별자가 없는 사건(계좌 정지, 종료)의 칸에는 새 호출의 답이 없다. 「실행의 효과」만은 한 걸음이 아니다: 시작이 기다림이면 정리를 끝까지 밟은 길에서 낸 효과를 「정리 뒤」로 적고, 거부면 「거부, 효과 없음」이다. 효과는 「봇 시작」의 발행과 알림의 있고 없음과 재시작 횟수의 앞과 뒤다.

표에 싣지 않는 사건: `RunEnded`(표 8과 「끝까지 밟으면」이 다룬다); `StepEnded`(「끝까지 밟으면」이 성공으로 넣는다); `Deadline`(기한이 지난 단계는 미완으로 세고 다음 단계로 간다(표 5의 기한)); `RestartDue`(재시작 대기의 타이머가 넣는다); `RestartCountReset`(안정 실행 뒤 횟수만 지운다); `AccountResumed`(계좌 정지의 표지만 지우고 아무것도 시작하지 않는다).

「정지 중, 시작을 기다림」의 행에서 기다리던 호출은 정지 중에서 넣은 `Intent(RUN, COMMAND, "w")`(식별자 `"w"`)이고, 칸마다 새 호출의 답과 기다리던 호출의 답을 나눠 적는다.

| 대표 상태 | 실행 | 실행의 효과 | 정지 | 삭제 | 계좌 정지 | 종료 |
| --- | --- | --- | --- | --- | --- | --- |
| 생성됨 | `RUNNING`, 성공 | 발행과 알림 있음, 횟수 0에서 0 | `IDLE`, 성공, 빈 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `IDLE` | `IDLE` |
| 정지됨 | `RUNNING`, 성공 | 발행과 알림 있음, 횟수 0에서 0 | `IDLE`, 성공, 빈 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `IDLE` | `IDLE` |
| 실행 중 | `RUNNING`, 성공 | 발행과 알림 없음, 횟수 0에서 0 | `STOPPING` · `StopStep.END_RUN`, 기다림; 끝까지 밟으면 4걸음, `IDLE` · `stopped`, 성공, 집계 | `STOPPING` · `StopStep.END_RUN`, 기다림; 끝까지 밟으면 8걸음, `DELETED` · `deleted`, 성공, 집계 | `STOPPING` · `StopStep.END_RUN` | `STOPPING` · `StopStep.END_RUN` |
| 정지 중 | `STOPPING` · `StopStep.END_RUN`, 기다림; 끝까지 밟으면 4걸음, `RUNNING` · `running`, 성공 | 정리 뒤 발행과 알림 있음, 횟수 0에서 0 | `STOPPING` · `StopStep.END_RUN`, 기다림; 끝까지 밟으면 4걸음, `IDLE` · `stopped`, 성공, 집계 | `STOPPING` · `StopStep.END_RUN`, 기다림; 끝까지 밟으면 8걸음, `DELETED` · `deleted`, 성공, 집계 | `STOPPING` · `StopStep.END_RUN` | `STOPPING` · `StopStep.END_RUN` |
| 정지 중, 시작을 기다림 | `STOPPING` · `StopStep.END_RUN`, 새 호출 기다림, 기다리던 호출 기다림; 끝까지 밟으면 4걸음, `RUNNING` · `running`, 새 호출 성공, 기다리던 호출 성공 | 정리 뒤 발행과 알림 있음, 횟수 0에서 0 | `STOPPING` · `StopStep.END_RUN`, 새 호출 기다림, 기다리던 호출 `BOT_STATE_CONFLICT`; 끝까지 밟으면 4걸음, `IDLE` · `stopped`, 새 호출 성공, 집계 | `STOPPING` · `StopStep.END_RUN`, 새 호출 기다림, 기다리던 호출 `BOT_NOT_FOUND`; 끝까지 밟으면 8걸음, `DELETED` · `deleted`, 새 호출 성공, 집계 | `STOPPING` · `StopStep.END_RUN`, 기다리던 호출 `ACCOUNT_SUSPENDED` | `STOPPING` · `StopStep.END_RUN`, 기다리던 호출 `SERVICE_UNAVAILABLE` |
| 정지 중, 삭제로 감 | `STOPPING` · `StopStep.END_RUN`, `BOT_NOT_FOUND` | 거부, 효과 없음 | `STOPPING` · `StopStep.END_RUN`, `BOT_NOT_FOUND` | `STOPPING` · `StopStep.END_RUN`, 기다림; 끝까지 밟으면 8걸음, `DELETED` · `deleted`, 성공, 집계 | `STOPPING` · `StopStep.END_RUN` | `STOPPING` · `StopStep.END_RUN` |
| 재시작 대기 | `RUNNING`, 성공 | 발행과 알림 없음, 횟수 1에서 0 | `STOPPING` · `StopStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 3걸음, `IDLE` · `stopped`, 성공, 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `STOPPING` · `StopStep.EXPIRE_STOPS` | `IDLE` |
| 한도 소진의 정지 중 | `STOPPING` · `StopStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 3걸음, `RUNNING` · `running`, 성공 | 정리 뒤 발행과 알림 있음, 횟수 0에서 0 | `STOPPING` · `StopStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 3걸음, `IDLE` · `stopped`, 성공, 집계 | `STOPPING` · `StopStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 7걸음, `DELETED` · `deleted`, 성공, 집계 | `STOPPING` · `StopStep.EXPIRE_STOPS` | `STOPPING` · `StopStep.EXPIRE_STOPS` |
| 삭제 중 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, `BOT_NOT_FOUND` | 거부, 효과 없음 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, `BOT_NOT_FOUND` | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS` | `DELETING` · `DeleteStep.EXPIRE_STOPS` |
| 삭제 멈춤 | `DELETE_STALLED` · `DeleteStep.SAVE`, `BOT_NOT_FOUND` | 거부, 효과 없음 | `DELETE_STALLED` · `DeleteStep.SAVE`, `BOT_NOT_FOUND` | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `DELETE_STALLED` · `DeleteStep.SAVE` | `DELETE_STALLED` · `DeleteStep.SAVE` |
| 삭제됨 | `DELETED`, `BOT_NOT_FOUND` | 거부, 효과 없음 | `DELETED`, `BOT_NOT_FOUND` | `DELETED`, `BOT_NOT_FOUND` | `DELETED` | `DELETED` |
| 계좌 정지 중의 쉼 | `IDLE`, `ACCOUNT_SUSPENDED` | 거부, 효과 없음 | `IDLE`, 성공, 빈 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `IDLE` | `IDLE` |
| 종료 중의 쉼 | `IDLE`, `SERVICE_UNAVAILABLE` | 거부, 효과 없음 | `IDLE`, 성공, 빈 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `IDLE` | `IDLE` |
| 서버 재시작 뒤 | `RUNNING`, 성공 | 발행과 알림 있음, 횟수 0에서 0 | `IDLE`, 성공, 빈 집계 | `DELETING` · `DeleteStep.EXPIRE_STOPS`, 기다림; 끝까지 밟으면 4걸음, `DELETED` · `deleted`, 성공, 집계 | `IDLE` | `IDLE` |

## 8. 실행의 실패

실행 중에서 `RunEnded(1, EXCEPTION)`를 넣은 한 걸음의 결과다. 실행의 끝의 종류 `CANCELLED`, `EXCEPTION`, `TIMEOUT_LIMIT`, `SIGNAL_LIMIT`가 모두 같은 결과를 낸다(생성기가 확인한다). 한도를 다 쓴 정지의 뒤의 단계는 표 6 「한도 소진의 정지 중」의 「끝까지 밟으면」이다.

| 정책 | 새 단계 | 낸 효과 | 정리의 단계 |
| --- | --- | --- | --- |
| `Policy(1, True)` | `RESTART_WAIT` | `CloseGate`, `CallOnStop`, `CancelTimer`, `CloseSignalChannel`, `ShowStatus`, `Publish`, `Notify`, `SetTimer` | 없음 |
| `Policy(1, False)` | `STOPPING` | `CloseGate`, `CallOnStop`, `CancelTimer`, `CloseSignalChannel`, `ShowStatus`, `Publish`, `Notify`, `ShowStatus`, `Publish`, `Notify`, `ExpireStops`, `SetTimer`, `SaveDesired` | `StopStep.EXPIRE_STOPS`, `StopStep.CANCEL_ORDERS`, `StopStep.RECLAIM` |

## 9. 멈춘 사유

사유마다 그 정지를 끝까지 밟은 상태의 `stop_reason`이다.

| 사유 | 사건의 열 | `stop_reason` |
| --- | --- | --- |
| `command` | 실행 중에서 `Intent(STOP, COMMAND, None)`, 끝까지 밟음 | `command` |
| `approval` | 실행 중에서 `Intent(STOP, APPROVAL, None)`, 끝까지 밟음 | `approval` |
| `telegram` | 실행 중에서 `Intent(STOP, TELEGRAM, None)`, 끝까지 밟음 | `telegram` |
| `rule_engine` | 실행 중에서 `Intent(STOP, RULE_ENGINE, None)`, 끝까지 밟음 | `rule_engine` |
| `account_suspended` | 실행 중에서 `AccountSuspended()`, 끝까지 밟음 | `account_suspended` |
| `restart_exhausted` | 한도 소진의 정지 중에서 그대로, 끝까지 밟음 | `restart_exhausted` |
| `server_restart` | 서버 재시작 뒤에서 그대로, 끝까지 밟음 | `server_restart` |
| `shutdown` | 실행 중에서 `Shutdown()`, 끝까지 밟음 | `shutdown` |

## 10. 이름 붙은 집합

전이 모델이 내는 보이는 상태의 집합이다. 보이는 상태의 멤버를 모아 손으로 적은 집합은 구조 테스트(`tests/unit/contracts/test_bot_lifecycle_sets.py`)의 허용 목록 밖에 없다. 단계와의 합치는 전수 탐색이 본다.

| 집합 | 원소 |
| --- | --- |
| `ALIVE_SHOWN` | `running`, `stopping` |
| `RESTING_SHOWN` | `created`, `stopped` |
| `STOPPABLE_SHOWN` | `running`, `stopping`, `error` |

어느 집합에도 들지 않는 보이는 상태: `deleted`.
