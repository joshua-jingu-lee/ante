# Bot 모듈 세부 설계 - 설계 결정

> 인덱스: [README.md](README.md)

# 설계 결정

### 봇 상태 머신

전이 모델: [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md) (코드에서 생성된다 — 보이는 상태와 그 전이는 표 1).

**RUNNING 이탈과 잠금을 기다리던 작업**: 봇이 RUNNING을 떠나거나(정지, ERROR, 삭제, 계좌 정지) 실행이 실패로 끝나면 `_signal_lock`을 기다리던 외부 시그널은 잠금을 얻은 뒤 버려지고 `on_data`가 불리지 않는다. 시그널이 봇의 핸들러(`on_external_signal`)에 들어온 뒤 봇이 다시 시작됐으면(재개, `assign_strategy`, 자동 재시작) 상태가 RUNNING이어도 버려진다. 시작마다 새 실행(세대)이 생긴다. 외부 시그널은 봇의 핸들러에 들어올 때 그때의 실행을 쥐고, 실행 루프는 제 실행을 든다. 이전 세대의 실행 루프는 간격 대기에서 깨어나거나 잠금을 얻었을 때 스텝을 실행하지 않고 끝난다. 이렇게 끝날 때와 이전 세대의 루프가 예외로 끝날 때에는 봇의 상태와 실행 태스크를 바꾸지 않고 이벤트도 발행하지 않는다(예외는 경고 로그로만 남긴다). 옛 실행 루프에 대한 이 서술은 루프가 끝나는 지점만 다룬다.

**정지 중의 시작**: STOPPING인 봇의 시작·재개와 삭제, 그 사이에 온 정지·삭제·계좌 정지·서버 종료가 기다리던 시작에 주는 답과 그 끝은 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 7 「정지 중」·「정지 중, 시작을 기다림」의 행이다. 서버 종료의 `SERVICE_UNAVAILABLE`은 「서비스가 종료 중입니다」인 `BotError`로 답한다. 봇의 삭제는 포지션을 두는 soft 삭제다.

