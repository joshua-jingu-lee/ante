# Notification Adapter 모듈 세부 설계

> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/notification/` 을 참조하세요.

> 참조: [architecture.md](../../architecture/README.md) 알림, [event-catalog.md](../../architecture/generated/event-catalog.md#notificationevent) NotificationEvent

## 개요

Notification Adapter는 **`NotificationEvent`를 외부 알림 채널로 전달하는 모듈**이다.
초기 구현은 텔레그램을 지원하며, 알림 채널은 모듈화하여 향후 교체·추가 가능하게 설계한다.

**핵심 원칙: 메시지 생성은 각 모듈, 발송은 Notification 모듈**

각 모듈(bot, trade, broker 등)이 알림 메시지를 직접 작성하여 `NotificationEvent`로 발행한다. NotificationService는 이벤트를 수신하여 레벨 필터링, 중복 억제, 발송만 담당한다. Notification 모듈은 메시지 내용을 알 필요가 없다.

**주요 기능**:
- **NotificationAdapter ABC**: 채널별 구현체의 표준 계약
- **TelegramAdapter**: 텔레그램 봇 API 기반 알림 발송. 레벨별 이모지 자동 부여
- **NotificationService**: `NotificationEvent` 구독 → 필터링 → 발송
- **알림 레벨**: critical / error / warning / info — 레벨별 필터링
- **무음 시간대**: `notification.quiet_hours` 설정으로 비긴급 알림 억제
- **알림 중복 억제**: dedup_window 기반 동일 메시지 억제
- **TelegramCommandReceiver**: 텔레그램 봇 명령 수신 (양방향 통신)

## 설계 결정

### NotificationEvent 인터페이스

각 모듈이 발행하는 알림 이벤트의 표준 인터페이스. 모듈은 순수 텍스트만 작성하며, 이모지와 Markdown 서식은 TelegramAdapter가 level 기반으로 자동 부여한다.

```python
NotificationEvent(
    level="error",              # 알림 레벨 (필수): critical / error / warning / info
    title="봇 에러",             # 짧은 제목 (필수)
    message="봇 bot-001에서...", # 본문 (필수)
    category="bot",             # 도메인 (필터링/이력 조회용)
)
```

알림 레벨의 값: `src/ante/notification/base.py`의 `NotificationLevel`(소스가 정본이다). 레벨별 이모지: `src/ante/notification/telegram.py`의 `LEVEL_EMOJI`(소스가 정본이다). 레벨별 용도는 아래 「알림 트리거 전체 목록」이 정한다.

### NotificationAdapter ABC

공개 메서드: `src/ante/notification/base.py`의 `NotificationAdapter`(시그니처와 설명은 소스의 독스트링이 정본이다).

구현: `src/ante/notification/base.py`, `src/ante/notification/telegram.py`

TelegramAdapter와 TelegramCommandReceiver가 텔레그램으로 보내는 모든 HTTP 요청(sendMessage·answerCallbackQuery·getUpdates)은 전체 5초 제한을 쓰며, 넘으면 재시도 없이 실패로 끝난다. 알림 전송이면 텔레그램에 실제로 전달됐는지는 알 수 없고 실패로 보아 False를 반환하며, 로그에 보낸 본문의 첫 줄(제목 줄 — 이모지·강조 기호 포함) 앞 80자가 남는다. 요청 실패 로그에는 예외의 종류와 봇 토큰을 가린 메시지가 남는다(로깅 §민감값 취급). TelegramAdapter·TelegramCommandReceiver 모듈의 로그에서 가리는 것은 요청 주소 꼴(`/bot<토큰>`)에 든 봇 토큰과, 요청을 보내는 네 자리(sendMessage·answerCallbackQuery·getUpdates·수신기 회신)가 직접 아는 토큰 값이다. 그 밖의 자리에서 주소 꼴 없이 토큰 값만 든 예외는 가리지 않는다(알려진 한계). 로거는 가린 것이 있는 메시지와 예외만 가린 텍스트로 바꿔 넘기므로, 예외를 가린 레코드에 한해 JSONL 로그 파일에 `exc` 필드(트레이스백·fingerprint)가 실리지 않는다.

TelegramAdapter의 sendMessage가 응답 상태 429를 받고 응답 본문의 `parameters.retry_after`가 양의 유한 숫자(bool 제외)이면, 어댑터는 그 초가 지날 때까지 sendMessage 요청을 보내지 않는다. 그동안 불린 알림 전송은 요청 없이 경고 로그를 남기고 False를 반환한다. 어댑터는 이 대기가 끝나는 시각(`ante.core.clock.monotonic()` 기준)을 읽기 속성 `resume_at`으로 알린다. 상태가 429가 아니거나 `retry_after`가 없거나 양의 유한 숫자가 아니면 대기하지 않는다. answerCallbackQuery·getUpdates·수신기 회신은 이 대기를 따르지 않는다. `parse_mode`를 붙여 보낸 알림이 상태 400과, 소문자로 바꾸면 `can't parse entities`가 드는 오류 설명을 받으면(서식 오류) 같은 본문·같은 버튼으로 `parse_mode`만 빼고 한 번 다시 보낸다. 그 재전송이 실패해도 다시 보내지 않는다. 그 밖의 400은 지금처럼 실패로 끝난다. 응답 상태가 200이 아닌 알림 전송의 실패 로그에는 상태 코드와 제목 줄에 더해 텔레그램의 오류 설명(`description`)과, 응답에 있으면 `retry_after`가 남고, 그 로그에서도 봇 토큰은 가린다. answerCallbackQuery·getUpdates·수신기 회신도 응답 상태가 200이 아니면 — getUpdates는 상태 200이고 본문이 객체이지만 그 `ok`가 참이 아닐 때도 — 어느 요청인지, 상태 코드, 오류 설명과, 응답에 있으면 `retry_after`를 담은 경고 로그를 남기고(봇 토큰은 가린다), 그 실패 응답은 알림 전송의 대기를 만들지 않는다. 이 실패 응답의 본문을 읽다 오류가 나면 이 경고 대신 연결 실패 때와 같은 경고를 남기며, 그 경고에는 어느 요청인지와 봇 토큰을 가린 오류의 종류·메시지가 담기고 상태 코드와 오류 설명은 담기지 않는다. 그렇게 실패하면 getUpdates는 빈 목록, answerCallbackQuery는 False를 돌려준다.

