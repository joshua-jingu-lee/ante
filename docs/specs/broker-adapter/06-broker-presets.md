# Broker Adapter 모듈 세부 설계 - BROKER_PRESETS — 브로커 기본값 프리셋

> 인덱스: [README.md](README.md)

# BROKER_PRESETS — 브로커 기본값 프리셋

구현: `src/ante/account/presets.py`

브로커별 기본값의 딕셔너리. 계좌를 만들 때 지정하지 않은 필드를 채운다.

프리셋의 값은 [account/03-data-model.md](../account/03-data-model.md#broker_presets)의 표를 따른다.

`kis-overseas` 프리셋은 1.0에서 정의하지 않는다([account/03-data-model.md](../account/03-data-model.md#broker_presets)). 해외 어댑터([09-kis-overseas-adapter.md](09-kis-overseas-adapter.md))를 등록할 때 추가한다([D-024](../../decisions/D-024-kis-overseas-account.md)가 정한 값: 거래 시간은 프리마켓의 시작(현지 04:00)부터 애프터마켓의 끝(한국 시각 07:00 — 현지로 겨울 17:00, 서머타임 18:00)까지이며 현지 시각 한 쌍에 담는 길은 아직 정하지 않았다. 통화는 USD, 거래소는 미국 시장 전체를 이르는 `US`다. 초안: 매수·매도 수수료 각 0.1%, 시간대 `America/New_York` — 추가할 때 확정한다. 일일 보고 시각은 추가할 때 정한다([trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각))).

수수료율은 계좌의 두 값이고, 계좌를 만들 때 프리셋의 값이 저장된다. 어댑터 config와 Treasury와 가상 체결이 그 값을 쓴다. 가상 체결의 수수료는 체결 금액에 그 방향의 율을 곱한 값이고, 매수의 예약과 율이 같다. `test`와 `mock`의 율은 `kis-domestic`과 같다. 두 율이 0인 계좌는 DB 마이그레이션이 국내의 값으로 한 번 옮긴다(`test`와 `mock`은 모든 모드, `kis-domestic`은 가상 모드).
