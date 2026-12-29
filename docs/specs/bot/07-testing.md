# Bot 모듈 세부 설계 - 테스트 고려사항

> 인덱스: [README.md](README.md)

# 테스트 고려사항

- Bot 생성 시 전략 로드 및 StrategyContext 주입 정상 동작
- 시작 → on_start() 호출 + BotStartedEvent 발행 확인
- 실행 루프에서 on_step() 호출 → Signal 반환 → OrderRequestEvent 변환 확인
- 실행 루프 매 사이클 완료 시 BotStepCompletedEvent 발행 확인 (result="success", signal_count, duration_ms)
- on_step 타임아웃 시 BotStepCompletedEvent(result="timeout") 발행 확인
- 시그널 수 초과 시 BotStepCompletedEvent(result="signal_overflow") 발행 확인
- 예외 발생 시 BotStepCompletedEvent(result="error") 발행 확인
- 빈 Signal 리스트 반환 시 OrderRequestEvent 미발행 확인 (BotStepCompletedEvent는 발행)
- 예외 발생 시 해당 봇만 ERROR, 다른 봇 영향 없음 확인
- 정지 → Task 취소 + on_stop() 호출 + BotStoppedEvent 발행 확인
- on_stop() 예외 시 정지는 끝나고(STOPPED, BotStoppedEvent) stop_bot은 성공으로 답하며 예외는 로그로만 남음, 실행 중 assign_strategy는 새 전략으로 다시 시작, 계좌 정지는 나머지 봇을 계속 중지 확인
- 전략의 생성자나 on_start()가 실패하는 시작·재개·배정의 재시작은 성공으로 답하고 「봇 에러」와 재시작 정책으로 감 확인
- 오류 뒤의 자동 재시작·재개·전략 교체가 옛 전략 인스턴스의 on_stop()을 한 번 부름(정상 정지 뒤에는 다시 부르지 않음, 거부되는 시작·재개에서는 부르지 않음, 예외는 로그만, on_stop이 더한 대기 액션은 버리고 앞에 있던 것은 남김) 확인
- on_start()가 실패한 전략 인스턴스는 그 실패 직후 on_stop()을 한 번 받음(쉰 뒤의 삭제·서버 종료, 재시작 대기에서의 정지·계좌 정지·삭제에서도 한 번, 뒤이은 교체·다시 시작·닫힌 채 멈춤의 정리에서는 다시 받지 않음) 확인
- OrderFilledEvent 수신 → 해당 bot_id만 on_fill() 호출 확인
- 남이 낸 이벤트의 훅이 끝나지 않아도 체결의 발행, 정지, 삭제, 계좌의 정리, 남은 주문의 다시 취소가 기다리지 않음 확인
- 봇이 스스로 낸 이벤트의 훅은 그 자리에서 돌고 스텝의 차례가 그대로임 확인
- on_stop()을 받은 전략 인스턴스(정지, 실행의 실패, on_start() 실패)가 체결을 on_fill()로 받고 후속 주문 요청이 발행됨 확인
- 나가는 것의 표의 칸마다 확인(닫힌 뒤 콜백의 정정과 삭제로 가는 봇의 취소는 버리고 경고 로그)
- 쉬는 봇의 시작이 실패해도 「봇 시작」이 「봇 에러」보다 먼저 나감 확인
- VIRTUAL 계좌 봇: VirtualPortfolioView의 보유·잔고가 재시작·재조립 뒤에도 포지션 표·봇 예산과 같음 확인
- BotManager: 복수 봇 동시 운영 + 개별 시작/중지 확인
- BotManager: 봇 생성 시 Account 존재·상태 검증 확인
- BotManager: Strategy.meta.exchange와 Account.exchange 불일치 시 에러 확인
- BotManager: AccountSuspendedEvent 수신 시 해당 계좌 봇만 중지 확인
- on_order_update(): 주문 상태 변경 이벤트 수신 → 전략의 on_order_update() 호출 확인
- on_order_update(): OrderCancelFailedEvent 처리 시 status="cancel_failed" 전달 확인
- 시그널 키: accepts_external_signals=True 전략의 봇 생성 시 키 발급 확인
- 시그널 키: accepts_external_signals=False 전략의 봇 생성 시 키 미발급 확인
- 시그널 키: rotate 시 기존 키 무효화 + 새 키 발급 확인
- 시그널 키: 받지 않는 전략으로 교체(세 경로) 시 키 폐기 — 다시 받는 전략으로 바꿔도 옛 키 검증 실패·자동 발급 없음, 받는 전략끼리의 교체와 되돌린 교체는 키 유지 확인
- 시그널 키: 받지 않는 전략의 봇에 남은 키는 받는 전략으로 교체(세 경로) 시 다시 묶기 전에 폐기 — 옛 키 검증 실패·자동 발급 없음, 폐기 실패 시 교체 미시작, 준비 실패·받는 전략끼리의 교체는 키 유지 확인
- 시그널 채널: 유효한 키로 connect 시 양방향 스트림 수립 확인
- 시그널 채널: 무효한 키로 connect 시 거부 확인
- 시그널 채널: 재발급·삭제·정지와 겹친 connect는 거부되거나 닫힘 확인
- 시그널 채널: signal 메시지 수신 → ExternalSignalEvent 발행 → on_data() 호출 확인
- 시그널 채널: query 메시지 수신 → StrategyContext 경유 조회 → 결과 반환 확인
- 시그널 채널: 체결/상태 변경 → 채널을 통해 외부에 통보 확인