### NotificationService — 발송 + 필터링 + 이력

NotificationService는 `NotificationEvent`만 구독하여 발송한다. 개별 이벤트(BotErrorEvent 등)는 구독하지 않는다.

생성자 인자: `src/ante/notification/service.py`의 `NotificationService.__init__`(시그니처와 설명은 소스의 독스트링이 정본이다).

공개 메서드: `src/ante/notification/service.py`의 `NotificationService`(시그니처와 설명은 소스의 독스트링이 정본이다).

구현: `src/ante/notification/service.py`

### 런타임 알림 설정

알림 설정의 SSOT는 Config의 `dynamic_config`다. NotificationService는 시작 시
아래 키를 읽고, 이후 `ConfigChangedEvent`를 통해 재시작 없이 갱신한다.

| 키 | 값 | 동작 |
|----|----|------|
| `notification.telegram_enabled` | `"true"` / `"false"` | `false`이면 CRITICAL 외 알림을 발송하지 않는다. Telegram 시크릿이 존재하면 서비스는 계속 살아 있어 런타임 재활성화와 CRITICAL 발송 경로를 유지한다 |
| `notification.min_level` | `"critical"` / `"error"` / `"warning"` / `"info"` | 최소 발송 레벨. 낮은 우선순위 알림은 발송하지 않는다 |
| `notification.quiet_hours` | `"23:00-07:00"` 또는 빈 값 | 지정 시간대에는 CRITICAL 외 알림을 발송하지 않는다. 시각은 호스트의 시간대와 무관하게 한국 시간(KST)으로 판정한다. 이 시간대에 막힌 알림은 나중에 보내지 않는다. 빈 값은 비활성화, invalid 형식은 경고 후 비활성화로 처리한다 |

배포 메모: Docker 이미지는 `TZ=Asia/Seoul`을 정하지만 네이티브 서비스 파일(`deploy/ante.service`,
`deploy/com.ante.plist`) 자체는 시간대를 정하지 않으므로 프로세스의 시간대는 환경 파일이나 호스트의
설정을 따른다. 그 시간대가 한국 시간이 아니던 설치에서는 무음 시간대의 판정이 이 규칙으로 옮겨 간다.

세부 알림 정책 키(`notification.telegram_level`, `notification.on_fill`,
`notification.fill_alert`, `notification.daily_report`)는 1.0 계약에 포함하지 않는다.
체결 알림만 끄기, 일일 리포트만 켜기 같은 정책은 후속 스펙에서 별도 정의한다.

`TELEGRAM_BOT_TOKEN` 또는 `TELEGRAM_CHAT_ID`가 없거나 빈 문자열이면 Telegram 어댑터를
생성할 수 없으므로 NotificationService를 생성하지 않고 서버 부팅은 계속한다.
CRITICAL 알림은 `telegram_enabled=false`, `min_level`, `quiet_hours`, dedup을 모두
우회하여 항상 발송한다.

