# Broker Adapter 모듈 세부 설계 - BROKER_PRESETS — 브로커 기본값 프리셋

> 인덱스: [README.md](README.md)

# BROKER_PRESETS — 브로커 기본값 프리셋

구현: `src/ante/account/presets.py`

브로커별 기본값의 딕셔너리. 계좌를 만들 때 지정하지 않은 필드를 채운다.

프리셋의 값은 [account/03-data-model.md](../account/03-data-model.md#broker_presets)의 표를 따른다.

`kis-overseas`의 거래 시간의 끝의 근거는 [09](09-kis-overseas-adapter.md#프리셋의-값)에 있다. 일일 보고는 다른 타입과 같이 마감에 30분을 더한 현지 18:30이다([trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각)).

수수료율은 계좌의 두 값이고, 새 계좌에서는 증권사 타입과 상관없이 둘 다 0이다. 요율은 계좌마다 다르므로 프리셋이 주지 않는다. [`ante account set-commission`](../cli/03-commands.md#account-set-commission-입력-계약)으로 넣고, 넣지 않아도 동작한다. 매수에는 증권사의 수수료를, 매도에는 증권사의 수수료와 세금과 제비용을 더해 넣는다. 값은 증권사의 수수료 안내와 자기 계좌의 거래 내역에서 본다. 어댑터 config와 Treasury와 가상 체결이 그 값을 쓴다. 가상 체결의 수수료는 체결 금액에 그 방향의 율을 곱한 값이고, 매수의 예약과 율이 같다.

한계: 저장된 요율은 스스로 갱신되지 않는다. 증권사나 세율이 바뀌면 명령으로 맞춘다.
