# Ante Bot Outbound

봇에서 전략의 것이 나가는 자리의 판정(`src/ante/bot/outbound.py`)을 표로 정리한 문서입니다.

> 이 문서는 `scripts/generate_bot_outbound.py`로 자동 생성됩니다. 직접 편집하지 말고 판정의 표를 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_outbound.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_outbound.py --check`

## 1. 봇의 때와 그 우선순위

참인 때 가운데 위의 것이 그 봇의 때다.

| 차례 | 때 | 뜻 |
| --- | --- | --- |
| 1 | 막힘 | 정지, 계좌 정지, 삭제, 서비스 종료의 요청을 감독자가 처리하기 전과 감독자가 닫힌 뒤 |
| 2 | 삭제로 감 | 삭제의 요청이 받아들여진 때부터 삭제가 멈춘 봇과 삭제된 봇까지(관리자의 목록의 그 이름이 그 봇 객체가 아니어도) |
| 3 | 닫힘 | 콜백이 시작될 때의 실행의 주문이 닫혔거나 세대가 바뀜(재시작 대기, 쉼, 정리 중) |
| 4 | 열림 | 그 밖 |

## 2. 나가는 것의 답

「낸다」는 곧바로 발행, 「둔다」는 대기 액션으로 쌓음, 「버린다」는 경고 로그를 남기고 버림이다. 새 주문과 후속 주문은 시그널마다 발행 직전에, 취소와 정정은 체결과 주문 갱신의 콜백이 넣는 그때에 판정한다.

| 나가는 것 | 막힘 | 삭제로 감 | 닫힘 | 열림 |
| --- | --- | --- | --- | --- |
| 새 주문(스텝, `on_data`) | 버린다 | 버린다 | 버린다 | 낸다 |
| `on_fill`의 후속 주문 | 버린다 | 버린다 | 낸다 | 낸다 |
| `on_fill`과 `on_order_update`가 넣은 취소 | 버린다 | 버린다 | 둔다 | 둔다 |
| `on_fill`과 `on_order_update`가 넣은 정정 | 버린다 | 버린다 | 버린다 | 둔다 |
| `on_stop`이 넣은 취소와 정정 | 버린다 | 버린다 | 버린다 | 버린다 |

## 3. 이 표가 정하지 않는 것

- 둔 대기 액션이 나가는 때: 주문이 열린 채 끝난 스텝(`src/ante/bot/bot.py`의 실행 루프)이 정한다.
- 정리가 그때까지 쌓인 대기 액션을 버리는 것: 정리의 계획(`src/ante/bot/lifecycle.py`의 `STOP_PLAN`, `DELETE_PLAN`, `STEP_EFFECTS`)의 스탑 만료 단계가 정한다.
- 범위 밖의 액션: `on_step`, `on_start`, `on_data`, 콜백이 띄운 태스크가 넣은 취소와 정정은 판정을 지나지 않고 둔다.