NotificationService가 구독한 뒤 발행된 알림은 (아래의 정지 뒤를 빼고) 큐에 들어가고, 발행자는
전송을 기다리지 않고 돌아온다. 전송은 백그라운드 작업자 하나가 하므로 알림이 발행 시점보다 늦게
나갈 수 있다. 큐는 CRITICAL 줄과 그 밖의 줄 둘이다. 작업자는 CRITICAL 줄이 비어 있지 않으면 그
맨 앞을, 비어 있으면 그 밖의 줄의 맨 앞을 보내고, 보낸 뒤 그 줄에서 꺼내되 전송 뒤 어댑터의 속도
제한 대기 시각(`resume_at`)이 전송 전과 달라졌으면(그 전송이 429와 대기 시간을 받았으면) 꺼내지 않아
그 알림이 그 줄의 맨 앞에 남는다. 그래서 CRITICAL은
먼저 들어온 CRITICAL들의 뒤, 그 밖의 알림들의 앞에서 나가고, 각 줄 안에서는 발행 순서대로
나간다. 작업자는 보내는 중인 한 건이 끝난 뒤에 다음 것을 고르므로 CRITICAL도 보내는 중인 그
한 건을 앞지르지 않는다. 어댑터가 알린 대기 시각이 아직 오지 않았으면 작업자는 그 시각이 지날
때까지 자고 나서 다음 것을 고른다. 대기하는 동안 발행된 알림은
레벨과 상관없이 줄에 남고, 대기가 끝나면 같은 규칙으로 다시 고르므로 대기 중에 들어온 CRITICAL이
429를 받은 그 밖의 알림보다 먼저 나간다. 발행자는 이 대기를 기다리지 않는다. 서버 기동 중에는 IPC 서버가 뜰 때까지 큐에 쌓기만 하고, 그 뒤 같은 규칙으로 보낸다. 쌓는 중이 아니면 알림을 줄에 붙인 뒤 작업자가 없거나 끝났을 때 다시 띄운다.
레벨·무음 시간대·중복 억제 판정은 큐에 넣을 때가 아니라 전송할 때 평소대로 한다. 종료 시에는
남은 알림의 전송을 최대 5초 기다리고, 그때까지 보내지 못한 알림은 버린다. 그 유예 동안 작업자가
살아 있을 때 발행된 알림은 줄의 뒤에 붙어 유예 안에 보내지거나 버려진다. `stop`이 시작된 뒤
작업자가 없거나 끝났을 때 발행된 알림은 큐에 넣지 않고 그 자리에서 보내며, 이때는 발행자가
전송을 기다린다. 다만 어댑터가 속도 제한 대기 중이면 그 자리 전송은 기다리지 않고 요청 없이
실패한다. 종료가 시작될 때 속도 제한 대기가 종료 유예보다 길게 남아 있으면 작업자는 유예 뒤
취소되고, 429를 받은 알림을 포함해 남은 알림은 버린다. 대기가 유예 안에 끝나면 작업자가 깨어 남은
알림의 전송을 이어 가고, 유예가 끝날 때까지 보내지 못한 알림은 버린다. 기동이 예외로
끝나면(취소는 제외) 쌓인 알림의 전송을 시작해 종료 시와
같은 최대 5초 안에서 전송을 시도하고, 그때까지 보내지 못한 알림은 버린 뒤 원래의 예외로 끝난다.
알려진 한계: CRITICAL이 잇달아 들어오면 그 밖의 알림은 그만큼 밀린다. 큐에는 길이 상한이 없어,
텔레그램 전송이 오래 실패하고 알림이 계속 발행되면 큐가 자랄 수 있다. 실패한 전송은 중복 억제의
기준이 되지 않으므로(§알림 중복 억제) 그동안 속도 제한 대기 중이 아니면 같은 알림도 발행마다 작업자를
최대 5초(서식 오류를 평문으로 다시 보내면 10초)씩 쓸 수 있다.

### 알림 트리거 전체 목록

각 알림의 메시지 생성 책임은 해당 모듈에 있다. 아래는 전체 알림 목록과 담당 모듈의 매핑이다.

