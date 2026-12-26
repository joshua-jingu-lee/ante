# Broker Adapter 모듈 세부 설계 - BROKER_PRESETS — 브로커 기본값 프리셋

> 인덱스: [README.md](README.md)

# BROKER_PRESETS — 브로커 기본값 프리셋

구현: `src/ante/account/presets.py` 참조

브로커별 기본값을 정의하는 프리셋 딕셔너리. 계좌 생성 시 브로커 선택만으로 거래소, 통화, 수수료 등을 자동으로 채운다. 사용자가 명시적으로 지정하지 않은 필드는 프리셋 기본값이 적용된다.

프리셋의 값은 [account/03-data-model.md](../account/03-data-model.md#broker_presets)의 표를 따른다.

`kis-overseas` 프리셋은 1.0에서 정의하지 않는다([account/03-data-model.md](../account/03-data-model.md#broker_presets)). 해외 어댑터([09-kis-overseas-adapter.md](09-kis-overseas-adapter.md))와 함께 1.1에서 추가한다([D-024](../../decisions/D-024-kis-overseas-account.md)가 정한 값: 거래 시간은 프리마켓의 시작(현지 04:00)부터 애프터마켓의 끝(한국 시각 07:00 — 현지로 겨울 17:00, 서머타임 18:00)까지이며 현지 시각 한 쌍에 담는 길은 아직 정하지 않았다. 통화는 USD, 거래소는 미국 시장 전체를 이르는 값 하나이며 그 이름은 아직 없다. 초안: 매수·매도 수수료 각 0.1%, 시간대 `America/New_York` — 추가할 때 확정한다. 일일 보고 시각은 추가할 때 정한다 — 지금의 일일 보고는 마감 시각을 KST로 읽는다([trade/07 「실행 시각」](../trade/07-notification-events.md#실행-시각))).

프리셋 수수료는 어댑터 config와 Treasury에만 쓰인다. 가상 계좌의 체결 수수료는 프리셋이 아니라 `VirtualExecutor`의 기본값(매수 0.015%, 매도 0.015% + 세금 0.23%)이다. `test`와 `mock`을 포함해 브로커 타입과 상관없이 같다. 그래서 수수료 0 프리셋의 가상 계좌는 예약(수수료 0)과 체결(기본 수수료)의 비용이 다르다.