**정지 뒤의 주문**: 봇의 정지, 계좌 정지, 삭제, 서비스 종료가 요청되면, 그리고 실행이 실패로 끝나면(「봇 자동 재시작 정책」의 실패) 감독자가 처리하기 전부터 그 봇의 주문이 닫힌다(막힘이 정정 자신의 발행의 사슬 안에서 들어오면 그 한 건은 이미 나갔고, 꺼낸 취소는 아래 「나가는 것의 판정」대로 어느 때에도 나간다). 주문은 다음 시작에서만 다시 열린다. 실행 루프가 한 스텝의 시그널을 발행한 뒤 세대가 바뀌었거나 주문이 닫혔으면, 그 루프는 대기 액션을 발행하지 않고 `BotStepCompletedEvent`도 내지 않고 끝난다. 실행 루프가 `Exception`으로 끝날 때 정지가 요청됐거나 봇이 정지 중이거나(STOPPING — 예: 전략이 정지의 취소를 다른 예외로 바꿔 올린 경우, #3477) 정지가 이미 끝났으면(STOPPED·DELETED) 상태를 ERROR로 바꾸지 않고 `BotErrorEvent`와 실패의 `BotStepCompletedEvent`도 발행하지 않는다(예외는 경고 로그로만 남긴다). 그래서 정지된 봇이 이 경로로 자동 재시작되지 않고, 정지 중의 그 예외는 「봇 에러」 알림·오류 메시지·재시작 횟수를 남기지 않는다. 주문이 닫힌 스텝은 성공, 시간 초과, 시그널 수 초과의 `BotStepCompletedEvent`와 `BotErrorEvent`를 내지 않고 연속 실패로 세지 않으며, 루프가 실행 간격을 기다리지 않고 끝난다. 그 이벤트를 내는 도중에 주문이 닫혀도 연속 실패로 세지 않는다. 주문이 닫히기 전에 이미 발행된 `OrderRequestEvent`는 이 규칙의 대상이 아니다. 삭제로 가는 봇의 것은 증권사에 나가기 전에 게이트웨이가 거부한다(아래 「나가는 것의 판정」). 알려진 한계: 가상 계좌의 일반 주문은 게이트웨이의 이 판정을 지나지 않는다 — 시세를 기다리던 주문은 삭제의 환수 뒤에 체결되어, 맡을 봇이 없는 가상의 보유를 남길 수 있다(증권사의 호출은 없다). 체결 통보는 그 봇의 전략 인스턴스가 `on_stop`을 받은 뒤에도(정상 정지, 실행의 실패, `on_start`가 실패한 인스턴스) 그 인스턴스의 `on_fill`로 전달되고, 생성자나 묶인 전략의 검사가 실패한 시작에서는 앞 실행의 인스턴스가 받는다(앞 인스턴스가 없으면 — 처음 시작, 전략 교체 뒤의 첫 시작 — 아무도 받지 않는다). 남이 낸 통보의 인스턴스와 실행은 줄에 넣을 때가 아니라 차례가 와서 부를 때 정한다(「예외 격리」). 그래서 정리가 낸 주문 갱신은 봇이 멈춘 뒤나 다음 실행에 닿을 수 있다.

**나가는 것의 판정**: 새 주문과 후속 주문의 발행, 체결과 주문 갱신의 콜백이 넣는 취소와 정정, `on_stop`이 넣은 것의 버림은 한 판정(`src/ante/bot/outbound.py`의 `admit`)을 지나고 그 표는 [bot-outbound.md](../../architecture/generated/bot-outbound.md)에 생성된다. 꺼낸 대기 액션은 발행 직전에 표의 꺼낸 취소와 꺼낸 정정의 행을 지난다. 넣을 때 삭제로 가는 봇에는 쌓지 않고(다음 실행이 없다) 이미 꺼낸 취소는 낸다. 증권사에 주문이나 정정을 내기 직전에는 게이트웨이가 봇 관리자에 물어, 삭제로 가거나 목록에 없는 봇의 것을 버리고 취소는 그대로 낸다(같은 문서의 표 4). 묶음의 앞의 확인이 막힘이면 꺼내지 않으므로 같은 막힘에서 취소가 묶음의 앞이면 대기 액션에 남고 도중이면 나간다. 새 주문을 버리면 그 목록의 남은 시그널도 버린다. 나간 후속 주문은 다른 주문과 같이 룰 엔진과 자금 관리를 거친다. `on_stop` 앞에 있던 대기 액션은 그대로 두고 재시작 대기로 가는 실패도 대기 액션을 둔다. 정지, 계좌 정지, 삭제의 액션 버림 단계(「정지 때의 미체결 주문」의 「순서」)가 그때까지의 것을 버리고, 정지와 계좌 정지에서 그 뒤에 둔 것은 다음 실행에서 나간다. 서비스 종료에서는 발행되지 않은 채 남는다. 정지와 삭제의 열린 주문 취소 단계나 계좌 정지의 정리가 조회한 뒤에 열린 주문은 그 정리가 취소하지 않고 보고에도 들지 않는다. 콜백이나 외부 시그널이 낸 제출이 증권사의 답을 기다리는 동안 봇 정지나 계좌 정지가 오면 그렇게 된다 — 그 주문(스톱지정가와 지정가 모두)은 정지 뒤에도 증권사에 살아 있고, 추적 기록과 예약은 남으며(#3867), 아래 「남은 주문의 다시 취소」가 취소한다. 한계: 계좌가 정지돼 있지 않으면, 요청했지만 아직 증권사로 보내기 시작하지 않은 주문이 정지 뒤에 나간 것은 다시 취소하지 않는다. 보내는 중이던 주문도 서버가 다시 뜨면 같다. 멈춘 봇의 체결 콜백이 낸 후속 주문도 다시 취소하지 않는다. 남는 한계: 삭제로 가는 봇에서 콜백이 넣는 취소와 정정은 넣을 때 버려지고, 삭제의 주문 취소 단계가 열린 주문을 취소한다.

**정지 때의 미체결 주문 (#3049)**: 정지의 정리는 감독자의 단계다(아래 「순서」). 사유별 단계는 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 3, 삭제의 단계는 표 4, 단계마다의 기한은 표 5, 쉬는 봇과 재시작 대기의 정지는 표 7, 재시작 대기로 가는 실패는 표 8이다. 기한을 넘긴 단계는 미완으로 세고 다음 단계로 간다 — 진행 중인 요청은 끊지 않고 늦게 온 결과는 집계에 더하지 않는다. 정리가 끝난 뒤에 봇이 STOPPED가 되고, 기다리던 호출자가 정리 결과와 함께 답을 받는다. 그 표에 없는 것은 다음과 같다.

- 사유 `command`·`telegram`·`approval`·`rule_engine`의 정지는 `stop_bot`(수동 `ante bot stop`, 텔레그램 `/stop`, 결재 `bot_stop`, 규칙의 `BotStopEvent`)이다.
- 실행 중인 봇의 `assign_strategy`는 미체결 주문을 취소한 뒤 다시 시작한다.
- 서버 종료(`stop_all`): 지시된 정지가 정리 중이면 그 남은 단계는 종료의 상한 10초 안에서 계속한다. 잘린 정리가 남긴 주문은 기동 뒤 아래 「남은 주문의 다시 취소」를 따른다. 서버 종료는 열린 주문을 취소하지 않는다 — 스톱지정가도 증권사에 남는다(#3867). 알려진 한계: 종료에서는 알림 서비스가 봇보다 먼저 멈춰, 종료가 끊은 요청의 끝의 알림을 그 자리에서 전송한다. 그 전송이 느리면 종료가 상한 안에서 그만큼 늦는다. 종료가 취소를 확인하지 못하고 남긴 주문의 알림([05](05-notification-events.md))도 같다 — 정리가 끝나면, 늦어도 종료를 시작하고 5초에 내고, 전송은 상한에서 끊겨 그때는 나가지 못할 수 있다. 봇의 정지와 계좌 정지와 삭제는 그 전송을 기다리지 않는다(#3905).
- 대상은 정리를 시작할 때 주문 추적기의 DB에서 그 봇의 `open`·`partially_filled` 주문이다. 주문마다 `OrderCancelEvent(reason="bot_stopped")`(계좌 정지는 `"account_suspended"`)를 발행해 게이트웨이의 취소 경로를 탄다. 부분 체결 주문은 잔량만 취소된다. 가상 계좌의 주문은 추적 기록이 없고 스탑도 받지 않아 정리할 대상이 없다. 요청됐지만 추적 기록이 없는 주문도 빠진다(정지의 알려진 한계). 그중 증권사 제출 호출 도중에 정지된 주문은 게이트웨이가 「주문 접수 여부 미상」의 실패 이벤트와 알림을 내고, 그 실패 이벤트로 예약이 풀리며(다른 주문 실패와 같다), 접수 여부는 사람이 증권사의 주문 내역에서 확인한다(#2598). 증권사 응답을 받은 뒤 제출 이벤트의 처리 도중에 정지된 주문은 게이트웨이가 추적 기록을 마친 뒤 취소를 다시 올리므로(실패 이벤트·알림은 내지 않는다) 이 정리가 그 주문을 찾아 취소하고, 그 예약은 정지의 회수에서 유지되다가 그 취소가 반영될 때 풀린다(#3406). 그 기록 도중에 한 번 더 취소되면 기록이 빠질 수 있다(알려진 한계). 정지가 끊지 않은 제출 중인 매수는 추적 기록이 생기기 전에는 취소의 대상이 아니지만 예약은 정지의 회수에서 남는다([treasury/03-treasury-model.md](../treasury/03-treasury-model.md) 「취소/실패」).
- 스톱지정가는 열린 지정가와 같이 다룬다(#3867): 주문마다 차례로 취소를 요청하고, 취소가 증권사에 닿기 전에는 발동할 수 있다.
- 취소 요청이 돌아온 뒤 추적기의 상태가 `cancelled`면 취소, 아니면 실패로 센다. 취소 요청이 구독자의 취소나, 예외도 취소도 아닌 끝으로 끝나면 추적기의 상태로 세고 다음 주문으로 간다. 프로세스를 끝내는 것과 제 코루틴의 닫힘은 그대로 올라간다. 정리 자신의 취소는 정리를 끝낸다. 실패(브로커가 `False`를 돌려주거나 예외를 낸 경우)는 정지를 실패시키지 않는다. 그 주문은 열린 채 남고 체결은 폴링이 반영한다. 정리는 실패한 취소를 다시 내지 않고, 이미 멈춘 봇을 다시 멈춰도 그 정지는 취소를 내지 않는다. 남은 주문은 아래 「남은 주문의 다시 취소」가 다시 취소한다. 장이 끝나 증권사에서 사라진 스톱지정가도 추적기에 열려 있으면 취소를 내고, 거부되면 실패로 센다. 취소한 주문에 취소 접수 전의 체결이 있으면 늦은 체결로 반영된다([broker-adapter/18-fill-recovery.md](../broker-adapter/18-fill-recovery.md) §6.3).
- 재기동 뒤 쉬는 봇의 정지는 취소를 내지 않고 성공한다. `server_restart`로 쉬는 봇의 주문이 증권사에 남아 있으면 취소가 닿는 길은 넷이다: 계좌 정지, 봇 삭제, 봇을 시작한 뒤 정지, 증권사에서 직접(#3867). 계좌가 이미 정지돼 있으면 다시 정지해도 그 요청은 취소를 내지 않는다 — 남은 주문은 아래 「남은 주문의 다시 취소」가 정지된 동안 다시 취소한다.
- 정지 명령은 취소 요청과 브로커의 응답까지(단계의 기한 안에서) 마친 뒤 돌아온다. 체결 확인은 기다리지 않는다. 계좌 정지는 예외다(아래 「계좌 정지」).
- 순서: 정지의 단계(표 3) 뒤에 STOPPED와 `BotStoppedEvent`, 그 뒤 「봇 중지」 알림이다. 실행 끝냄은 전략의 `on_stop`과 시그널 채널 닫기를 함께 하고, 액션 버림은 전략의 대기 액션(아직 발행되지 않은 취소·정정)을 버린다. 단계가 예외로 끝나면 실패로 세고 다음 단계로 간다. 실패나 미완이 있으면 「봇 정리 미완 — 직접 확인 필요」 알림을 더한다. 정지에서 삭제로 이으면 그 알림은 정지의 끝에서 내지 않고 삭제의 끝(삭제가 멈춘 때 포함)에서 한 번 낸다. 알림은 취소한 주문 수·취소에 실패한 주문의 수·예외로 끝난 정리 단계의 수(있을 때만 따로 한 줄, bot 05)를 적고, 열린 주문의 조회가 실패했으면 그 사실(직접 확인 필요)을 적는다. 텔레그램 `/stop`은 알림 대신 같은 내용을 응답에 적는다. 계좌 정지와 서버 종료로 멈춘 봇의 「봇 중지」 알림은 `중지 완료`만 적는다. 알려진 한계: 정지 중에 바라는 상태를 바꾼 요청(시작·재개, 삭제, 시작을 기다리는 정지나 서버 종료의 정지에 온 정지와 계좌 정지)은 정지가 끝날 때의 「봇 중지」 알림의 있고 없음과 본문, 멈춘 사유를 제 사유로 바꾼다. 남은 정리의 단계는 처음 정지의 것대로다. 그래서 텔레그램 `/stop`의 정지 중에 삭제나 시작이 오면 「봇 중지」 알림이 나가고, 다른 정지가 오면 나가지 않는다.
- 실행 중이거나 정지 중인 봇의 삭제는 정지와 삭제의 정리를 한 정리로 센다. 주문의 끝의 상태는 마지막으로 열린 주문의 조회에 성공한 취소 단계가 정한다: 취소한 주문 수와 단계의 실패와 미완은 더하고, 취소 실패·조회 실패·건너뜀은 조회에 성공한 삭제의 취소 단계의 값으로 둔다. 삭제의 취소 단계가 조회에 실패했거나 예외로 끝나면 취소 실패와 건너뜀은 앞의 값을 두고, 조회 실패는 더하지 않는다 — 앞이나 그 단계에 조회 실패가 있으면 한 건이다. 그 단계가 기한을 넘기면 미완만 더한다.
- 기한을 넘겨 버려진 열린 주문 취소가 늦게 끝날 때 그 사이에 봇의 다음 실행이 시작됐으면 아무 주문도 취소하지 않는다(실행의 번호로 가른다). 봇이 멈춘 채면 늦은 취소는 끝까지 돈다.
- 한 주문에 취소 요청은 동시에 하나다. `BotManager`의 정리(봇 정지·삭제·계좌 정지)는 취소를 낼 때 같은 진행 중 집합을 지나고, 그 집합은 발행부터 결과 조회까지를 덮는다. 다른 정리가 취소 중인 주문은 건너뛰고 「취소하지 않고 남긴 열린 주문: N건 (다른 정리가 취소 중이거나 실행·삭제 중인 봇)」으로 적는다(수동 정지에는 그 경합에서만 나온다). 삭제는 예외다: 다른 정리가 취소 중인 주문을 만나면 그 취소가 끝나기를 한 번 기다린 뒤 다시 보고, 아직 열려 있으면 자기 취소를 낸다(그때 또 다른 정리가 취소 중이면 건너뛴다). 그 대가로 삭제는 주문당 최악으로 브로커의 취소 응답을 두 번(다른 정리의 것과 자기 것), 만난 것이 다시 낸 취소면 세 번(그것과 맡은 취소와 자기 것) 기다린다. 취소 한 번의 최대 시간은 어댑터가 정한다([broker-adapter/10 「오퍼레이션별 기본값」](../broker-adapter/10-commission-info.md#에러-처리-및-재시도)). 취소를 내기 직전에 추적기를 다시 읽어 열린 주문(`open`·`partially_filled`)이 아니면 내지 않는다. 봇의 정지나 계좌의 정리가 만난 것이 다시 낸 취소이면, 건너뛴 것으로 세고 자기 취소를 그 작업에 맡긴다(사유와 건너뛸 조건까지). 나가 있던 취소로 주문이 끝나지 않으면 맡은 취소를 곧바로 보통의 취소로 낸다. 둘 이상 맡겼으면 하나라도 유효할 때 한 번 낸다. 대가: 그 주문은 나가 있던 요청의 답이 늦거나 없는 때에만 그 요청의 남은 시간만큼 늦을 수 있다(기본값에서 요청 하나의 제한 10초, 바디가 둘인 스톱지정가는 20초 안). 맡긴 정리는 다음 주문을 그만큼 일찍 시도하므로, 그때 증권사가 아직 거부하면 그 다음 주문은 다음 회차가 거둔다. 삭제는 기다린 만큼 취소 단계의 기한을 먼저 써서 멈출 수 있다 — 예산은 환수되지 않고, 다시 삭제하면 끝난다. 맡은 취소가 종료의 상한 안에 끝나지 않으면 주문이 열린 채 서버가 꺼지고, 다시 뜬 뒤 아래 「남은 주문의 다시 취소」가 잇는다. 삭제는 위의 규칙대로 한 번 기다린 뒤 스스로 내고, 기다린 것이 다시 낸 취소였으면 그 뒤에 이어 나간 맡은 취소도 한 번 기다린다.
- 삭제는 예산 환수 직전에 추적기를 다시 읽어, 그 봇의 열린 주문이 남았거나 읽지 못하면 환수하지 않고 멈춘다. 증권사에 제출을 시작해 추적 기록이 끝나기 전의 주문도 열린 주문으로 센다. 알려진 한계: 추적 기록의 저장이 실패한 주문은 세지 않는다 — 증권사에 열린 채 남아도 환수와 삭제가 끝날 수 있다. 정지가 끊어 접수 여부 미상으로 끝난 제출은 세지 않는다(#2998). 남은 주문의 멈춤은 그 주문이 닫혀야 다시 삭제로 끝난다. 대가: 증권사 연결이 돌아오지 않으면 취소도 만료도 되지 않아 그 봇과 계좌를 지울 수 없고, 지난 주문도 반영하지 않은 체결이 있으면 그 반영 뒤에야 만료된다.
- **계좌 정지**: `AccountSuspendedEvent`를 받으면 봇 관리자는 그 계좌의 봇마다 감독자에 계좌 정지를 넣고, 봇들이 가라앉기를 기다리는 뒤의 태스크를 띄운 뒤 봇의 정지를 기다리지 않고 돌아온다. 감독자는 그때까지의 대기 액션을 곧바로 버리고(삭제로 가는 봇은 삭제의 정리가 버린다), 쉬는 봇에서는 그것만 한다. 열린 주문은 계좌의 정리에 맡긴다. 실행 중이거나 재시작 대기인 봇은 예약을 회수한 뒤 STOPPED가 된다(사유 `account_suspended`). 스톱지정가는 봇들이 가라앉기를 기다리는 동안에도 발동할 수 있다(#3867). 한 봇의 처리가 예외로 끝나도 다른 봇과 아래 정리는 계속된다.
- 계좌 정지의 열린 주문 취소는 봇들이 가라앉은 뒤 계좌마다 하나인 백그라운드 정리가 한다. 봇 관리자가 소유하고 기한이 없어, 증권사가 응답하지 않으면 결과 알림이 늦다. 정리는 그 계좌의 열린 주문을 추적기 DB에서 읽고, 주문의 봇이 실행 중이면 건너뛰고, 나머지(어느 봇에도 없는 주문 포함)에 취소를 낸다. 끝나면 계좌당 한 건 `NotificationEvent(title="계좌 정지 — 주문 정리 결과", category="system")`를 낸다. 본문은 계좌 ID와 위의 정리 결과 줄이고, 실패·조회 실패·건너뜀이 있으면 `warning`, 아니면 `info`다. 모두 0이고 조회 실패도 없으면 내지 않는다.
- 정리가 도는 중에 같은 계좌의 정지가 다시 오면 새 정리를 띄우지 않고 지금의 정리가 끝난 뒤 한 번 더 돈다. 여러 번 겹쳐도 한 번이다. 정리가 예상 밖 예외로 끝나면 예외 로그와 critical 알림 「계좌 정지 — 주문 정리 실패, 직접 확인 필요」 한 건을 낸다. 서버 종료(`stop_all`)는 진행 중인 정리를 취소하고 기다린다.

**남은 주문의 다시 취소 (#3957)**: 정지가 취소하기로 한 주문은 취소되거나 끝날 때까지 봇 관리자의 뒤의 작업(`src/ante/bot/leftover_orders.py`)이 다시 취소한다. 정지가 남기기로 한 주문과 다시 실행된 봇의 주문은 건드리지 않는다. 대상은 회차마다 추적기의 열린 주문과 봇의 상태에서 다시 셈하고, 정의는 `src/ante/bot/lifecycle.py`의 함수 하나다.

| 봇의 상태 | 다시 취소하는 주문 |
|---|---|
| 실행 중, 정지 중, 재시작 대기, 삭제 중 | 없음 |
| 정지로 쉼(사유의 단계에 열린 주문의 취소가 있거나 사유가 `account_suspended`) | 그 정지의 의도를 저장할 때 추적에 열려 있던 주문과, 그때 증권사로 보내는 중이던 주문 |
| 쉬는데 계좌가 정지돼 있음(사유를 보지 않는다) | 그 봇의 모든 열린 주문 |
| 삭제가 멈춤, 감독자의 결함으로 닫힌 채 멈춤 | 그 봇의 모든 열린 주문 |
| 돈 적이 없음, 사유가 `server_restart`나 `shutdown`, 바라는 상태가 실행인 채 쉼 | 없음 |

- 목록에 없는 봇의 주문은 저장된 바라는 상태의 행을 같은 함수로 읽는다. 행이 삭제면 모든 열린 주문이고, 행이 없으면 없다. 계좌가 정지돼 있으면 모두다.
- 60초마다 계좌별로 한 줄로 돌고 한 번에 주문 하나를 취소한다. 앞 회차가 끝나지 않은 계좌는 건너뛴다. 새로 대상이 된 봇은 그 회차에 적어만 두고, 60초가 지난 뒤의 회차부터 취소한다(재기동 뒤의 첫 회차도 같다). 그래서 첫 번째는 보통 정지에서 1분에서 2분 사이다. 같은 계좌의 다른 정지가 돌고 있으면 그 뒤다.
- 그 계좌에 정지 중이나 삭제 중인 봇이 있거나 계좌의 정리가 돌고 있으면 비킨다. 주문마다 보내기 직전에 상태를 다시 묻고, 대상이 아니면 보내지 않는다.
- 다시 내는 취소는 한 번만 보내고 실패를 차단기에 적지 않는다([broker-adapter/10](../broker-adapter/10-commission-info.md#에러-처리-및-재시도)). 이어지는 동안과 끝의 알림은 [05](05-notification-events.md)에 있다. 다시 낸 취소의 실패는 「주문 취소 실패」 알림과 전략의 통보를 내지 않는다.
- 정지가 취소하기로 한 주문은 시계가 아니라 주문으로 정한다. 봇이 다시 돈 뒤의 첫 정지가 그 의도를 저장하는 자리에서 열려 있던 주문과 보내는 중이던 주문을 메모리에 두고, 그때까지 추적에 적힌 마지막 주문의 ID를 `bot_desired.updated_at`에 때와 함께 적는다. 정리 중에 이어 온 재개와 정지는 이 목록을 넓히지 않는다. 재기동 뒤에는 추적에 적힌 차례로 그 주문까지의 열린 주문이 대상이다. 그 뒤에 적힌 그 봇의 주문이 하나라도 있으면(끝난 주문도 센다) 대상이 없다. 마지막 주문이 적혀 있지 않거나(옛 버전이 저장한 것, 서버의 종료 중에 온 정지) 추적에 없어도 같다. 계좌가 정지된 봇, 삭제가 멈춘 봇은 이것을 보지 않는다.
- 날을 넘긴 주문은 뺀다. 만료가 끝낸다([broker-adapter/18 §8](../broker-adapter/18-fill-recovery.md#8-eod-만료)).
- 서버 종료(`stop_all`)는 이 작업을 멈춘다. 다른 정리의 취소를 맡았거나 맡을 수 있는 회차만, 맡은 취소까지 종료의 상한 10초 안에서 내게 둔다. 종료를 시작할 때 정지가 취소하기로 한 주문이 그 뒤에도 열려 있으면 종료마다 한 번 알린다. 목록에 없는 봇에서는 이 작업이 다시 취소하던 주문만 센다. 한계: 기동 뒤 아직 다시 취소하지 않은 그 봇의 주문은 세지 않는다. 그 봇의 계좌가 활성화돼 대상에서 빠진 직후에 종료하면 그 주문까지 세어 알릴 수 있다. 멈춘 삭제를 스스로 잇지는 않는다. 주문이 취소되면 다시 삭제할 수 있다.
- 대가: 증권사에서 이미 끝났지만 추적에는 열린 주문에 하루의 끝까지 1분마다 취소가 나가고 거부된다. 정지 뒤에 낸 후속 주문은 계좌가 정지돼 있지 않으면 처음의 정리가 보았더라도 다시 취소하지 않는다. 정지의 의도나 실행의 의도를 저장하지 못한 채 서버가 다시 뜨면 저장된 옛 행을 따른다. 실행의 의도가 저장되지 않았거나 늦은 정지의 저장이 그것을 덮었고 다시 돈 뒤 접수된 주문이 없으면, 앞의 정지가 취소하기로 했던 주문을 재기동 뒤 이어서 취소할 수 있다. 봇을 다시 시작하거나 `server_restart`로 쉬던 봇의 계좌를 활성화하면 남은 주문을 그만 취소한다. 알린 기억과 끝의 셈은 메모리에만 있어, 서버를 다시 띄우면 알림이 처음부터다.

**근거**:
- NautilusTrader는 INITIALIZED/RUNNING/STOPPED/DEGRADED/FAULTING/DISPOSED 6단계
- Ante는 6단계 — DELETED 상태를 추가하여 삭제된 봇의 상태를 명시적으로 구분
- STOPPING 상태로 graceful shutdown 지원

### BotConfig

> 소스: `src/ante/bot/config.py`

필드: [`BotConfig`](../../architecture/generated/dataclass-fields.md#botconfig) (코드에서 생성된다).

**스텝당 시그널 수 상한**: 실행 중에 `max_signals_per_step`을 초과하면 그 스텝의 시그널을 모두 거부하고 스텝 결과 이벤트(`signal_overflow`)만 낸다. 이때 수집한 대기 액션 가운데 취소는 스텝 결과 이벤트보다 먼저 발행하고, 정정은 발행하지 않고 버린다(버린 건수는 경고 로그). 취소·정정은 시그널의 수에 들지 않는다. 시간 초과와 함께 연속 3회에 닿으면 실행의 실패로 끝나 「봇 자동 재시작 정책」을 따른다

**제거된 필드**:
- `bot_type`: Bot은 trading_mode를 직접 알지 못한다. Account의 `trading_mode`(LIVE/VIRTUAL)에 따라 ContextFactory가 실행 경로를 결정한다.
- `exchange`: Account의 속성이다. 봇이 독립적으로 exchange를 가지면 Account와 불일치할 수 있으므로 제거. 필요 시 `AccountService.get(account_id).exchange`로 조회한다.
- `virtual_initial_balance`: 가상 자금은 Account 레벨에서 관리한다.

**실행 간격 제한**: `interval_seconds`는 `MIN_INTERVAL_SECONDS`(10초) 이상 `MAX_INTERVAL_SECONDS`(3600초) 이하여야 한다. 범위 밖이면 `ValueError` 발생. `validate_interval()` 함수로 검증.

### Bot 클래스

> 소스: `src/ante/bot/bot.py`

공개 메서드: `src/ante/bot/bot.py`의 `Bot`(시그니처와 설명은 소스의 독스트링이 정본이다).

**설계 근거**:

1. **Bot은 구체 클래스 (ABC 아닌)**
   - 실제로 실행 루프는 동일 — 차이는 StrategyContext에 주입되는 DataProvider와 PortfolioView

2. **Signal → OrderRequestEvent 변환은 Bot의 책임**
   - 전략은 Signal만 반환 (시스템 이벤트를 모름)
   - Bot이 Signal을 EventBus 이벤트로 변환하여 발행
   - 이로써 전략 코드가 EventBus에 의존하지 않음

3. **OrderAction → EventBus 이벤트 변환 (`_publish_actions`)**
   - 실행 루프에서 주문이 열린 채 성공한 스텝 뒤에 `StrategyContext._drain_actions()`로 주문 취소/정정 액션(앞 스텝에서 남은 것 포함)을 수집한다. 시그널 수 초과로 거부된 스텝은 위 「스텝당 시그널 수 상한」을 따른다. 시간 초과로 끝난 스텝 뒤에는 수집하지 않는다
   - `action == "cancel"` → `OrderCancelEvent`, `action == "modify"` → `OrderModifyEvent`로 변환하여 발행
   - **modify v1=price-only (#2391)**: Bot은 `OrderModifyEvent`를 발행만 하며(`action.quantity or 0.0`로 수량을 접음 — `0.0`=price-only 미지정), broker-level 정정 v1은 `open` 주문의 가격 정정(수량 불변)을 지원한다. 룰/Gateway fail-closed 통과 시 `OrderModifyExecutedEvent` → Bot이 `on_order_update` status=`modified`로 전략에 통보한다. 고급 케이스(수량변경 등)는 fail-closed 거부되므로 그 경우 `cancel` 후 재주문으로 대체한다(후속 #2393).

4. **체결 통보 전달 (`on_order_filled`)**
   - Bot이 EventBus에서 OrderFilledEvent를 구독
   - 자기 bot_id인 이벤트만 필터링하여 전략의 `on_fill()`에 전달. 남이 낸 체결은 봇의 줄에 넣고 돌아온다(「예외 격리」)
   - 전략은 dict로만 받으므로 EventBus 이벤트 타입에 의존하지 않음

5. **주기적 루프 (interval_seconds)**
   - 타임프레임별 호출 주기는 봇 설정으로 관리
   - 1분봉 전략: 60초, 5분봉: 300초, 일봉: 장 마감 후 1회
   - 전략은 호출 주기를 모르고, 호출될 때마다 판단만 수행

### BotManager

> 소스: `src/ante/bot/manager.py`

공개 메서드: `src/ante/bot/manager.py`의 `BotManager`(시그니처와 설명은 소스의 독스트링이 정본이다).

`create_bot`: 봇 생성. ctx가 주입되면 그대로 사용하고, None이면 context_factory로 자동 생성. 순서: 스냅샷·컨텍스트 준비 → DB 저장 → 봇 목록 등록 + 이벤트 구독 → `accepts_external_signals=True`이면 시그널 키 자동 발급. DB 저장까지(스냅샷·컨텍스트 준비 포함)가 예외·취소로 끝나면 봇을 목록에 넣지 않고, 이 호출이 만든 스냅샷과 이 호출이 context_factory로 만든 컨텍스트의 VirtualExecutor 등록을 정리한 뒤 그 예외를 올린다(스냅샷 삭제가 실패하면 그 디렉터리는 남는다 — 03-07). 시그널 키 발급이 실패하면 봇은 목록·DB에 남고 키만 없다(`rotate_signal_key`로 발급). DB 쓰기가 실패를 알렸는데 행이 기록됐다면, 그 행은 목록에 없고 다음 부팅 복원이 `created`로 되살리며 그 전에 같은 서버에서 같은 id로 다시 만들면 그 행을 덮는다. `bot_id`가 메모리에 있거나, 같은 id의 생성이 진행 중이거나(그 생성이 끝날 때까지 — 성공·예외·취소 모두), `deleted` 행으로 남아 있으면 `BotAlreadyExistsError`(`BOT_ALREADY_EXISTS`) — 삭제한 id는 다시 쓸 수 없다(보유·이력 귀속). 같은 `strategy_id`의 RUNNING·STOPPING 봇이 있으면 `BotStrategyAlreadyRunningError`. **봇 ID 형식 (#3270)**: 새 봇 ID는 `^[a-zA-Z0-9_-]{3,30}$`(영문·숫자·밑줄·하이픈 3~30자)이어야 하며, 어기거나 비었으면 스냅샷·DB·예산·시그널 키를 건드리기 전에 `InvalidBotIdError`(`VALIDATION_ERROR`)로 거부한다. IPC `bot.create`·CLI `bot create`·결재 `bot_create`(요청·재상신 때도)가 같은 규칙이다. 이미 저장된 봇(복원·`update_bot`)에는 적용하지 않는다.

**`account_id` 불변 정책 (#2282)**: 봇의 `account_id`는 생성 후 변경할 수 없다. treasury 예산은 옛 account 아래에 할당되고, broker credential도 옛 account에 바인딩되며, 포지션 격리도 account-bound이므로, `account_id`를 변경하면 이 자원들이 새 account로 재배치되지 않아 불일치가 발생한다. 단일 사용자 홈서버에서 복잡한 re-isolation(예산 이전·credential 재바인딩·포지션 마이그레이션)을 구현하는 대신, `account_id`를 `update_bot`의 불변 필드로 제약한다(YAGNI 안전 기본). 변경이 필요하면 봇을 삭제한 뒤 **새 `bot_id`로** 다시 만든다. 이는 Account의 불변 필드(`exchange`/`currency`/`trading_mode`/`broker_type`, `AccountImmutableFieldError`) 정책과 정합한다([account/04-account-service.md](../account/04-account-service.md) 참조). `_save_bot_config`의 UPSERT가 `account_id` 컬럼을 갱신하는 것(#2274, create/load 경로 persistence 일관성)은 그대로 유지되며, 제약은 `update_bot` ingress에서만 적용된다.

**명령은 멱등한 의도다**: `start_bot`·`resume_bot`은 실행, `stop_bot`은 정지, `delete_bot`은 삭제의 의도를 그 봇의 감독자에 넣고 답을 기다린다. 단계마다의 답은 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 7이다. `BOT_NOT_FOUND`는 `BotNotFoundError`다. 서버 종료 중에 관리자에 닿은 시작의 `SERVICE_UNAVAILABLE`은 「서비스가 종료 중입니다」인 `BotError`다(IPC `bot.start`의 응답은 `BOT_STATE_CONFLICT`). 재시작 대기(표시 ERROR)인 봇의 시작과 재개는 오류 메시지도 지운다. 감독자가 닫힌 봇의 요청은 모두 거부된다 — 서버 종료로 닫혔으면 「서비스가 종료 중입니다」인 `BotError`, 결함으로 닫혔으면 「지금 상태에서 받을 수 없는 요청입니다」인 `BotStateConflict`다. 감독자가 결함으로 닫히면 보이는 상태는 앞의 값과 관계없이 오류다. 설정 수정과 전략 교체·배정의 거부는 아래 「전략 교체」가 정한다. `stop_bot`과 `delete_bot`은 정리의 결과(`StopCleanup`)를 돌려준다. 받아들여진 시작과 재개는 전략의 생성자나 `on_start`가 실패해도 성공으로 답한다 — 그 실패는 그 실행의 실패다. 「봇 시작」을 내는 시작(bot 05의 트리거)이면 그 이벤트와 알림이 「봇 에러」보다 먼저 나간다.

`delete_bot`: DB 레코드 삭제는 상태 변경·목록 제거보다 먼저다. 삭제의 멈춤과 멈춘 봇의 시작·정지·다시 삭제의 답은 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 4와 표 7이다. 멈춘 삭제는 「삭제가 끝나지 않은 봇입니다 — 다시 삭제하세요」인 `BotStateConflict`로 답하고, 봇은 목록에 남는다. 다시 삭제하기 전에 기한을 넘긴 저장이 늦게 성공하면 삭제는 끝난 것으로 맞춰지고 봇은 목록과 감독자의 등록에서 빠진다 — 그 뒤의 다시 삭제는 `BOT_NOT_FOUND`다. 다시 삭제가 도는 사이의 옛 저장의 성공은 버린다. 삭제의 의도는 저장되어 다시 뜨면 처음 단계부터 이어 가고, 다시 삭제도 처음 단계부터 돈다. 다시 삭제는 그 의도도 다시 저장한다.

**멈춘 사유 (`stop_reason`)**: 봇 정보(`get_info`)의 `stop_reason`은 감독자가 가진 멈춘 사유다. 값과 `null`인 때는 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 6과 표 9다. `telegram`은 텔레그램 `/stop`, `restart_exhausted`는 자동 재시작을 끈 봇의 실패를 포함하고, `shutdown`은 실행 중에 서버의 종료를 맞은 봇, `server_restart`는 아래 「부팅 복원」이다. 바라는 상태와 사유(`shutdown` 밖)는 그것을 바꾼 전이의 다른 효과 뒤, 호출자에의 답 앞에서 기한 5초 안에 DB에 저장된다(재시작 횟수와 오류 메시지는 저장하지 않는다). 실패나 기한 초과는 오류 로그만 남기고, 삭제의 저장이면 「봇 삭제 기록 실패」 알림(bot 05)도 낸다. 알려진 한계: 저장이 닿기 전에 서버가 멈추면 그 앞의 값으로 복원된다 — 종료의 총 상한에 잘린 종료 중의 정지는 `server_restart`로, 처음 시작한 봇은 `created`로 보이고, 쉬는 봇의 삭제는 첫 단계가 저장보다 먼저 돌아 그 의도가 남지 않는다.

**부팅 복원 (#2813)**: 서버 부팅 때 `restore_bots`가 `deleted`가 아닌 봇 행을 메모리에 읽어 들인다.
- 복원된 봇의 상태는 DB의 `status`와 관계없이 행마다 저장된 바라는 상태로 정한다(서버가 정지된 동안의 `running`·`stopping`은 stale이다). 저장이 없으면 돈 적 없는 명령의 정지로 읽고, 돈 적이 없는 봇은 바라는 상태와 관계없이 `created`(멈춘 사유 `null`)다 — 결과는 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 6 「생성됨」·「정지됨」·「서버 재시작 뒤」다.
- 전략은 `create_bot`과 같은 순서로 준비한다(아래 「전략 교체」). 삭제가 적힌 행은 준비하지 않고, 설정을 읽지 못하면 기본값으로 세워 삭제를 이어 간다. 삭제된 계좌의 행은 건너뛰고, 정지된 계좌의 행은 복원한다.
- 복원은 아래 「전략 배정 규칙」을 검사하지 않는다 — 채택되지 않았거나 폐기된 전략에 이미 묶인 봇도 복원된다.
- 형식 규칙(#3270) 이전에 저장된 봇 ID도 그대로 복원한다. 다만 스냅샷 경로가 `strategies/.running/` 바로 아래가 아닌 ID(빈 값·`.`·`..`·경로 구분자 포함)는 스냅샷 생성이 실패하므로 아래처럼 그 행만 건너뛴다(03-07).
- 한 행의 준비가 실패하면(전략 없음·로드 실패·계좌 없음·설정 손상 등) 그 행만 경고 로그를 남기고 건너뛴다. 건너뛴 행은 스냅샷·이벤트 구독·봇 목록에 흔적을 남기지 않는다(스냅샷 삭제가 실패하면 그 디렉터리는 남는다 — 03-07). 그 밖의 예외는 부팅을 멈춘다.
- 복원은 봇을 시작하지 않는다. 이어 가는 삭제 밖에서는 전략별 룰 적재·시그널 키 발급·예산 변경·`bots` 행 쓰기를 하지 않고, 실행이 저장된 봇은 바라는 상태의 표에 서버 재시작을 쓴다. 복원이 끝나면 정지된 계좌마다 위 「계좌 정지」의 주문 정리를 한 번 띄우고 기다리지 않는다. `auto_start`는 읽지 않는다 — 서버 재시작 뒤 봇을 자동으로 시작하지 않는다. 사람이나 Agent가 `bot start`로 시작한다. 스톱지정가는 증권사에 남아 있고 주문 추적기가 이어받는다(#3867).

**전략 교체 (#2838)**: `assign_strategy`·`change_strategy`·`update_bot`(`strategy_id` 변경)은 봇 설정의 전략 ID와 봇이 실행하는 전략 클래스를 함께 바꾼다. 새 전략은 봇을 건드리기 전에 `create_bot`과 같은 순서로 준비한다 — 레지스트리 조회 → 등록된 파일에서 로드 → 계좌 exchange 호환 검증 → 스냅샷 생성 → 스냅샷에서 로드. 준비가 실패하면 봇의 상태·전략 ID·실행 코드·DB가 바뀌지 않고, 실행 중이던 봇은 옛 전략으로 계속 돈다. 중지한 뒤 DB 저장이 실패하면(`update_bot`은 예산 갱신이 실패해도) 전략 ID와 실행 코드를 옛 것으로 되돌리고 봇을 정지 상태로 둔다. 되돌리기 전에 봇이 그 사이 다시 시작됐으면 되돌리지 않고 원래 오류를 올린다. 이때 봇은 새 전략 ID와 그 실행 코드로 돌고, DB는 저장 실패면 옛 ID, 예산 갱신 실패면 새 ID로 남는다. 전략을 바꾸지 않는 `update_bot`은 같은 실패에 봇이 다시 시작됐어도 설정을 되돌린다(그 사이 다른 수정이 끼었으면 되돌리지 않는다). 배정의 재시작에서 새 전략의 생성자나 `on_start`가 실패해도 배정은 성공으로 답하고, 그 실패는 새 전략에 묶인 봇의 실행의 실패다(「봇 자동 재시작 정책」). 같은 봇의 포지션·가상 포트폴리오는 교체 뒤에도 그대로이며 새 전략이 `ctx`로 본다. 새 실행을 시작할 때(`Bot.begin_run`) 봇에 묶인 전략 ID와 `config.strategy_id`가 다르면 전략을 만들지 않고 `BotError`를 내고, 그 실패는 그 실행의 실패다. 설정 수정과 교체·배정의 다시 묶기는 감독자의 편집 구간에서 쉬는 봇(삭제 중 아님)에만 한다 — 실행 중·정지 중·재시작 대기(표시 ERROR)인 봇의 `update_bot`과 `change_strategy`, 정지 중·재시작 대기인 봇의 `assign_strategy`는 `BotStateConflict`(`BOT_STATE_CONFLICT`)다. 편집의 기한은 30초다. 넘기면 「편집이 기한 30초를 넘김 — 반영 여부 확인 필요」, 편집이 안에서 취소로 끝나면 「편집이 중단됨 — 반영 여부 확인 필요」인 `BotStateConflict`로 답하고, 감독자는 다음 일로 넘어간다(기한을 넘긴 쓰기는 끊지 않는다. 삭제가 끝난 봇의 행은 고치지 않는다). 실행 중인 봇의 `assign_strategy`는 정지의 의도와 답 → 편집 → 실행의 의도로 하고, 그 사이에 다른 의도가 들어왔으면 다시 시작하지 않는다. 편집이 실패로 끝나면(기한, 안에서의 취소, 저장 실패) 봇은 정지된 채 남고 다시 시작하지 않는다. 봇의 실행 안(감독자의 문맥)에서 부른 그 봇의 `assign_strategy`는 정지도 키 폐기도 없이 `BotStateConflict`로 거부한다. 알려진 한계: 기한을 넘긴 배정의 편집이 늦게 끝나면 그 배정의 키 정리와 재시작은 하지 않는다.

**정지의 `on_stop` 실패 (#2697)**: 전략의 `on_stop`이 예외를 내도 정지는 끝나고 성공으로 답한다 — 그 예외는 오류 로그(「on_stop 실패 — 정지는 마친다」)로만 남는다. 실행 중인 봇의 `assign_strategy`도 새 전략으로 다시 시작한다. 계좌 정지(`AccountSuspendedEvent`)는 한 봇의 `on_stop`이 실패해도 같은 계좌의 나머지 실행 중인 봇을 계속 멈춘다.

**버려지는 전략 인스턴스의 `on_stop` (#2596)**: 실행이 끝날 때마다(정지, 실패, 삭제, 서버 종료) 감독자가 그 실행의 전략 인스턴스에 `on_stop`을 한 번 부른다. 그 밖에 인스턴스를 버리는 자리도 그 인스턴스의 `on_stop`을 부른다 — `Bot`의 두 곳이다: 새 실행을 시작하는 `Bot.begin_run`은 묶인 전략의 검사를 통과한 뒤 새 인스턴스를 만들기 직전에만, 전략 교체의 `Bot.rebind_strategy`는 실행 중·정지 중 거부 뒤 인스턴스를 비우기 직전에만 부른다(`Bot.begin_run`은 그 밖에 새 인스턴스의 `on_start`가 실패한 직후에도 그 인스턴스에 부른다 — 아래). 그래서 거부되는 시작·재개·교체는 `on_stop`을 부르지 않는다. 한 인스턴스에 많아야 한 번이다 — 정지로 이미 `on_stop`을 받은 인스턴스에는 다시 부르지 않고, 버리기에서 받은 인스턴스는 뒤이은 정지에서 다시 받지 않는다(새 인스턴스의 생성자가 실패해 옛 인스턴스가 남아도 같다). 생성자가 실패한 실행에는 그 실행의 인스턴스가 없어 그 실행의 끝은 `on_stop`을 부르지 않고, 앞의 인스턴스도 다시 받지 않는다. `on_start`가 실패한 인스턴스는 그 실패(그 실행의 끝)에서 곧바로 `on_stop`을 받는다. 그래서 다시 시작하지 않고 끝나는 길(삭제, 서버 종료, 재시작 대기나 한도 소진 뒤의 정지, 계좌 정지)에서도 받고, 뒤이은 버리기와 닫힌 채 멈춤의 정리는 다시 부르지 않는다. 버리기에서 `on_stop`이 낸 예외는 오류 로그(「on_stop 실패 — 옛 전략 인스턴스를 버린다」)로만 남기고 재시작·재개·교체를 계속한다. `on_stop`을 부르는 모든 자리(실행의 끝과 버리기)의 대기 액션은 위 「나가는 것의 판정」을 따른다. 전략 교체에서도 앞에 있던 대기 액션(옛 전략의 것)은 남아 새 전략의 스텝 뒤에 수집될 때 함께 다뤄진다. 교체 뒤 DB 저장이 실패해 옛 전략으로 되돌려도 버린 인스턴스는 다시 쓰이지 않고, 다음 시작이 새 인스턴스를 만든다. 버리는 순간 옛 인스턴스의 `on_fill`이 진행 중이면 그 콜백은 `on_stop` 뒤에 끝날 수 있고, `on_stop`은 동기 함수라 시간 제한이 없다(정상 정지와 같다).

**설계 근거**:

1. **봇 유형 차이는 StrategyContext 주입으로 해결**
   - LIVE 계좌 봇: 실제 계좌 연동 PortfolioView (Treasury + Trade 경유)
   - VIRTUAL 계좌 봇: 가상 자금 PortfolioView (Treasury(잔고) + Trade(포지션) 경유 — 실전과 같은 정본)
   - DataProvider는 동일 — VIRTUAL 계좌도 실시간 시세 데이터를 사용

2. **봇 생성 시 계좌 검증**
   - Account 존재 및 상태(active) 확인
   - Strategy.meta.exchange와 Account.exchange 호환성 검증
   - Account가 정지(suspended) 상태이면 `AccountSuspendedError` 발생
   - 봇의 시작(`start_bot`)·재개(`resume_bot`)·실행 중이던 봇의 `assign_strategy` 재시작도 계좌가 정지면 같은 `AccountSuspendedError`(메시지 `정지된 계좌 '<account_id>'의 봇은 시작할 수 없습니다: <bot_id>`)로 거부한다. 계좌 서비스가 주입되지 않은 BotManager는 계좌를 조회하지 않고, 받은 계좌 정지 이벤트로만 거부한다(서버의 조립은 언제나 주입한다)
   - 계좌의 정지 해제(`AccountActivatedEvent`)는 봇을 다시 시작하지 않는다 — 해제 뒤의 시작·재개는 따로 요청한다

3. **체결 통보 구독은 BotManager가 관리**
   - Bot 생성 시 EventBus 구독 등록, 삭제 시 해제
   - Bot이 직접 EventBus를 구독/해제하지 않음 → 생명주기 관리 일원화

4. **봇 설정 영속화 (SQLite)**
   - 봇 설정을 DB에 저장하여 이력 관리

### 봇 유형별 차이: LIVE vs VIRTUAL (Account.trading_mode 기준)

| 측면 | LIVE 계좌 봇 | VIRTUAL 계좌 봇 |
|------|-------------|----------------|
| PortfolioView | Treasury(잔고) + Trade(포지션) 경유 | VirtualPortfolioView, Treasury(잔고) + Trade(포지션) 경유 |
| 주문 처리 | OrderRequestEvent → RuleEngine → BrokerAdapter → 실제 주문 | OrderRequestEvent → RuleEngine → VirtualExecutor → 가상 체결 |
| 데이터 | 실시간 시세 (API Gateway 경유) | 실시간 시세 (동일) |
| 자금 | Treasury에서 할당받은 실제 자금 | Treasury에서 할당받은 가상 자금(봇 예산) |
| 체결 | BrokerAdapter가 실제 체결 후 OrderFilledEvent 발행 | VirtualExecutor가 즉시 체결 → FillApplier direct 적용(outbox 포함) 후 OrderFilledEvent 발행. 봇의 보유를 넘는 매도는 실패 종결(`virtual_insufficient_holdings`) |
| 브로커 접근 | `AccountService.get_broker(account_id)` | — (VirtualExecutor 사용) |
| 예산 접근 | `TreasuryManager.get(account_id)` | `TreasuryManager.get(account_id)` |

**근거**:
- 전략 입장에서는 LIVE/VIRTUAL 구분 없이 동일한 StrategyContext API 사용

### SQLite 스키마

테이블 정의: [`bots`](../../architecture/generated/db-schema.md#bots), [`bot_desired`](../../architecture/generated/db-schema.md#bot_desired) (코드의 DDL에서 생성된다).

- `bots.account_id`: 소속 계좌 ID
- `bots.config_json`: BotConfig 직렬화
- `bots.auto_start`: 쓰이지 않는 열(쓰는 코드가 없어 항상 0이다, 위 「부팅 복원」)

### 봇 실행 흐름 (전체)

```
사용자: CLI에서 봇 생성 + 전략 로드 + 활성화
  ↓  (CLI: IPC를 통해 서버 프로세스에 위임 → `docs/specs/ipc/ipc.md` 참조)
BotManager.create_bot(config, strategy_cls, ctx?)
  → Account 존재 및 상태(active) 확인
  → Strategy.meta.exchange와 Account.exchange 호환성 검증
  → 스냅샷·컨텍스트 준비 (위 `create_bot`)
  → DB에 봇 설정 저장 (account_id 포함)
  → Bot 인스턴스 생성 + 이벤트 구독 등록 (체결/주문상태/외부시그널)
  → accepts_external_signals=True이면 시그널 키 자동 발급
  ↓
BotManager.start_bot(bot_id) → 감독자에 실행의 의도
  → bot.begin_run()
    → Strategy(ctx) 인스턴스화
    → strategy.on_start() 호출
    → asyncio.Task로 실행 루프 시작
  → BotStartedEvent 발행
  ↓
[주기적 루프]
  → step_context 구성 (timestamp, portfolio, balance)
  → strategy.on_step(step_context) 호출
  → signals: list[Signal] 반환
  → Signal → OrderRequestEvent 변환 + EventBus 발행
  → ctx._drain_actions() → OrderCancelEvent/OrderModifyEvent 발행
  → asyncio.sleep(interval_seconds)
  ↓
[체결 시]
  → OrderFilledEvent 수신
  → bot.on_order_filled() → strategy.on_fill() 호출 (남이 낸 체결이면 봇의 줄에서)
  ↓
[봇 중지 시] BotManager.stop_bot(bot_id) → 감독자에 정지의 의도
  → 관문 닫기 + Task 취소 → strategy.on_stop() 호출
  → 열린 주문 취소 → 예약 회수
  → STOPPED → BotStoppedEvent 발행 → 정리 결과로 답
```

직접 DB 수정으로 봇 status나 signal key를 바꾸면 `_bots`, 실행 task, EventBus 구독,
외부 signal channel이 어긋나므로 허용하지 않는다. 예외는 하나다: v0.12.0에서 지웠던 ID로 다시
만들어 `deleted`로 남은 행의 `status`만 서버를 멈추고 백업한 뒤 [안내서](../../../guide/migration.md)의 길로 고친다 — 시그널 키와 다른 봇에는 적용하지 않는다.

`start`의 계좌 프리셋 필수 인증정보 사전 검증, `BotError` → state conflict 매핑,
`bot.start`/`bot.stop` audit action 이름, `{"bot": ...}` envelope는 모두 CLI/IPC
계약에서 가져온다.

`bot remove`는 예외적으로 서버 실행 중에는 런타임 IPC, 서버 정지 상태에서는
바라는 상태의 표에 삭제의 의도만 적는 접수를 허용한다. 다음 기동이 서버 실행 중의 삭제의 단계를 모두
밟는다(위 「부팅 복원」) — 그때까지 시그널 키와 예산이 남는다. 이미 삭제가 접수된 봇의
삭제는 같은 접수로 답하고, 없는 봇과 삭제가 끝난 봇은 `BOT_NOT_FOUND`다. 알려진 한계: 서버가
떠 있는가는 쓰기 전에 한 번만 본다 — 그 사이에 뜬 서버가 바라는 상태를 다시 저장하면
접수가 덮여 봇은 정지된 채 남는다(스스로 시작하지 않으며, 다시 삭제하면 된다).

### 외부 시그널 채널

> 참조: [strategy/README.md](../strategy/README.md) 전략 운용 방식, 외부 시그널 채널

아웃소싱/하이브리드 전략을 위해, 외부 에이전트와 봇 사이에 **CLI 파이프 기반 양방향 시그널 채널**을 제공한다.

**시그널 키 생명주기**:
```
create_bot(config)
  → 전략의 meta.accepts_external_signals 확인
    ├─ True  → signal_key 발급 + DB 저장 + 출력
    └─ False → signal_key 없음
  ↓
[운영 중]
  → rotate_signal_key(bot_id) — 키 갱신 (↓ 채널 teardown enforcement)
  → assign_strategy / change_strategy / update_bot(strategy_id) — 새 전략이 받지 않으면 signal_key 폐기; 받는 전략이고 지금 전략이 받지 않으면 다시 묶기 전에 signal_key 폐기, 받는 → 받는은 그대로 (발급 없음 — ↓ 전략 교체와 시그널 키)
  ↓
remove_bot(bot_id)
  → signal_key 폐기
```

**전략 배정 규칙 (#2839)**: 봇에 전략을 새로 묶는 경로 — `create_bot`(IPC `bot.create`·결재 `bot_create`)과 `assign_strategy`·`change_strategy`·`update_bot`(`strategy_id` 변경) — 는 전략의 상태와 계좌의 거래 모드를 본다. 폐기된(`archived`) 전략은 어느 계좌에서든 `StrategyNotAdoptedError`(`STRATEGY_NOT_ADOPTED`, state_conflict, 「폐기된 전략은 봇에 배정할 수 없습니다: {id}」)로 거부한다. 계좌의 `trading_mode`가 `virtual`이면 등록만 된(`registered`) 전략도 받고, 그 밖의 계좌(실전)는 채택된(`adopted`) 전략만 받는다 — 아니면 같은 코드로 「전략이 adopted 상태가 아닙니다: {id} ({status})」. 실전 계좌에서 전략의 레지스트리 기록이 없어도 거부한다. 판정 축은 `bot_create` 전결과 같다. 계좌 서비스가 주입되지 않은 관리자는 가상으로 본다(서버의 조립은 언제나 주입한다). 검사는 `create_bot`에서 스냅샷·DB 저장 전, 교체에서 스냅샷 생성 전에 한다 — 거부되면 봇·스냅샷·DB가 바뀌지 않는다. 이미 묶인 봇의 부팅 복원·시작·정지·삭제·예산 변경, 같은 `strategy_id`로의 `update_bot`은 검사하지 않는다. 결재 경로는 실행 전에 같은 전략의 채택을 따로 검증한다(문구·오류 표현은 결재 쪽 그대로).

**전략 교체와 시그널 키 (#2873)**: `assign_strategy`·`change_strategy`·`update_bot`(`strategy_id` 변경)은 새로 묶은 전략 클래스의 `meta.accepts_external_signals`가 참이 아니면(`meta`나 그 속성이 없어도) 그 봇의 시그널 키를 폐기한다 — `create_bot`·`rotate_signal_key`와 같은 판정이다. 받는 전략으로 바꿀 때는 키를 발급하지 않는다. 이때 지금 묶인(교체 전) 전략 클래스가 같은 판정으로 받지 않으면 그 봇에 남은 키를 폐기한다(#3384) — 받지 않는 전략에는 발급 경로가 없어 그 키는 낡은 키다. 받는 전략끼리의 교체(같은 전략의 새 버전 포함)는 키를 그대로 둔다. 이 폐기는 전략의 준비(조회·로드·거래소 검사) 뒤, 다시 묶기 전에 한다 — `assign_strategy`는 실행 중인 봇의 정지보다도 앞이다. 그래서 준비가 실패한 교체는 키를 건드리지 않고, 그 뒤에 교체가 거부되거나 되돌려져도 지운 키는 되살리지 않는다. 이 폐기가 실패하면 그 예외를 올리고 교체를 시작하지 않는다(전략·상태·DB가 그대로다). 키가 없는 봇은 `rotate_signal_key`(CLI `bot signal-key --rotate`)로 키를 받는다. 받지 않는 전략으로 바꿀 때의 폐기는 교체의 저장이 끝난 뒤에 한다 — `update_bot`은 예산 갱신까지 끝난 뒤, `assign_strategy`는 재시작 단계의 뒤이고 재시작이 거부돼도 폐기한다. 그래서 받지 않는 전략으로의 교체가 저장이나 예산 갱신의 실패로 되돌려지면 키를 그대로 둔다. 폐기가 실패하면 그 예외를 올린다. 이때 봇은 새 전략에 묶인 채(DB 포함, 배정의 재시작이 성공했으면 실행 중) 남고 키도 남는다 — 받지 않는 전략에 묶인 봇 위의 남은 키는 `signal.connect` 핸드셰이크가 봇의 전략이 외부 시그널을 받는지 다시 보므로 연결에 쓰이지 않는다. `assign_strategy`의 재시작이 거부됐으면 그 거부의 예외를 올리고, 폐기의 실패는 경고 로그로만 남긴다(키의 값은 찍지 않는다). 삭제와 겹쳐도 키는 폐기된다. 받지 않는 전략으로 바꿀 때의 폐기는 시그널 채널을 끊지 않는다 — `change_strategy`·`update_bot`은 실행 중인 봇을 거부하고 `assign_strategy`는 먼저 봇을 중지해 채널이 `bot_stopped`로 끊긴다. 교체의 응답·결재의 실행 결과·이벤트에 더하는 것은 없다. 알려진 한계: 받지 않는 전략에 묶인 봇에 남은 키(#2873 전에 받지 않는 전략으로 바뀐 봇, 위의 폐기 실패)는 다음에 받는 전략으로 바꿀 때 그 폐기가 성공하면 사라진다. #3384 전에 이미 받는 전략으로 되돌린 봇의 옛 키는 여전히 통한다 — `bot signal-key --rotate`로 옛 키를 대체한다. 두 폐기는 전략 클래스의 메타로 판정하므로 재발급의 판정(메타가 없으면 등록부에서 다시 읽는다)과 갈릴 수 있다. `assign_strategy`의 교체 전 판정은 편집 구간 밖에서 하므로, 같은 봇의 다른 교체와 겹치면 그 결과를 보지 못할 수 있다.

**시그널 키 SQLite 스키마**:
테이블 정의: [`signal_keys`](../../architecture/generated/db-schema.md#signal_keys) (코드의 DDL에서 생성된다).

- `signal_keys.key_id`: "sk_" + 32자 hex (128-bit entropy)
- `signal_keys.bot_id`: 1 봇 = 1 키

**CLI 파이프 채널 동작**:

```bash
ante signal connect --key sk_a1b2c3d4
```

1. 키 유효성 검증 → 바인딩된 bot_id 확인
2. 봇의 전략이 `accepts_external_signals=True`인지 확인
3. 봇이 RUNNING 상태인지 확인
4. 양방향 JSON Lines 스트림 수립 (stdin/stdout)
   - 표준 입력에 리다이렉트한 파일(`< signals.jsonl`)은 파이프와 같이 읽고, 파일이 끝나면 송신 쪽을 닫는다.
   - 표준 입력을 읽을 수 없으면(닫혀 있거나 `/dev/null`) 입력을 중계하지 않고 받기 전용으로 남는다 — 송신 쪽을 닫지 않고, 그동안 표준 출력으로의 전달은 계속되며, 채널은 데몬이 닫거나 프로세스가 끝날 때까지 열려 있다. `/dev/null`에서는 표준 오류에 이벤트 루프의 예외 기록이 남을 수 있다.

**채널이 봇에 전달하는 이벤트**:
- 외부 → Ante: `{"type": "signal", ...}` → ExternalSignalEvent 발행 → `on_data()` 호출
- 외부 → Ante: `{"type": "query", "method": "positions"}` → StrategyContext 경유 조회 → 결과 반환
- 외부 → Ante: `{"type": "ping"}` → `{"type": "pong"}` 응답 (연결 상태 확인)

**채널이 외부에 전달하는 이벤트**:
- Ante → 외부: 체결 통보 (`{"type": "fill", ...}`)
- Ante → 외부: 주문 상태 변경 (`{"type": "order_update", ...}`)
- Ante → 외부: 데이터 조회 응답 (`{"type": "result", ...}`)

**`on_external_signal()` 구현**:

Bot이 ExternalSignalEvent를 수신하면:
1. `event.bot_id`가 자기 것인지 확인
2. 전략의 `meta.accepts_external_signals` 확인 (이중 검증)
3. 봇이 RUNNING인지 확인. 아니면 「외부 시그널 거부」 경고 로그를 남기고 버린다
4. `_signal_lock`을 얻은 뒤 다시 확인. 봇이 RUNNING이 아니거나 시그널이 이 핸들러에 들어온 뒤 다시 시작됐으면(쥔 실행이 지금의 실행이 아니면) 같은 경고 로그를 남기고 버린다
5. `strategy.on_data(event.data)` 호출
6. 반환된 Signal을 `_publish_signals()`로 발행
7. 체결/상태 변경 시 채널을 통해 외부에 통보

### 채널 teardown enforcement (#2334)

> wire/transport 세부(3-phase upgrade, 1:1 framing, `closed.reason` vocab 등)는 [ipc.md](../ipc/ipc.md) streaming 절이 SSOT다. 본 절은 채널 생명주기 **계약**만 정의한다.

**`SignalChannelRegistry`**: 데몬에 상주하는 활성 채널 레지스트리. `bot_id → {session_id → ChannelHandle}` 구조로 활성 시그널 채널을 추적하며, `rotate_signal_key`/`delete_bot`/봇 상태 전이/데몬 shutdown이 봇 단위로 채널을 강제 종료(`close_bot(bot_id, reason)` / `close_all(reason)`)할 수 있게 한다. 데몬 부팅 시 단일 인스턴스를 BotManager·IPC 서버에 공유 주입한다(미사용 환경은 None 허용).

**단일 active connect 정책**: 본 릴리스는 **bot_id당 동시 active 시그널 채널 1개**만 허용한다. 같은 봇에 대한 두 번째 `signal connect` 핸드셰이크는 stable code **`BOT_SIGNAL_CHANNEL_BUSY`**로 거부된다(동시 same-bot 구독의 fan-out·dedup 경합 클래스 제거). 레지스트리는 미래 multi-connect 대비 `session_id` 키를 유지하되, 정책은 현 릴리스에서 single로 잠근다. (코드 분류 SSOT는 [error-taxonomy.md](../contracts/error-taxonomy.md).)

**teardown 트리거**: 오직 rotate/delete만 거는 대신, **봇이 RUNNING을 이탈하는 모든 경로**를 단일 메커니즘으로 덮는다.

| 트리거 | 메커니즘 | `closed.reason` |
|--------|----------|------------------|
| 키 회전 | `rotate_signal_key` — DB rotate **커밋 성공 직후** `close_bot(bot_id, "rotated")`. ROLLBACK 시 teardown 안 함(옛 키 유효) | `rotated` |
| 봇 삭제 | `delete_bot` — 감독자가 삭제의 의도를 받는 걸음에서 정지와 정리 **전**에 `close_bot(bot_id, "deleted")`(채널이 dead ctx를 pump하지 않도록) | `deleted` |
| 봇 RUNNING 이탈(graceful stop·자율 ERROR·account-suspend·rule-engine stop·auto-restart·`stop_all`) | 실행이 끝나는 걸음(정지의 실행 끝냄, 실행의 실패)에서 감독자의 효과가 `close_bot(bot_id, "bot_stopped")` | `bot_stopped` |
| 데몬 shutdown | shutdown sweep에서 봇 stop·DB close **이전에** `close_all("draining")`(channels-before-bots-before-db 불변) | `draining` |

- teardown hook은 **BotManager 계층**(rotate 메서드·감독자의 효과)에만 둔다. pure-DB primitive(`SignalKeyManager.rotate/revoke`)에는 두지 않는다.

**rotate→teardown 정밀 보장**: rotate 커밋이 active signal 처리 중에 발생해도 in-flight `strategy.on_data` 체인을 mid-chain cancel하면 전략 상태가 손상된다. 따라서 보장을 다음과 같이 정밀화한다.

1. teardown은 먼저 `accepting=False`를 set하여 이후 inbound signal admit을 거부한다.
2. in-flight publish/`on_data` span은 shield되어 완료된다(mid-chain cancel 금지).
3. 결과 보장 = **"커밋 후 NEW signal은 admit되지 않으며, 옛 키로 진입한 in-flight signal은 최대 1개(at-most-one)까지 정상 완료된다"** — **"in-flight signal abort"가 아니다.** 연결은 키를 키의 쓰기와 같은 줄에서 읽고 그 걸음에서 채널을 등록하므로, 재발급·삭제·정지와 겹친 연결은 거부되거나 닫힌다. 즉 rotate/delete 직후 새 주문을 유발하는 신규 시그널 주입은 불가능하고, 키 교체에서는 옛 키로 이미 진입한 trailing signal 1개와 그에 따른 trailing fill만 관측될 수 있다. 삭제는 실행 중인 봇이면 정지를 거치므로, 진입한 `on_data`는 끝까지 실행되지만 그것이 돌려준 시그널은 주문 요청으로 발행되지 않는다(위 「정지 뒤의 주문」). 정상 완료되는 1건은 이미 `on_data`를 시작한 시그널이다. `_signal_lock`을 기다리던 시그널은 봇이 RUNNING을 떠났거나 다시 시작됐으면 버려진다(위 「봇 상태 머신」). 송신자가 받는 ack는 처리 여부를 뜻하지 않는다.

### 예외 격리 (D-003)

각 Bot은 별도 `asyncio.Task`로 실행되므로, 한 봇에서 예외가 발생해도 다른 봇에 영향을 주지 않는다.

- 실행 루프 안에서 예외가 나면 해당 봇만 실행의 실패로 끝나 「봇 자동 재시작 정책」을 따른다(재시작 대기면 `ERROR`). 단, `Exception`이 닿을 때 정지가 요청됐거나 봇이 정지 중(STOPPING)이거나 정지가 끝났으면(STOPPED·DELETED), 또는 옛 세대의 루프면 상태를 바꾸지 않고 이벤트도 내지 않으며 경고 로그만 남긴다(「봇 상태 머신」, 「정지 뒤의 주문」)
- `BotErrorEvent`를 발행하여 알림 트리거
- 다른 봇의 Task는 독립적으로 계속 실행
- `CancelledError`는 재발생시켜 정상 정지의 흐름 유지

**훅의 줄 (#3983)**: 봇이 스스로 낸 이벤트의 훅은 그 자리에서 돈다. 남이 낸 이벤트의 `on_fill`과 `on_order_update`는 봇마다의 줄 둘에서 온 차례로 돌고, 낸 쪽은 기다리지 않는다. 훅을 시간으로 끊지 않는다. 정지는 줄을 기다리지도 취소하지도 않는다.

- 줄의 일 하나는 훅과 그 후속 주문의 발행이고 제 태스크에서 돈다. 어떻게 끝나든 그 일만 끝나고 다음 것이 돈다. 프로세스를 끝내는 것은 그대로 올라간다.
- 차례가 왔을 때 전략 인스턴스가 없으면 버리고 경고 로그를 남긴다.
- 재시작은 `on_order_update`의 줄만 새로 연다. 도는 일은 끊지 않고 두고, 뒤에 든 갱신은 온 차례대로 새 줄에서 돈다.
- 삭제는 도는 전략의 코드만 끊는다. 후속 주문을 보내는 중이면 끊지 않는다. 줄에 남은 것은 로그를 남기고 버린다.
- 서버의 종료는 줄에 남은 것을 버리고 도는 일을 봇의 다른 태스크와 같은 상한 안에서 거둔다.
- 줄의 일이 120초를 넘기면 끊지 않고 알린다([05](05-notification-events.md)).
- 알려진 한계: 끝나지 않는 `on_fill`은 그 봇의 다음 `on_fill`을 삭제나 서버의 재시작까지 막는다. 끝나지 않는 `on_order_update`는 정리가 낸 뒤의 갱신을 봇의 재시작까지 막는다. 기다림 없이 계산만 하는 전략의 코드는 서버 전체를 세운다.
- 알려진 한계: 줄에서 기다리는 사이에 정지의 요청이나 삭제로 때가 바뀌면 그 후속 주문은 「나가는 것의 판정」의 표대로 버려진다. 체결이 발행됨으로 적힌 뒤 훅이 불리기 전에 서버가 꺼지면 전략은 그 통보를 받지 못한다(보유와 정산은 맞다).
- 알려진 한계: 취소를 무시하는 훅과, 후속 주문을 내는 도중에 그 자리에서 불려 끝나지 않는 `on_order_update`는 삭제가 끊지 못한다. 스스로 끝나거나 서버가 꺼질 때까지 남는다. 삭제는 막히지 않고, 아직 내지 않은 후속 주문은 나가지 않는다.

### 봇 자동 재시작 정책

감독자가 실행의 실패(예외, 전략에서 올라온 취소, 묶인 전략의 검사나 생성자나 `on_start`의 실패, 시간 초과·시그널 초과의 연속 한도)를 받아 재시작 정책을 판정한다. 실패는 `BotErrorEvent`와 「봇 에러」 알림을 낸다.

**정책**:
- `auto_restart`가 참이고 시도가 `max_restart_attempts`회 안이면 재시작 대기(표시 ERROR)로 가고, 쿨다운(`restart_cooldown_seconds`) 뒤 다시 시작한다. 재시작 횟수와 오류 메시지는 남고 「봇 시작」 이벤트와 알림은 없다
- 한도를 다 썼거나 `auto_restart`가 거짓이면 `BotRestartExhaustedEvent`와 「봇 재시작 한도 소진」 알림 뒤 정지의 정리(사유 `restart_exhausted`)를 거쳐 STOPPED가 된다. 두 갈래는 [bot-lifecycle.md](../../architecture/generated/bot-lifecycle.md)의 표 8이다
- 재시작 성공 후 `cooldown × max_restart_attempts`초 동안 정상 운행하면 카운터 리셋
- 재시작 대기 중의 시작·재개와 정지의 답은 표 7의 「재시작 대기」의 행이다. 정지는 예약된 재시작을 취소한다
- `get_restart_count(bot_id)` — 현재 재시작 시도 횟수 조회