| 트리거 | 담당 모듈 | 레벨 | category |
|--------|----------|------|----------|
| 거래 상태 변경 (킬 스위치) | account (AccountService) | CRITICAL | system |
| 포지션 불일치 | broker (Reconciler) | CRITICAL | broker |
| 봇 에러 | bot (감독자의 실행기) | ERROR | bot |
| 봇 재시작 한도 소진 | bot (감독자의 실행기) | ERROR | bot |
| 봇 감독자 결함 — 닫힌 채 멈춤 (한 번의 정리에 실패가 있으면 제목은 「봇 감독자 결함 — 정리 실패, 직접 확인 필요」) | bot (감독자의 실행기) | ERROR | bot |
| 주문 취소 실패 | trade (TradeRecorder) | ERROR | trade |
| 체결의 발행기가 끝나 다시 띄움 (이어지면 6시간마다) | trade (FillOutboxPublisher) | ERROR | system |
| 전략의 훅이 끝나지 않음 — 이 봇의 같은 훅이 밀리는 중 (봇과 훅의 짝마다, 이어지면 6시간마다) | bot (HookLine) | WARNING | bot |
| 주문 접수 여부 미상 (매수·매도 주문의 접수 여부를 알 수 없는 실패 — 응답 없음·결과를 판정하지 못한 응답, 제출 도중의 취소와 뜻밖의 예외) | gateway (APIGateway) | ERROR | trade |
| 주문 접수 여부 미상 (끝을 모르는 동안. 다시 띄운 뒤의 첫 폴과, 마지막 알림에서 6시간마다. 봇마다 묶는다 — [broker-adapter/18 §4.7](../broker-adapter/18-fill-recovery.md)) | broker (UnansweredOrders) | ERROR | trade |
| 접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄 (주문마다 한 번. 수위는 [broker-adapter/18 §4.7](../broker-adapter/18-fill-recovery.md)) | broker (UnansweredOrders) | INFO 또는 ERROR | trade |
| 접수 여부를 모르던 주문을 내역에서 찾아 붙임 (주문마다 한 번) | broker (UnansweredOrders) | WARNING | trade |
| 접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요 (끝나지 않는 동안 6시간마다, 끝냈으면 한 번) | broker (UnansweredOrders) | ERROR | trade |
| 찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요 (주문마다 한 번) | broker (UnansweredOrders) | ERROR | trade |
| 스톱지정가와 맞아떨어지는 모르는 체결 — 직접 확인 필요 (이력의 행마다 한 번) | broker (FillReconcileScheduler) | ERROR | trade |
| 스톱지정가의 조건 가격이 다름 — 직접 확인 필요 (주문마다 한 번) | broker (FillReconcileScheduler) | ERROR | trade |
| 스톱지정가가 증권사의 주문 내역에 없음 — 직접 확인 필요 (주문마다 한 번) | broker (FillReconcileScheduler) | ERROR | trade |
| 스톱지정가가 증권사에서 거부되거나 취소됨 — 직접 확인 필요 (주문마다 한 번) | broker (FillReconcileScheduler) | ERROR | trade |
| 정정한 주문의 번호를 모름 — 직접 확인 필요 (주문마다 한 번) | broker (FillReconcileScheduler) | ERROR | trade |
| 정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요 (주문마다 한 번) | trade (FillApplier) | ERROR | trade |
| 체결을 반영하지 못하고 있음 — 직접 확인 필요 (보류가 세 폴 이어서. 이어지는 동안 6시간마다 다시) | broker (UnfitFills) | ERROR | trade |
| 보류한 체결의 회복 (알린 보류가 풀렸을 때 한 번) | broker (UnfitFills) | INFO | trade |
| 값이 빠진 체결을 반영함 — 직접 확인 필요 (주문마다 한 번) | broker (UnfitFills) | ERROR | trade |
| 체결 내역을 읽지 못함 — 직접 확인 필요 (폴의 실패가 세 번 이어서. 이어지는 동안 6시간마다 다시) | broker (UnfitFills) | ERROR | broker |
| 체결 내역의 읽기 회복 (알린 뒤 처음 읽혔을 때 한 번) | broker (UnfitFills) | INFO | broker |
| 서킷 브레이커 차단 (닫힌 차단기가 열릴 때. 다시 열리는 동안 6시간마다 다시) | broker (CircuitBreaker) | ERROR | broker |
| 증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요 (같은 조회가 세 번 이어서, 기동 카치업이면 한 번에. 이어지는 동안 6시간마다 다시) | broker (UnfinishedLists) | ERROR | broker |
| Broker 연결 실패 (기동 시) | core (main) | ERROR | system |
| Treasury 잔고 동기화 실패 (기동이나 자가 회복에서 동기화를 시작하지 못할 때마다) | core (main) | ERROR | system |
| 잔고 동기화가 기한을 넘김 — 직접 확인 필요 (실전 계좌에서 온전한 동기화가 주기의 두 배 넘게 없을 때. 계좌마다 마지막 발행에서 6시간이 지나야 다시) | treasury (Treasury) | ERROR | system |
| 인증 실패 반복 | member (AuthService) | WARNING | member |
| 삭제 중이거나 삭제된 봇의 주문을 내지 않음 | gateway (APIGateway) | WARNING | trade |
| 스톱지정가를 내지 못함 — 직접 확인 필요 (제출 실패. 계좌의 정지나 확인 실패나 준비 안 됨, 삭제 중인 봇, 접수 여부 미상, 적지 못한 제출이 까닭이면 그 알림만. 봇·전략·종목·방향·오류 코드마다, 마지막 발행에서 6시간이 지나야 다시) | gateway (APIGateway) | 매도 ERROR, 매수 WARNING | trade |
| 주문의 추적 기록이 없음 — 직접 확인 필요 (접수된 주문마다 한 번) | gateway (APIGateway) | ERROR | trade |
| 보내기 전에 주문을 적지 못함 — 직접 확인 필요 (매수는 내지 않았고 매도는 냈다. 주문마다 한 번) | gateway (APIGateway) | 매도 ERROR, 매수 WARNING | trade |
| 받지 않는 주문 유형 — 주문을 내지 않음 (봇·전략·종목·방향·유형마다, 마지막 발행에서 6시간이 지나야 다시) | rule (RuleEngine) | 매도 ERROR, 매수 WARNING | trade |
| 스톱지정가의 가격이 틀려 주문을 내지 않음 — 직접 확인 필요 (같은 간격) | rule (RuleEngine) | 매도 ERROR, 매수 WARNING | trade |
| 매도가 거부됨 — 직접 확인 필요 (까닭·봇·전략·종목·방향·유형마다, 마지막 발행에서 6시간이 지나야 다시) | rule (RuleEngine) | ERROR | trade |
| 체결을 다 반영하지 못해 매수를 내지 않음 (봇마다, 마지막 발행에서 6시간이 지나야 다시. 대사가 미룬 종목 때문이면 수동 대사의 명령을 적는다) | rule (RuleEngine) | WARNING | trade |
| 서킷 브레이커 복구 (알린 뒤 닫혔을 때 한 번) | broker (CircuitBreaker) | INFO | broker |
| 증권사의 목록 조회 회복 (알린 뒤 처음 끝까지 왔을 때 한 번) | broker (UnfinishedLists) | INFO | broker |
| 계좌 거래 준비 회복 (Broker 연결 실패나 Treasury 잔고 동기화 실패를 알린 계좌의 거래 준비가 돌아왔을 때 한 번) | core (main) | INFO | system |
| 잔고 동기화 회복 (알린 뒤 온전한 동기화가 기한 안에 돌아왔을 때 한 번. 알린 기억은 메모리에만 있어 서버를 다시 띄우면 내지 않는다) | treasury (Treasury) | INFO | system |
| 체결 완료 (매수/매도) | trade (TradeRecorder) | INFO | trade |
| 결재 요청 생성 | approval (ApprovalService) | INFO | approval |
| 결재 처리 완료 | approval (ApprovalService) | INFO | approval |
| 전략 채택 (REGISTERED→ADOPTED) | approval (executor) | INFO | strategy |
| 전략 폐기 (→ARCHIVED) | approval (executor) | INFO | strategy |
| 봇 정리 미완 — 직접 확인 필요 | bot (감독자의 실행기) | WARNING | bot |
| 멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요 (봇마다 한 번, 이어지면 6시간마다) | bot (LeftoverOrders) | WARNING | bot |
| 서버를 끄는데 취소를 확인하지 못한 주문이 남음 — 직접 확인 필요 (종료마다 한 번) | bot (BotManager) | WARNING | bot |
| 봇 시작 | bot (감독자의 실행기) | INFO | bot |
| 봇 중지 | bot (감독자의 실행기) | INFO | bot |
| 멈춘 봇의 남은 주문 정리 끝 (봇마다 한 번) | bot (LeftoverOrders) | INFO | bot |
| 일일 성과 요약 | trade (스케줄 트리거) | INFO | trade |
| 시스템 시작 | core (main) | INFO | system |
| 시스템 종료 | core (main) | INFO | system |

