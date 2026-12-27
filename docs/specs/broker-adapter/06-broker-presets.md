# Broker Adapter 모듈 세부 설계 - BROKER_PRESETS — 브로커 기본값 프리셋

> 인덱스: [README.md](README.md)

# BROKER_PRESETS — 브로커 기본값 프리셋

구현: `src/ante/account/presets.py`

브로커별 기본값의 딕셔너리. 계좌를 만들 때 지정하지 않은 필드를 채운다.

프리셋의 값은 [account/03-data-model.md](../account/03-data-model.md#broker_presets)의 표를 따른다.

`kis-overseas`의 거래 시간의 끝과 요율의 근거는 [09](09-kis-overseas-adapter.md#프리셋의-값)에 있다. 일일 보고는 다른 타입과 같이 마감에 30분을 더한 현지 18:30이다([trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각)).

수수료율은 계좌의 두 값이고, 계좌를 만들 때 프리셋의 값이 저장된다. 어댑터 config와 Treasury와 가상 체결이 그 값을 쓴다. 가상 체결의 수수료는 체결 금액에 그 방향의 율을 곱한 값이고, 매수의 예약과 율이 같다. `test`와 `mock`의 율은 `kis-domestic`과 같다. 두 율이 0인 계좌는 DB 마이그레이션이 국내의 값으로 한 번 옮긴다(`test`와 `mock`은 모든 모드, `kis-domestic`은 가상 모드).