> 각 모듈의 예시 메시지는 해당 모듈의 알림 이벤트 정의 또는 텔레그램 명령 응답 섹션에 기재한다.
> [bot/README.md](../bot/README.md), [trade/README.md](../trade/README.md), [core.md](../core/core.md), [broker-adapter/README.md](../broker-adapter/README.md), [approval/README.md](../approval/README.md), [member/README.md](../member/README.md)

### TelegramCommandReceiver — 텔레그램 명령 수신

> 소스: [`src/ante/notification/telegram_receiver.py`](../../../src/ante/notification/telegram_receiver.py)

텔레그램 봇의 `getUpdates` long-polling으로 사용자 명령을 수신하는 양방향 통신 모듈. `TelegramAdapter`와 동일한 bot_token/chat_id를 공유한다.

생성자 인자: `src/ante/notification/telegram_receiver.py`의 `TelegramCommandReceiver.__init__`(시그니처와 설명은 소스의 독스트링이 정본이다).

**지원 명령**: 명령의 이름과 위험 여부는 `src/ante/notification/telegram_receiver.py`의 `_TELEGRAM_COMMANDS`가 정본이고, 명령마다의 응답의 내용은 같은 파일의 `_cmd_<이름>` 메서드의 독스트링이 정본이다. `/confirm`은 그 목록 밖의 이름이다.

**2단계 확인**: `halt`, `clear_halt`, `stop` 명령은 `_DANGEROUS_COMMANDS`로 분류되며, `/confirm` 입력 후 `confirm_timeout` 내에서만 실행된다. `/clear_halt`는 계좌 상태만 ACTIVE로 복구하며 봇을 자동 재시작하지 않는다. 확인 대기는 사용자마다 하나이며, 확인을 요청한 위험 명령은 그 사용자의 앞선 대기를 덮어쓴다. 다음 경우에는 확인을 요청하지 않고 그 자리에서 회신하며 앞선 대기를 그대로 둔다: 계좌 서비스가 연결되어 있을 때 `/halt`에서 계좌가 하나 이상이고 모든 계좌가 이미 정지되어 있고 DB에 기록되지 않은 정지가 없는 경우, `/clear_halt`에서 계좌가 하나 이상이고 모두 활성인 경우, `/stop`에 봇 ID가 없거나, 봇 관리자가 연결되지 않았거나, 그 봇이 없거나 생성됨·중지됨인 경우(생성됨·중지됨은 「상태: 이미 중지됨」으로 회신한다 — 에러·중지 중인 봇은 확인 뒤 정지한다). `/stop`의 봇 검사는 확인 뒤 실행할 때 한 번 더 한다.

**`/stop` 보유종목 출력 (#2385)**: 봇 중지 후 유지되는 보유종목을 표기할 때 종목코드만 나열하지 않고 `InstrumentService.format_label` SSOT(`docs/specs/instrument/instrument.md` 참조)를 따라 `{symbol} (종목명)`을 병기한다. `_reply()`는 `parse_mode`를 설정하지 않는 **plain transport**이므로 `format_label(symbol, exchange, markdown=False)`로 호출한다. exchange는 `bot.config.account_id` → `account_service.get(...).exchange`로 해석하되 실패/미주입 시 `KRX`로 폴백한다. `instrument_service` 미주입 시 종목코드만 표기하는 기존 경로를 유지한다(graceful fallback). plain 모드도 종목명을 escape하므로 특수문자를 포함한 종목명은 백슬래시가 리터럴로 보일 수 있으나, 이는 bounded known-limitation으로 수용한다(`_reply` transport 및 `format_label` escape 계약은 multi-consumer 표면이라 본 범위 비목표).

**결재 처리**: 결재 승인/거절은 텍스트 명령이 아니라 결재 요청 알림에 첨부된 인라인 [승인]/[거절] 버튼 callback으로만 처리한다 (아래 [결재 인라인 버튼](#결재-인라인-버튼) 참조). 텔레그램 텍스트 명령 `/approve`·`/reject`는 지원하지 않는다.

**업데이트 단위 격리**: 한 번의 `getUpdates`로 받은 업데이트는 하나씩 처리하며, 한 업데이트의 처리가 예외로 끝나도(작업 취소는 제외) 같은 묶음의 나머지 업데이트는 계속 처리한다. 예외로 끝난 업데이트가 허용 사용자의 것이면 원인을 싣지 않은 실패 답을 보낸다 — chat을 알 수 있으면 그 chat에, 버튼 콜백이면 콜백 응답으로도. 원인은 로그에 남긴다. offset은 처리 전에 묶음의 끝으로 올리므로 예외로 끝난 업데이트는 다시 처리하지 않는다. 확인 대기 항목은 `/confirm` 실행 전에 소비되므로 예외로 끝난 `/confirm`이 다시 실행되지 않는다.

**기동 때 쌓인 업데이트**: 수신기는 폴링을 시작하기 전에 텔레그램에 남아 있는 업데이트(메시지·결재 버튼 콜백 등 모두)를 `timeout` 0의 짧은 폴링으로 빈 결과가 올 때까지 받아, 실행하지 않고 버린다. 응답마다 offset을 받은 것의 다음으로 올리므로 마지막의 빈 결과 호출이 버린 것 전부를 받았다고 확인한다. 판정은 시계에 기대지 않는다(보낸 시각을 보지 않는다). 버린 것이 1건 이상이면 `TELEGRAM_CHAT_ID`의 chat에 건수를 한 번 회신하고(실패하면 경고 로그만 남긴다), 버린 버튼 콜백에는 응답하지 않는다. 비우는 호출은 응답이 200이고 `ok`가 참이며 `result`가 목록일 때만 성공이다. 실패하면 `polling_interval` 뒤 다시 비우고, 실패 사이에 받은 것도 버린 건수에 더한다. 비움이 성공하기 전에는 어떤 업데이트도 실행하지 않는다. 그래서 서버가 꺼져 있던 동안 보낸 명령과, 처리 직후 서버가 멈춰 받았다고 확인되지 않은 마지막 묶음은 재기동 때 실행되지 않는다. 비우는 사이에 보낸 명령도 버려진다. 건수는 허용되지 않은 사용자의 것을 포함해 받은 업데이트 전부다. 비움에는 횟수 상한이 없어, 업데이트가 짧은 폴링 한 번의 왕복보다 빠르게 계속 들어오는 동안에는 비움이 끝나지 않아 명령을 받지 못한다(알려진 한계). 2단계 확인의 `confirm_timeout`은 보낸 시각이 아니라 수신기가 위험 명령과 `/confirm`을 처리한 시각으로 잰다.

**작업자**: 결재 콜백(승인·거절)과 `/stop`의 확인은 폴링 루프가 줄에 넣고, 작업자 하나가 도착 순서대로 실행해 결과는 실행이 끝난 뒤 그 chat에 메시지로 회신한다. 결재 콜백을 줄에 넣기 전의 검사(인가, 결재 서비스 연결, 콜백 데이터의 형식과 동작 이름)는 결재 상태를 바꾸지 않으며, 거절 답은 그 자리에서 보낸다. 결재 상태는 작업자가 승인·거절을 실행할 때 처음 바뀐다. 작업자가 실행하는 동안에도 루프는 다음 업데이트를 받고, `/halt`·`/clear_halt`와 그 확인, 확인 요청, 조회 명령은 작업자를 기다리지 않고 루프에서 처리한다. 승인끼리의 순서는 도착 순서 그대로이고, 킬 스위치는 대기 중인 작업보다 앞선다. `/halt`의 확인으로 전체 정지를 실행하면, 대기 중인 결재 작업은 정지의 결과와 상관없이 실행하지 않고 버린다(결재는 대기 상태로 남는다). 버린 결재마다 그 chat에 실행하지 않았다는 안내를 보낸다(정지 도중 수신기가 멈추면 안내 없이 버린다). `/stop`의 확인은 버리지 않고 전체 정지 뒤에 원래 순서대로 실행한다. 작업자가 이미 실행 중인 한 건은 취소하지 않으므로 정지와 겹쳐 돌 수 있다. 작업 하나가 예외로 끝나면 그 chat에 실패 답을 보내고 다음 작업으로 넘어간다. 수신기가 멈출 때 남은 작업은 실행하지 않고 버리며 그 건수를 경고 로그로 남긴다.

**보안**: `TELEGRAM_CHAT_ID`와 일치하지 않는 사용자의 명령은 무시하고 로그에 기록한다.

**지원 범위**: 명령 수신은 `TELEGRAM_CHAT_ID`가 개인 대화의 채팅 ID일 때만 동작한다. 허용 사용자가 `TELEGRAM_CHAT_ID`이고, 개인 대화의 채팅 ID는 사용자 ID와 같기 때문이다. `TELEGRAM_CHAT_ID`가 음수(그룹·슈퍼그룹·채널)이면 기동 때 수신기를 시작하지 않고 경고 로그를 남긴다. 알림 발송은 그대로이고, 텍스트 명령과 결재 알림의 [승인]/[거절] 버튼은 응답하지 않는다. 그때의 전체 정지·해제는 `ante system halt`·`ante system clear-halt`로, 결재는 `ante approval approve`·`ante approval reject`로 처리한다. 수신기가 시작되지 않은 동안 텔레그램에 남아 있는 메시지·버튼 입력은, 채팅 ID를 개인 대화의 것으로 바꿔 다시 기동하면 위의 「기동 때 쌓인 업데이트」대로 실행되지 않고 버려진다. 명령 이름의 봇 이름 접미사(`/halt@봇이름`)는 떼지 않는다.

### 결재 인라인 버튼

결재 요청 알림 발송 시 Telegram `InlineKeyboardButton`으로 [승인] [거절] 버튼을 메시지에 첨부한다. 사용자가 버튼을 탭하면 `callback_query`로 수신되어 `ApprovalService.approve()` / `reject()`를 호출한다.

**흐름:**

```
Approval 모듈이 NotificationEvent 발행 (buttons 포함)
  → NotificationService._on_notification()
    → TelegramAdapter.send_with_buttons()
      → 메시지 + InlineKeyboardMarkup:
        [✅ 승인] callback_data="approve:{id}"
        [❌ 거절] callback_data="reject:{id}"

사용자가 버튼 탭
  → Telegram callback_query 수신
    → TelegramCommandReceiver._handle_callback_query()
      → 작업자의 줄에 넣고 answerCallbackQuery("⏳ 처리 중입니다")
        → 작업자: ApprovalService.approve(id) 또는 reject(id)
        → 결과 메시지 발송
```

**거절 사유 입력:** 인라인 버튼으로 거절 시 기본 사유("사용자 거절")를 사용한다. 상세 사유가 필요하면 CLI(`ante approval reject <id> --reason <reason>`)로 처리한다.

### 텔레그램 처리 응답과 NotificationEvent 중복 방지

텔레그램에서 처리된 작업(`/stop`, `/halt`, `/clear_halt` 등 명령 및 결재 인라인 버튼 callback `approve:{id}`/`reject:{id}`)은 `TelegramCommandReceiver`가 직접 응답(reply)을 발송한다. 이때 동일 내용의 `NotificationEvent`를 발행하면 사용자가 같은 채널에서 메시지를 2번 수신하게 된다.

**정책**: 텔레그램에서 트리거된 작업은 직접 응답만 발송하고, `NotificationEvent`는 발행하지 않는다(`suppress_notification=True`). CLI 등 텔레그램 외 채널에서 처리된 경우에만 `NotificationEvent`를 발행한다. 즉 "1회 응답"은 NotificationEvent 중복을 억제한다는 의미이며, 직접 응답 자체의 횟수 제한이 아니다.

```
텔레그램에서 처리 → 직접 응답(reply)만 발송, NotificationEvent 생략 → 1회
CLI에서 처리 → NotificationEvent 발행 → 텔레그램 도착 → 1회
```

이를 통해 사용자는 어떤 채널에서 처리하든 정확히 1번만 메시지를 수신한다. 예외: 텔레그램 `/stop`이 다른 요청과 겹친 정지에서는 bot 03 「정지 때의 미체결 주문」의 한계를 따라 「봇 중지」 알림이 더 나가거나 빠질 수 있다. 텔레그램에서 승인하려던 결재가 기한이 지나 만료되면 직접 응답과 만료의 `NotificationEvent`가 함께 나간다([approval/11](../approval/11-notification-events.md)).

> 각 모듈별 텔레그램 명령 응답 형식은 해당 스펙 문서의 알림 이벤트 정의 또는 텔레그램 명령 응답 섹션에 기재한다.

### 알림 중복 억제 (Dedup)

`dedup_window` 초 내에 동일 내용의 알림을 억제한다. MD5 해시 기반으로 `(level, message)` 조합을 추적하며, 억제된 알림 수를 다음 발송 시 `"(N건 억제됨)"` 형태로 메시지에 병기한다. **CRITICAL 레벨 알림은 중복 억제를 우회하여 항상 발송된다.**

억제의 기준은 어댑터가 전송에 성공한(True) 알림이다. 전송이 실패하면(False·예외·취소) 그 알림은 보낸 것으로 남지 않아, 그 전송이 끝난 뒤 같은 알림의 다음 발행을 억제하지 않는다. 실패한 전송에 붙었던 억제 수와 그 전송을 기다리는 동안 억제된 수는 다음 발송에 병기한다. 속도 제한(429) 대기 중에는 전송을 시도하지 않으므로 그동안 발행된 같은 알림은 억제되지도 보내지지도 않고 줄에 남는다(§NotificationService의 큐). 429를 받아 줄에 남은 알림은 대기 뒤 다시 보낼 때 중복 억제를 다시 판정하고, 429를 받은 전송에 붙었던 억제 수를 그대로 병기한다. 그 재전송이 성공하면 대기 중 줄에 쌓인 같은 알림은 평소대로 억제되고 그 수가 다음 발송에 병기된다. 남는 영향: 속도 제한 대기 중이 아닐 때 텔레그램이 막혀 실패하는 알림은 발행마다 다시 전송을 시도해 작업자를 건당 최대 5초 붙잡을 수 있으므로, 실패하는 발행이 분당 12건을 넘으면 큐가 자랄 수 있다(전송이 시간 제한까지 가서 실패할 때). 서식 오류를 평문으로 다시 보내는 경로는 요청이 둘이라 건당 최대 10초를 붙잡을 수 있고, 그 경로의 실패가 이어지면 분당 6건을 넘을 때 큐가 자랄 수 있다. 종료 중 그 자리에서 보내는 알림도 전송이 실패하는 동안에는 같은 알림의 반복이 발행마다 최대 5초(평문 재전송 경로이면 10초)를 기다릴 수 있고, 속도 제한 대기 중이면 기다리지 않고 요청 없이 실패한다.

## 타 모듈 설계 시 참고

- **Config 스펙**: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`는 secrets.env에서 관리. `notification.telegram_enabled`, `notification.min_level`, `notification.quiet_hours`는 dynamic_config에서 관리
- **CLI/IPC 스펙**: 동적 설정 명령으로 `notification.telegram_enabled`, `notification.min_level`, `notification.quiet_hours`를 변경
- **EventBus 스펙**: `NotificationEvent`에 `category` 필드 추가, `SystemStartedEvent` 신규 생성
