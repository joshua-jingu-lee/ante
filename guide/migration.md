# 마이그레이션 안내

v0.12.0이나 v0.13.0이나 v0.14.0에서 올리는 운영자는 이 문서에서 올리기 전에 볼 것과 올린 뒤 달라지는 출력을 찾으세요. v0.14.0에서 올린다면 [v0.14.0에서 올린 뒤 달라지는 것](#v0140에서-올린-뒤-달라지는-것)만, v0.13.0에서 올린다면 그 절과 [v0.13.0에서 올린 뒤 달라지는 것](#v0130에서-올린-뒤-달라지는-것)을 보면 됩니다. `--format json` 출력을 스크립트나 에이전트로 읽고 있다면 고쳐야 할 경로도 여기에 있습니다.

> [!NOTE]
> 이 문서의 「전」은 v0.12.0이고, 「뒤」는 v0.13.0입니다. 다만 [v0.13.0에서 올린 뒤 달라지는 것](#v0130에서-올린-뒤-달라지는-것)의 「전」은 v0.13.0이고, 「뒤」는 v0.14.0입니다. [v0.14.0에서 올린 뒤 달라지는 것](#v0140에서-올린-뒤-달라지는-것)의 「전」은 v0.14.0이고, 「뒤」는 그 다음에 나오는 릴리스입니다. 공통 성공 봉투로 옮긴 대상은 `feed`·`init`·`update`와 `signal connect`를 뺀 계약 명령입니다(`system start`는 전부터 봉투를 직접 냅니다). 명령과 옵션의 현재 목록은 [CLI 레퍼런스](cli.md)에 있습니다.

## 요약

명령 66개의 JSON 성공 출력이 공통 봉투로 바뀌었습니다. 봉투의 모양은 `{"status": "ok", "message": …, "data": …}`입니다. 전에는 이 명령들이 자기 객체나 배열을 최상위에 그대로 냈습니다. 이제는 그 객체가 키 하나 바뀌지 않고 `data` 아래에 들어가고, 배열은 `data`의 키 하나 아래에 들어갑니다. 이로써 `feed`·`init`·`update`(각자의 JSON을 직접 냅니다)와 `signal connect`(성공 봉투가 없는 스트림)를 뺀 명령의 성공 출력을 같은 방법으로 읽을 수 있습니다.

올리기 전에 [v0.12.0에서 올리기 전에 볼 것](#v0120에서-올리기-전에-볼-것)을 먼저 읽으세요. text 출력, 종료 코드, 오류 코드, 권한, 값이 바뀌는 자리는 [v0.13.0에서 올린 뒤 달라지는 것](#v0130에서-올린-뒤-달라지는-것), [v0.12.0에서 올린 뒤 달라지는 것](#v0120에서-올린-뒤-달라지는-것)과 그 뒤의 절들에 있습니다.

```text
# 전
{"bots": [...]}

# 뒤
{"status": "ok", "message": "", "data": {"bots": [...]}}
```

옮겨진 명령의 봉투 `message`는 빈 문자열(`""`)입니다. 옛 payload 안에 있던 `message` 키는 `.data.message`에 남습니다(아래 표).

---

## v0.14.0에서 올린 뒤 달라지는 것

더 옛 버전에서 바로 올려도 해당합니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| `kis-domestic` 계좌에 `Asia/Seoul`이 아닌 IANA 이름을 주는 `account repair-timezone` | 저장됐다 | `ACCOUNT_BROKER_MISMATCH`(종료 코드 1)로 거부되고 저장된 값은 그대로다. `Asia/Seoul`로 고치는 것은 그대로 된다 |
| 거래소나 통화나 시간대가 증권사 타입의 프리셋과 다른 채 저장된 `kis-domestic` 계좌 | 아무 말이 없었다. IANA 이름이 아닌 시간대만 경고 로그(`ACCOUNT_INVALID_TIMEZONE_LEGACY`)가 났다 | 계좌는 그대로 동작하고(거래소가 어긋난 계좌의 봇이 읽는 봉은 `KRX`의 것에서 저장된 거래소의 것으로 바뀐다. `TEST`면 전처럼 `KRX`의 봉이다), 서버를 띄울 때와 `account list`·`account info`·`system status` 같은 CLI 명령에서 경고 로그(`ACCOUNT_BROKER_MISMATCH_STORED`)가 계좌마다 한 줄 남는다(`rule list`처럼 남기지 않는 명령도 있다). IANA 이름이 아닌 시간대는 전의 경고로만 알린다. 시간대는 `ante account repair-timezone`으로 고친다. 거래소와 통화는 고칠 수 없으므로 새 계좌를 만든다 |
| 거래소를 받는 자리(전략의 `exchange`, `instrument list`·`import`, `backtest run --exchange`)의 `US` | 모르는 거래소로 거부됐다 | 받는다. 미국 시장 전체를 이르는 값이다. `instrument sync --exchange US`는 미국의 종목을 받아 저장한다. 서버가 도는 동안 돌려도 되지만 그 쓰기가 끝날 때까지 서버의 쓰기가 기다리고, 5초를 넘기면 서버의 그 쓰기가 실패한다. 종목이 영문 대문자와 숫자의 토막을 점 하나로 이은 글(`BRK.B`)이 아니면 `instrument import`와 `feed inject`와 `backtest run`(전략이 적은 종목도)은 거부하고, 전략의 검증과 제출은 경고만 낸다 |
| 모르는 거래소의 오류 문구의 허용 값 | 다섯 | `US`가 는다. 오류 코드와 종료 코드는 그대로다. 문구를 글자로 견주는 스크립트는 고친다 |
| 규칙 엔진이 주문 기록을 읽지 못한 정정 | 종목과 방향이 빈 채로 룰을 평가했다 | 거부된다. 전략에 `modify_rejected`(사유 `Rule evaluation error`)가 온다. 원주문은 그대로다 |
| 시간대가 한국 시각과 다른 IANA 이름으로 저장된 가짜 증권사(`test`, `mock`)와 프리셋에 없는 옛 타입의 계좌의 일일 보고 시각과 일일 손실 한도의 하루, 성과의 집계와 날짜를 받는 조회의 하루 | 한국 시각이었다 | 저장된 시간대의 현지 시각이다. 마감 시각에 30분을 더한 현지 시각에 보고하고, 현지의 자정에 한도의 하루가 바뀐다. 일, 주, 월의 요약과 `active_days`, `trade list`의 `--from`과 `--to`도 현지의 날짜로 센다. `kis-domestic` 계좌는 시간대가 어긋난 채 저장돼 있어도 전처럼 한국 시각의 하루다. 거래 시간의 룰은 전처럼 저장된 시간대로 판정하므로, 어긋난 계좌는 서버를 끄고 `ante account repair-timezone`으로 `Asia/Seoul`로 고친다 |
| 하루의 마지막 1밀리초 안의 체결(한국 시각 `23:59:59.9995`부터 자정 앞까지)의 일, 주, 월의 요약 | SQLite 3.49.0 앞의 빌드에서는 다음 날(그래서 다음 주나 다음 달)로 묶일 수 있었다 | 늘 그 날로 묶인다. `trade list`와 `active_days`는 전부터 그랬다 |
| 없는 계좌에, 기본값으로 채운 쪽 때문에 뒤집힌 기간을 준 `treasury snapshot`과 `treasury portfolio history` | `INVALID_DATE_RANGE` | `ACCOUNT_NOT_FOUND`. 종료 코드는 둘 다 1이다 |
| 있는 계좌에 같은 꼴의 기간(`treasury snapshot`은 `--from`만, `treasury portfolio history`는 한쪽만)을 준 때 | DB를 열지 않고 거부했다 | DB를 열고 계좌를 읽은 뒤 거부한다. 코드와 문구와 종료 코드는 같다. DB를 열지 못하거나 계좌를 읽다 오류가 나면 그 오류가 먼저고, 어긋난 채 저장된 계좌가 있으면 그 경고가 표준 오류에 나온다 |
| 한쪽만 준 뒤집힌 기간의 `broker order-history`, 서버가 켜져 있을 때 | CLI가 서버에 묻지 않고 거부했다 | 서버가 거부한다. 코드와 문구와 종료 코드는 같다. 서버가 답하지 않으면 `IPC_TIMEOUT`이다 |
| 한쪽만 준 뒤집힌 기간의 `broker order-history`, 서버가 꺼져 있을 때 | DB를 열지 않고 거부했다 | DB를 열고 계좌를 읽은 뒤 증권사에 연결하기 전에 거부한다. 코드와 문구와 종료 코드는 같다. DB 파일이 없으면 만들고, DB를 열지 못하거나 계좌를 읽다 오류가 나면 그 오류가 먼저다. 어긋난 채 저장된 계좌가 있으면 그 경고가 표준 오류에 나온다 |
| 계좌의 행이 없는 거래(아주 옛 데이터)를 성과의 집계나 날짜를 준 `trade list`가 셀 때 | 아무 말 없이 한국 시각으로 셌다 | 세는 날은 그대로고, 표준 오류에 경고(`ACCOUNT_ROW_MISSING_FOR_DAY`)가 조회마다 한 줄 나온다. 표준 출력과 종료 코드는 같다. 두 출력을 합쳐 읽는 스크립트는 그 줄을 거른다 |
| 전결을 켠 서버(`approval.auto_approve.enabled = true`)에서, 통화가 `KRW`가 아닌 채 저장된 가짜 증권사(`test`, `mock`)와 프리셋에 없는 옛 타입의 계좌의 `budget_change` | 변경분이 `budget_change_max` 이하이면 자동 승인됐다 | 금액과 무관하게 결재로 간다. `budget_change_max`는 원화의 금액이다. `kis-domestic` 계좌는 통화가 어긋난 채 저장돼 있어도 원화의 계좌라 전처럼 자동 승인된다 |
| `trade list`의 JSON 행 | `currency`가 없었다 | 맨 끝에 `currency`(그 행의 금액의 통화)가 는다. text 출력은 그대로다 |
| 통화가 `KRW`가 아닌 가짜 증권사(`test`, `mock`)와 프리셋에 없는 옛 타입의 계좌에 새로 남는 거래의 `currency` | `KRW`였다 | 계좌에 저장된 통화다. `kis-domestic` 계좌는 통화가 어긋난 채 저장돼 있어도 전처럼 `KRW`다. 이미 저장된 거래는 바뀌지 않는다 |
| `kis-domestic` 계좌의 목록을 증권사에서 끝까지 받지 못한 `broker positions`, `broker order-history`, `broker reconcile` | 받은 행으로 답했다(이어 받지 못했으면 경고 로그를 남겼다) | `BROKER_API_ERROR`(종료 코드 1)로 끝난다. 행의 자리가 없고 「조회할 내용이 없다」는 코드도 없는 응답, 다음 쪽이 있다면서 빈 쪽이 온 응답, 끝을 밝히지 않았는데 다음 키가 있거나 꽉 찬 응답도 끝까지 받지 못한 목록이다. 이어지면 알림 「증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요」가 나고, 다시 끝까지 오면 「증권사의 목록 조회 회복」이 난다. 올리기 전에 `kis-domestic` 계좌마다(보유가 없는 계좌와 모의투자의 계좌도) `ante broker positions`와 `ante broker order-history`를 한 번씩 부르고, 서버의 로그에 「KIS 연속조회」 경고가 없는지 본다(있으면 올린 뒤 오류가 된다). 올리기 전의 버전은 행의 자리가 없거나 끝을 밝히지 않은 응답을 드러내지 않으므로 올린 직후에 두 명령을 다시 부른다. 둘 다 성공해야 하고, 오류면 그 글을 이슈로 알린다. 보유가 끝까지 오지 않아 대사가 쉬는 동안 포지션의 수량은 그 앞의 값이고, 수량을 쓰는 규칙의 판정은 막는 쪽으로도 여는 쪽으로도 갈릴 수 있다(받은 행으로 하는 대사는 뒤의 릴리스에서 닫는다). 이 알림이나 오류가 되풀이되면 그 글(거래 코드, 쪽, `tr_cont`, 두 키의 있고 없음, 행의 수, `msg_cd`)을 이슈로 알린다 |
| `kis-domestic` 계좌의 보유의 조회(`broker positions`, `broker reconcile`, 서버의 대사와 잔고의 동기화, 모의투자의 체결의 메우기) | 증권사에 대출일별로 물었다. 신용이나 대출이 섞인 종목은 여러 행으로 나뉠 수 있었다 | 종목별로 묻는다. 나뉘던 종목은 합계의 한 행이 되리라고 보고, 현금으로만 산 계좌의 값은 같으리라고 본다. 실제 계좌의 응답으로는 확인하지 못했다. 올린 직후 `kis-domestic` 계좌마다 `ante broker positions`를 부르고 종목의 수와 수량과 평단을 증권사 앱의 보유와 견준다 |
| 제출일이 계좌의 오늘보다 앞선 주문의 취소(전략의 취소, 봇의 정지, 계좌의 정지) | 증권사에 보냈다 | 증권사에 보내지 않고 취소 실패로 끝난다. 실패의 사유는 「지난 날의 주문이라 증권사에 보내지 않았다」다. 그 주문은 체결이 반영되면 체결로 끝나고(받은 체결은 체결 내역이 끝까지 오지 않은 폴도 반영한다), 아니면 체결 내역이 끝까지 온 폴에서 만료로 끝난다 |
| 증권사로 주문을 내는 계좌에서 봇의 정지, 재시작 한도의 소진, 봇의 삭제, 계좌의 정지가 취소하지 못한 주문과, 정지하는 순간 증권사로 보내는 중이던 주문 | 그대로 남았다. 보내는 중이던 주문은 알림도 없었다 | 1분마다 다시 취소한다(첫 번째는 정지에서 1분이 지난 뒤). 취소되거나 끝나면 멈춘다. 취소하지 못해 멈춘 삭제는 주문이 취소되면 곧바로 다시 삭제할 수 있다. 실행 중에 서버가 꺼진 봇의 주문, 자동 재시작을 기다리는 봇의 주문, 멈춘 뒤 체결 콜백이 낸 주문, 다시 시작한 봇의 주문은 건드리지 않는다. 다만 계좌가 정지돼 있는 동안에는 그 계좌의 열린 주문을 모두 취소한다. 다시 낸 취소의 실패에는 「주문 취소 실패」 알림과 `cancel_failed`가 오지 않는다 |
| 봇을 멈춘 뒤 서버를 다시 띄웠을 때 남은 주문 | 이어서 취소하지 않았다(정지된 계좌만 기동에서 한 번) | 그 정지보다 먼저 낸 주문을 이어서 취소한다. 그 정지 뒤에 그 봇이 낸 주문이 하나라도 있으면 이어 가지 않는다. 옛 버전에서 멈춘 봇은 정지된 계좌의 것이 아니면 이어 가지 않는다 |
| 멈춘 봇의 남은 주문의 알림 | 정지의 알림뿐이었다 | 다시 취소해도 남아 있으면 「멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요」가 봇마다 한 번 오고 이어지면 6시간마다 온다. 그 봇에 다시 취소할 열린 주문이 없게 되면 「멈춘 봇의 남은 주문 정리 끝」이 한 번 온다. 서버를 끌 때 취소를 확인하지 못한 주문이 남으면 「서버를 끄는데 취소를 확인하지 못한 주문이 남음 — 직접 확인 필요」가 한 번 온다 |
| 이미 정지된 계좌에 남은 주문 | 봇을 지우거나 계좌를 활성화했다가 다시 정지해야 취소했다 | 정지된 동안 스스로 다시 취소한다 |
| `treasury portfolio value`의 JSON | `currency`가 없었다. 통화가 다른 계좌도 더했다 | `.data`와 `.data.accounts`의 행마다 `currency`가 는다. 원화 계좌만 있으면 `KRW`이고 다른 값은 그대로다. 통화가 섞이면 `total_value`, `daily_pnl`, `daily_return`, `unrealized_pnl`, `currency`가 `null`이고 계좌마다의 값은 `accounts`에 있다. 그때 text는 계좌마다의 표다 |
| `treasury portfolio history`, `report performance`, `strategy summary`의 JSON의 행 | `currency`가 없었다. 통화가 다른 금액도 더했다 | 행마다 `currency`가 는다. 원화만 있으면 `KRW`이고 행의 수는 그대로다. 통화가 섞이면 같은 날짜나 주나 달이 통화마다 한 행이다. 저장된 통화가 원화가 아닌 가짜 증권사와 옛 타입의 계좌도 올리기 전의 거래는 `KRW`로 적혀 있어 기간 요약에서 원화의 행에 든다. text의 표는 원화가 아닌 행이 있을 때만 `currency` 칸이 는다 |
| 통화가 `KRW`가 아닌 가짜 증권사(`test`, `mock`)와 프리셋에 없는 옛 타입의 계좌의 금액의 글(체결 알림, 텔레그램의 자금 현황, 예산 부족의 사유, `treasury`와 `strategy performance`의 text 등) | 「원」이 붙거나 단위 없는 정수였다 | 저장된 통화의 글이다. 달러면 `$12.34`처럼 소수 둘째 자리까지 보인다 |
| 통화가 어긋난 채 저장된 `kis-domestic` 계좌의 일일 성과 요약의 손익, `treasury status`와 봇 정보의 `currency` | 저장된 통화였다 | 원화의 글과 `KRW`다. `account list`와 `account info`는 전처럼 저장된 통화를 보인다 |
| 가상 계좌의 매도 비용(세금 포함) | 증권사 타입과 상관없이 판 금액의 0.245% | 계좌에 저장된 매도 수수료율이다. 프리셋 그대로면 `kis-domestic`의 가상 계좌도 0.245%에서 0.195%로 준다. 비용이 준 만큼 손실이 작게 세여, 가상 계좌의 일일 손실 한도가 판 금액의 0.05%만큼 덜 막는다. 매수도 계좌의 율이고 프리셋 그대로면 전과 같은 0.015%다. 율을 따로 낮춰 둔 가상 계좌는 그 낮춘 율로 셈하므로 한도가 그 차이만큼 더 덜 막는다. 계좌의 율은 `ante account info <계좌>`로 본다. 기록된 거래는 그대로이므로 올린 때를 걸친 성과는 견줄 수 없다. 실전 모드의 계좌는 바뀌지 않는다 |
| `test`와 `mock` 계좌의 수수료율 | 프리셋이 0이었다. 예약에 수수료가 들지 않았다 | 매수 0.015%, 매도 0.195%다. 이미 만든 계좌는 두 율이 모두 0이면 DB 마이그레이션(순번 9)이 이 값으로 한 번 옮긴다. 매수의 예약에 0.015%가 들어, 가용을 모두 쓰는 매수는 `insufficient_budget`으로 거부된다. 가용에 0.015%를 남긴다. 올린 뒤 DB를 되돌리지 않고 옛 버전으로 내려가 만든 `test`와 `mock` 계좌는 다시 올려도 옮겨지지 않는다 |
| 두 수수료율이 모두 0으로 저장된 `kis-domestic` 가상 계좌 | 예약에는 수수료가 들지 않았고 체결에는 0.015%와 0.245%가 들었다 | 같은 마이그레이션이 매수 0.015%, 매도 0.195%로 한 번 옮긴다. 예약에도 0.015%가 든다. 실전 모드의 `kis-domestic` 계좌는 옮기지 않는다 |
| 수수료율이 유한한 0 이상의 수가 아닌 가상 계좌의 주문 | 가상 체결까지 간 주문은 저장된 율을 보지 않고 체결했다 | 체결되지 않는다. 가상 체결까지 간 주문은 실패(`virtual_commission_rate_invalid`)로 끝나며 예약이 풀리고, 경고 로그에 계좌와 율이 남는다. 매수의 율이 무한대이면 매수는 전처럼 그 앞의 예약에서 거부된다(`reserve_amount_invalid`). 매도도 체결되지 않으므로 그 계좌의 보유는 가상으로 팔 수 없다. 새 계좌를 만든다 |
| 옛 버전에서 체결이 많이 쌓여, 저장된 가용이 할당과 지출과 회수에서 셈한 값과 끝자리만큼 어긋난 봇 | 아무 말이 없었다 | 서버를 띄울 때 그 어긋남이 허용 오차를 넘으면 경고 로그(`drifted_available`)가 남는다. 값은 그대로다. 그 봇의 전액 회수는 전처럼 끝자리에서 거부될 수 있다 |
| 삭제된 계좌의 거래에 새로 남는 `currency`와 거래소, 그 계좌의 하루, 서버가 도는 동안 | `KRW`와 `KRX`와 한국 시각이고 경고 로그가 났다 | 그 계좌의 값이다. 삭제된 `kis-domestic` 계좌는 전과 같다 |
| 계좌의 시장을 읽지 못한 거래에 새로 남는 `currency` | `KRW`와 경고 로그 | `XXX`(통화를 정할 수 없음)와 오류 로그. 체결은 전처럼 반영된다 |
| 새 주문이나 정정을 판정하다가 계좌를 다시 읽지 못한 때 | 국내의 거래 시간과 하루로 이어서 판정했다 | 거부된다. 사유는 새 주문이 `OrderRequest preflight error (see logs)`, 정정이 `Rule evaluation error`다 |
| 없는 계좌에 한쪽 날짜만 준 `broker order-history` | 한국의 오늘로 기간을 채워, 뒤집혔으면 `INVALID_DATE_RANGE` | `ACCOUNT_NOT_FOUND`. 종료 코드는 둘 다 1이다 |
| 시간대의 자료가 없는 호스트 | 계좌를 새로 만들 수 없었고 거래 시간의 룰이 모든 주문을 거부했다 | 설치에 `tzdata` 꾸러미가 따라와 정상으로 돈다 |
| 시간대의 자료의 파일이 깨진 호스트 | 서버의 기동이나 주문이 예외로 끝날 수 있었다 | 서버가 뜬다. `kis-domestic` 계좌의 하루는 한국 시각이고, 거래 시간의 룰은 자료를 읽을 때까지 주문을 거부한다. 파일이 있거나 증권사 타입의 프리셋의 시간대면 경고 로그(`ACCOUNT_INVALID_TIMEZONE_LEGACY`)가 호스트의 `tzdata`를 보라고 적는다. 그 밖의 시간대의 파일만 없거나 디렉터리를 볼 권한이 없으면 옳은 이름에도 전처럼 `repair-timezone`을 권한다 |
| 계좌를 찾지 못한 알림(대사, 텔레그램의 봇 정지)의 종목 | `KRX`의 종목명이 붙었다 | 종목 코드만 나온다 |
| 봇의 정지나 서버의 종료가 처리의 도중에 끊은 취소와 정정, 증권사로 보내기 전에 끊은 새 주문 | 전략에 아무 통보도 오지 않았다. 매수의 예약은 다음 정지까지 남을 수 있었다 | 취소는 `cancel_failed`와 알림 「주문 취소 실패」, 정정은 `modify_rejected`(사유 `modify_interrupted`), 새 주문은 `failed`가 온다. 끊긴 취소와 정정은 실제로는 됐을 수 있으니 열린 주문을 확인한다. 새 주문은 매수의 예약이 바로 풀리고 `trade list`에 `failed`의 행이 남는다. 스톱지정가면 알림 「스톱지정가를 내지 못함 — 직접 확인 필요」도 난다 |
| 게이트웨이가 주문 기록을 읽지 못한 취소와 정정 | 전략에 아무 통보도 오지 않았고 취소는 증권사로 나가지 않았다 | 취소는 표시할 값의 조회가 실패해도 이어 가고, 주문 기록을 끝내 읽지 못하면 `cancel_failed`가 온다. 정정은 나가지 않고 `modify_rejected`가 온다 |

---

## v0.13.0에서 올린 뒤 달라지는 것

v0.12.0에서 바로 올려도 해당합니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| 실행에 실패한(`execution_failed`) 결재의 거절 | `rejected`. 요청자가 `approval reopen`으로 다시 올릴 수 있음 | `abandoned`로 종결된다. `approval reject`의 `.data.status`도 `abandoned`다. 그 결재의 `approval reopen`은 오류로 끝나므로, 고쳐서 올리려면 새 결재를 낸다. `pending`인 결재의 거절은 그대로 `rejected`다 |
| 결재의 `status` | `pending`, `approved`, `execution_failed`, `rejected`, `on_hold`, `expired`, `cancelled` | `abandoned`가 는다(`approval list`·`info`·`audit-types`의 출력, `--status`, 처리 완료 알림의 「결과」). 전에 `rejected`로 끝난 건은 바뀌지 않는다 |
| 만료된 토큰의 오류 문구(코드 `auth_failed`는 그대로) | 누구에게나 `ante member rotate-token`을 안내 | master에게는 `ante member recover-token`을, 그 밖의 멤버에게는 master의 `ante member rotate-token`을 안내한다 |
| 일치하는 멤버가 없는 토큰의 오류 문구(코드 `auth_failed`는 그대로) | `인증 실패: 인증 실패` | 재발급이나 패스워드 재설정으로 무효가 됐을 수 있다는 설명과 다시 받는 길이 붙는다 |
| `member reset-password`의 성공 문구(`message`와 text 출력) | `패스워드가 변경되었습니다.` | 그 뒤에 기존 토큰이 무효가 됐다는 것과 `ante member recover-token`의 안내가 붙는다 |
| `member reset-password`의 JSON의 `data`와 text 출력 | `data`가 `{}` | `.data.warnings`(문자열의 배열)가 늘 있다. 새 패스워드가 8자 미만이면 경고 하나가 담기고 text에는 둘째 줄로 나온다. 재설정은 그대로 성공한다 |
| 새 명령 `member recover-token` | 없음 | master가 현재 패스워드(`--password-env` 또는 `--password-file`)로 자기 토큰을 다시 받는다. 새 토큰은 `.data.token`에 한 번만 나오고 옛 토큰은 즉시 무효가 된다 |
| 실시간 시세의 연결 실패와 끊김의 알림(「실시간 시세 연결 실패」, 「실시간 시세 끊김」) | 있다 | 없다. 스톱지정가는 증권사가 지켜본다 |
| 「Broker 연결 실패」나 「Treasury 잔고 동기화 실패」를 알린 계좌의 회복 | 로그에만 남는다 | 그 계좌의 거래 준비가 모두 돌아오면 「계좌 거래 준비 회복」(info)이 한 번 온다. 일부만 돌아온 동안에는 오지 않는다 |
| 감사 로그의 첫 정리 | 기동하고 하루를 기다린 뒤 처음 돌았다(하루 안에 재기동이 되풀이되면 돌지 않았다) | 기동 뒤 곧 한 번 돌고, 그 뒤 하루에 한 번 돈다. 올린 뒤 첫 기동에서 보존 기간(`audit.retention_days`, 기본 90일)이 지난 감사 로그가 지워지고 되돌릴 수 없다. 남기려면 올리기 전에 DB의 사본을 뜨거나, 보존 기간을 늘리거나 0으로 둔다 |
| `audit.retention_days`에 정수가 아닌 값(`90.0`, `true`) | 서버가 뜨고 그 값을 일수로 썼다(`true`는 1일) | 기동을 거부한다(`ConfigError`, 종료 코드 1). 정수로 고친다. 문자열은 전에도 서버가 뜨지 못했다 |
| 이벤트 로그의 정리 | 지우지 않았다(`db.event_log_retention_days`는 읽지 않았다) | 기동 뒤 곧 한 번, 그 뒤 하루에 한 번 보존 기간(기본 30일)이 지난 이벤트를 지운다. 주문 요청과 외부 시그널은 남는다. **올린 뒤 첫 기동에서 지워지는 것은 되돌릴 수 없다** — 올리기 전에 [이벤트 로그의 첫 정리](#이벤트-로그의-첫-정리)를 본다 |
| 거부되거나 실패한 거래의 `order_id`(`trade info`의 `.data.order_id`) | `null` | 그 주문 요청의 ID(문자열). 올리기 전에 저장된 거래는 그대로 `null`이다. 거부와 실패는 `status`로 가린다 |
| `db.event_log_retention_days`에 정수가 아닌 값(`30.0`, `true`, `"30"`) | 읽지 않았다 | 기동을 거부한다(`ConfigError`, 종료 코드 1). 정수로 고친다 |
| 전날의 스냅샷이 없는 날의 `daily_pnl`(`treasury snapshot`·`treasury portfolio`) | 첫날이나 보고 시각에 서버가 꺼져 있던 다음 날에 평가액 전체에서 순매수를 뺀 값 | `0`. 이미 저장된 행은 바뀌지 않는다 |
| 기한이 지난 결재의 승인 | 만료 처리가 돌기 전이면 승인되고 실행됐다 | `pending`이면 만료(`expired`)로 바뀌고 `APPROVAL_STATUS_CONFLICT`로 거부된다. 기한이 이미 지난 새 요청은 전결되지 않는다 |
| 기한이 지난 실행 실패(`execution_failed`) 결재의 재승인 | 승인되고 다시 실행됐다 | `APPROVAL_STATUS_CONFLICT`로 거부되고 상태는 그대로다. 거절하거나 철회한 뒤 새 결재를 낸다 |
| 전략의 주문 유형 `stop` | 실전 모드의 계좌에서 등록되고 발동했다. 가상 모드의 계좌에서는 등록만 되고 발동하지 않았다 | 모든 계좌에서 거부된다. 올리기 전에 [없어진 스탑 주문](#없어진-스탑-주문)을 본다 |
| 가상 모드의 계좌와 모의투자 계좌의 `stop_limit` | 모의투자는 발동했고, 가상 모드는 등록만 되고 발동하지 않았다 | 거부된다 |
| 실전투자 계좌의 `stop_limit` | 시스템이 시세를 지켜보다가 지정가 주문을 냈다 | 증권사의 스톱지정가 주문으로 나간다. 전략에 오는 상태, 매수의 예산, 정지의 동작이 달라진다. 올리기 전에 [증권사로 나가는 스톱지정가](#증권사로-나가는-스톱지정가)를 본다 |
| 계좌가 받지 않는 유형의 거부 | 사유가 `Invalid order type`으로 시작하고 알림이 없었다 | 사유가 `Order type not accepted by this account`로 시작하고 받는 유형을 적는다(유형이 문자열이 아니면 그대로 `Invalid order type`으로 시작한다). 「받지 않는 주문 유형 — 주문을 내지 않음」 알림이 온다(매도는 error, 매수는 warning). 같은 주문은 6시간이 지나야 다시 알린다 |
| 가격이 틀린 `stop_limit`의 거부 | 전략만 알았다 | `price`나 `stop_price`가 없거나 0 이하이거나 유한한 수가 아니면 「스톱지정가의 가격이 틀려 주문을 내지 않음 — 직접 확인 필요」 알림도 온다(매도는 error, 매수는 warning). 같은 주문은 6시간이 지나야 다시 알린다 |
| 스톱지정가의 제출 실패 | 등록의 실패는 계좌 상태(정지, 확인 실패)나 삭제 중인 봇이 까닭이 아니면 전략만 알았다 | 증권사로 내지 못하면 「스톱지정가를 내지 못함 — 직접 확인 필요」 알림도 온다(매도는 error, 매수는 warning). 계좌의 정지나 확인 실패나 준비 안 됨, 삭제 중인 봇, 접수 여부 미상이 까닭이면 그 알림만 온다. 같은 봇, 전략, 종목, 방향, 오류 코드는 6시간이 지나야 다시 알린다 |
| 봇과 계좌를 멈춘 결과의 글(「봇 중지」, 「계좌 정지 — 주문 정리 결과」, 「봇 감독자 결함」 알림과 텔레그램 `/stop`의 응답) | `스탑 주문 만료: N건` 줄이 있다 | 그 줄이 없다. 취소한 스톱지정가는 `미체결 주문 취소`의 수에 든다. 「봇 감독자 결함」에는 아직 내지 않은 취소와 정정을 버리는 데 실패했을 때만 `대기 액션 버림: 실패` 줄이 있다. CLI의 JSON은 그대로다 |
| 접수된 스톱지정가의 추적 기록이 없음 | 없음 | 「스톱지정가의 추적 기록이 없음 — 직접 확인 필요」(error) 알림이 온다. 봇을 멈춰도 취소되지 않을 수 있으므로 증권사에서 그 주문을 직접 확인한다 |
| `stop`을 쓴 전략의 백테스트 | 조건이 맞으면 체결됐다 | 체결되지 않고 로그의 경고만 남는다 |
| 미체결 주문의 칸(전략의 `ctx.get_open_orders()`, `signal connect`의 `open_orders`) | 여덟 칸 | 뒤에 `order_type`, `stop_price`, `submitted_date`가 는다. 올리기 전에 낸 주문의 `stop_price`는 `null`이다 |
| DB의 `order_tracker` 표 | `stop_price` 칸이 없음 | 첫 기동의 마이그레이션(순번 8)이 칸을 더한다. 있던 행은 빈 값이다 |
| 증권사로 낸 스톱지정가의 감시 | 없음 | 증권사의 주문 내역이 낸 주문과 어긋나면 error 알림이 온다. 「스톱지정가와 맞아떨어지는 모르는 체결」, 「스톱지정가의 조건 가격이 다름」, 「스톱지정가가 증권사의 주문 내역에 없음」, 「스톱지정가가 증권사에서 거부되거나 취소됨」(모두 뒤에 「— 직접 확인 필요」가 붙는다)의 넷이다. 받으면 증권사 앱에서 그 주문과 보유를 확인한다. 자동으로 고치지 않는다 |

### 없어진 스탑 주문

**손절을 `"stop"`으로 내는 전략은 올린 뒤 보호되지 않습니다.** 봇을 시작하기 전에 합니다.

1. 전략 파일에서 `"stop"`과 `"stop_limit"`을 찾습니다(파일의 자리는 `ante strategy info <이름>`).
2. `"stop"`은 실전투자 계좌이면 둘 가운데 하나로 옮깁니다.
   - `"stop_limit"`: `price`(지정가)와 `stop_price`(조건 가격)가 모두 있어야 합니다. 하나라도 없으면 거부되고 알림이 옵니다. 급락해서 가격이 지정가 아래로 지나가면 체결되지 않을 수 있습니다. 장이 끝나면 사라지고, 봇을 멈추면 취소를 요청합니다.
   - 전략이 스텝에서 가격을 보고 시장가를 냅니다. 봇이 멈추면 이것도 듣지 않습니다.
3. 가상 모드의 계좌와 모의투자 계좌는 `"stop_limit"`도 받지 않으므로 뒤의 길만 있습니다.
4. 옛 서버에 등록돼 있던 스탑은 그 서버를 끄면 사라집니다. 올린 뒤 전략이 손절을 다시 냈는지 봅니다.

백테스트도 달라집니다.

- `"stop"`을 쓴 전략을 다시 백테스트하면 그 주문은 체결되지 않습니다. **결과에는 손절이 없었다는 표시가 없고 수익률이 손절 없이 계산됩니다.** 옛 결과와 견주지 마세요.
- `"stop_limit"`은 시그널을 낸 봉의 가격으로 한 번만 판정합니다. 걸어 두고 뒤의 시세로 발동하는 실전투자와 결과가 다릅니다.

### 증권사로 나가는 스톱지정가

실전투자 계좌의 `"stop_limit"`이 시스템의 메모리가 아니라 증권사에 걸립니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| 전략과 `signal connect`에 오는 상태 | `stop_registered`, `stop_triggered`, `stop_expired` | 오지 않는다. 다른 주문과 같은 `submitted`, `rejected`, `failed`, `cancelled`, `cancel_failed`가 오고, 정정하면 `modify_rejected`가 온다 |
| 매수의 예산 | 발동할 때 잡았다 | 낼 때 지정가로 잡는다. 걸어 둔 만큼 다른 매수에 쓸 예산이 준다 |
| 규칙의 평가 | 등록할 때와 발동할 때 두 번 | 낼 때의 보유로 한 번 평가하고 발동 때 다시 보지 않는다 |
| 발동했지만 체결되지 않음 | 새 지정가 주문이 열렸다 | 같은 주문이 지정가로 남아 열려 있다 |
| 장이 끝남 | `stop_expired`가 왔다 | 증권사에서 사라지고 통보가 없다. `ctx.get_open_orders()`에는 다음 날 만료로 적을 때까지 남으므로 `submitted_date`를 본다. 매수의 예산도 그때 풀린다 |
| 전략의 취소와 정정 | 듣지 않았다 | 취소는 듣고 정정은 거부된다. 취소는 증권사의 답을 기다리고 그동안 전략의 뒤 액션이 밀린다 |
| 장 전에 낸 주문 | 거래 시간 규칙(실전 국내 계좌는 기본으로 켜져 있고 09:00에서 15:30)이 먼저 거부했다. 규칙을 끄거나 넓힌 계좌에서는 등록되어 장을 기다렸다 | 규칙의 거부는 그대로이고 그 거부에는 알림이 없다. 규칙을 끄거나 넓힌 계좌에서는 증권사가 받는 시간(증권사들의 안내로 08:30에서 15:30) 밖이면 증권사가 거부하고 알림이 온다 |
| 내는 데 걸리는 시간 | 증권사를 기다리지 않았다 | 증권사의 답을 기다린다. 같은 스텝의 뒤 시그널이 밀린다 |
| 봇 정지 | 곧바로 죽었다 | 주문마다 차례로 취소를 요청한다. 닿기 전에는 발동할 수 있다. 실패하면 알림이 온다. v0.14.0은 스스로 다시 취소하지 않고, 그 뒤의 릴리스는 [1분마다 다시 취소한다](#v0140에서-올린-뒤-달라지는-것). 장이 끝난 뒤에 멈춰도 취소를 내고, 거부되면 실패로 알린다. 콜백이나 외부 시그널이 낸 주문이 정지하는 순간 증권사의 답을 기다리고 있었으면 그 정지가 취소하지 않고 결과에도 들지 않는다. 정지한 뒤 증권사에서 확인한다 |
| 계좌 정지(`account suspend`, `system halt`) | 곧바로 죽었다 | 봇들이 멈춘 뒤 차례로 취소한다. 그 사이에 발동할 수 있다. 답을 기다리던 주문은 봇 정지와 같이 남을 수 있다 |
| 서버를 끔 | 사라졌다 | 증권사에 남는다. 다시 띄운 뒤 쉬는 봇을 `bot stop`해도 취소하지 않는다. 취소하려면 계좌를 정지하거나, 봇을 지우거나, 봇을 시작한 뒤 멈추거나, 증권사에서 직접 한다. 계좌가 이미 정지돼 있으면 옮기는 법 5를 본다 |
| 걸어 둔 매도와 같은 보유의 다른 매도 | 서로 막지 않았다 | 매도 가능 수량을 묶어 다른 매도가 거부될 수 있다(추론입니다. 증권사의 문장으로 확인하지 못했습니다) |
| 걸어 둔 매수와 같은 종목의 새 매수 | 서로 막지 않았다 | 보유가 없고 60초가 지나면 새 매수가 거부된다. 열린 지정가와 같다 |
| 걸어 둔 매도와 증권사에서 직접 한 매도 | 바로 보정됐다 | 걸어 둔 수량 안이면 그 주문이 끝날 때까지 보정하지 않는다. 열린 지정가와 같다 |
| 체결의 조회 | 등록된 스탑만 있으면 쉬었다 | 열린 스톱지정가가 있는 동안 60초마다 증권사의 주문 내역을 조회한다 |

옮기는 법:

1. 전략과 `signal connect`를 듣는 프로그램에서 `stop_registered`, `stop_triggered`, `stop_expired`를 찾아 그 분기를 없앱니다. 세 상태는 없어졌고, 기다리는 코드는 오류 없이 아무것도 받지 못합니다.
   - `stop_registered`가 하던 일은 `submitted`가 그대로 잇지 않습니다. `submitted`는 모든 주문 유형에 오고, 유형, 수량, 조건 가격, 지정가가 없습니다. 손절이 걸렸는지는 그 `order_id`를 열린 주문의 조회에서 찾아 `order_type`, `stop_price`, `submitted_date`로 확인합니다. 수량은 `ordered_qty`이고, 지정가는 조회에도 없습니다. 옛 스탑 ID(`stop_order_id`)는 없어졌습니다.
   - `stop_triggered`는 짝이 없습니다. 열린 주문과 체결로 압니다.
   - `stop_expired`는 짝이 없습니다. 열린 주문의 `submitted_date`로 압니다.

   손절이 오늘 걸려 있는지는 [스톱지정가로 손절 걸기](strategy.md#스톱지정가로-손절-걸기)의 예시처럼 봅니다.
2. 매수 스톱지정가를 여럿 거는 전략은 그 금액의 합만큼 예산이 있는지 봅니다.
3. 손절을 걸어 둔 채 시장가로 파는 전략은 먼저 취소하고 `cancelled`를 본 뒤 팔게 고칩니다.
4. 장 전에 스탑을 내던 전략은 계좌의 거래 시간(기본 09:00부터)에 들어선 뒤에 내게 고칩니다.
5. v0.14.0에서 이미 정지된 계좌에 남은 주문을 취소하려면 봇을 지우거나, 계좌를 활성화한 뒤(`ante account activate <계좌 ID>`) 다시 정지합니다. 정지된 채로 다시 정지하면 취소하지 않습니다. 그 뒤의 릴리스는 정지된 동안 스스로 다시 취소합니다.

### 이벤트 로그의 첫 정리

올린 뒤 첫 기동에서 보존 기간이 지난 이벤트가 지워지고 되돌릴 수 없습니다. DB 파일의 크기는 줄지 않고 빈 자리를 다시 씁니다.

보존 기간이 지나면 사라지는 것:

- `bot logs`의 스텝 기록
- 스탑 주문의 ID와 등록 시각의 짝
- 올리기 전에 저장된 거부와 실패의 거래 행과 그 주문 요청을 잇는 길(요청은 남지만 그 행에는 `order_id`가 없습니다. 보존 기간 안에는 거부나 실패의 이벤트로 찾습니다)
- 실행되지 못한 취소와 정정의 사유

남는 것:

- 주문 요청의 사유의 원문(체결, 취소, 정정, 거부, 실패의 거래 행은 `order_id`로 찾습니다. 위에 적은 올리기 전의 거부와 실패의 행은 빠집니다)
- 외부 시그널의 근거와 부가 정보의 원문

사라지는 것을 남기려면 올리기 전에 둘 가운데 하나를 합니다.

- **사본을 뜬다**: 서버를 멈춘 뒤 DB를 `-wal`·`-shm`까지 복사합니다. `ante update`의 자동 백업은 최근 3개만 남으므로 오래 둘 사본은 따로 뜹니다.
- **기간을 바꾼다**: `system.toml`의 `[db]`에 `event_log_retention_days`를 일수로 적습니다. 지우지 않으려면 `0`으로 적습니다.

`config set`으로는 바뀌지 않습니다. `config get`은 `system.toml`과 다른 값을 낼 수 있으므로, 적용된 값은 기동 로그의 「이벤트 로그 정리 스케줄러 시작 (보존: 30일, 주기: 24시간)」으로 확인합니다. `0`이면 「이벤트 로그 자동 정리 비활성화 (retention_days=0)」이 나옵니다.

## v0.12.0에서 올리기 전에 볼 것

확인하는 명령은 v0.12.0의 것이고, 그 버전의 조회 명령의 JSON에는 봉투가 없습니다. 올린 뒤에 새 버전으로 하는 단계는 「올린 뒤」로 따로 적었습니다. 표를 먼저 읽고, 실제 순서는 [올리는 차례](#올리는-차례)를 따르세요.

### 돈과 주문

| 걸리는 것 | 확인 | 푸는 길 |
|-----------|------|---------|
| **읽지 않는 키나 틀린 값이 저장된 계좌 규칙.** 그 유형이 읽지 않는 키(`max_loss_pct`, `max_daily_loss_rate`, `allowed_hours_start` 등), 범위 밖의 값, 형식 밖의 거래 시간, 문자열이 아닌 `id`, 문자열 `priority`(혼자면 막히지 않지만 `rule update`는 흠으로 본다). 꺼 둔 항목도 걸린다. 올리면 그 계좌의 주문이 취소 말고 모두 막히고(청산 매도와 정정도 거부된다) 알림이 나간다. v0.12.0은 저장된 규칙을 실을 때 이런 값을 거부하지 않았으므로 한도가 의도와 달랐을 수 있다. 쓸 키가 없는 항목은 그 유형의 기본값으로 돌았다: `daily_loss_limit` 5퍼센트, `total_exposure_limit` 20퍼센트, `position_size`·`unrealized_loss_limit` 10퍼센트, `trade_frequency` 시간당 10건, `trading_hours`는 계좌의 거래 시간. 범위 밖의 값은 적힌 대로 돌았고(`5`는 500퍼센트), NaN과 음수는 한도로 듣지 않을 수 있었고, 숫자가 아닌 값은 주문이 거부될 수 있었다 | 올리기 전: 계좌마다 `ante config get accounts.<계좌>.rules --format json`의 값과 `source`를 적어 두기만 한다(`CONFIG_KEY_NOT_FOUND`이면 해당 없음). `config get`이 다른 오류로 끝나면 값은 `ante config history accounts.<계좌>.rules`에서 본다. 이 버전의 `rule list`는 저장된 규칙을 보이지 않는다. 올린 뒤, 서버를 띄우기 전: 계좌마다 `ante rule list --account <계좌>`. `RULE_CONFIG_ERROR`이면 걸린 것이고, stderr의 로그가 걸린 유형과 키를 하나씩 알린다(파이썬의 트레이스백이 섞여 나온다) | 올리기 전에 고치지 않는다(예외는 [둘째 항목에 든 포지션 크기의 한도 0](#둘째-항목에-든-포지션-크기의-한도-0을-푸는-길)뿐이다) — v0.12.0의 `rule update`는 틀린 키를 다시 받고, `--disabled`를 빼면 꺼 둔 규칙을 켜고, 서버가 떠 있으면 `source`가 `static`인 계좌의 다른 유형을 잃는다. 올린 뒤, 서버를 띄우기 전: 걸린 유형마다 `ante rule update <유형> --account <계좌> --param <키>=<값>`. **유지할 파라미터를 모두 적는다** — 적지 않은 것은 사라지고 기본값으로 돈다. 적는 값이 의도와 맞는지, v0.12.0에서 돌던 값보다 느슨해지지 않는지 본다. 꺼 둔 규칙은 꺼진 채 남는다. 옛 `max_loss_pct`는 퍼센트이고 `max_daily_loss_percent`는 비율이다. **비율로 적는다**(3퍼센트는 `0.03`, `1`은 100퍼센트). `rule list`가 성공할 때까지 되풀이하고, 값은 `ante config get accounts.<계좌>.rules`로 본다. `source`가 `static`이면 `rule update` 대신 `system.toml`의 그 값을 고친다 |
| **쓸 수 없는 항목이나 목록이 아닌 규칙.** 등록되지 않은 `type`(꺼진 항목도), 사전이 아닌 항목, 규칙 전체가 목록이 아닌 값(`config set`으로 넣은 문자열)이나 NaN 등 읽을 수 없는 저장값. 결과는 윗줄과 같다. 등록되지 않은 유형은 v0.12.0에서도 적용되지 않았다. 목록이 아니거나 읽을 수 없는 저장값은 v0.12.0이 통째로 무시해, `system.toml`의 그 계좌의 규칙이나(있으면) 브로커의 기본 규칙만 돌았다 | 윗줄과 같다. 올리기 전의 값은 꼭 JSON으로 적어 둔다(text에서는 문자열과 목록이 같아 보인다). `system.toml`의 그 계좌의 규칙도 적어 둔다 | 올린 뒤, 서버를 띄우기 전: 이미 저장돼 있고 유효한 유형 하나의 `ante rule update <유형> --account <계좌>` 한 번이 쓸 수 없는 항목을 버리고 `dropped_items`로 알린다. **그 유형에 적어 둔 파라미터를 모두 붙인다** — `priority`가 문자열인 항목은 유효해 보여도 적지 않은 것이 사라진다. 저장되지 않은 유형을 주면 그 규칙이 기본값으로 새로 생긴다. 유효한 유형이 없으면 실제로 둘 규칙을 파라미터까지 적어 저장한다. 등록되지 않은 유형으로 적었던 한도가 필요하면 맞는 유형으로 저장한다. **목록이 아니거나 읽을 수 없는 저장값은 통째로 버려진다**: `system.toml`에 그 계좌의 규칙이 있으면 그것에서, 없으면 빈 목록에서 다시 시작하므로 적어 둔 유형을 모두 다시 저장하고, 꺼 두었던 유형에는 `--disabled`를 붙인다. 이때 `system.toml`의 규칙이 실제로 돌던 한도이므로, 다시 저장하는 값이 그것보다 느슨해지거나 그것을 끄지 않는지 본다. 첫 저장 뒤에는 나머지가 없어도 `rule list`가 성공한다. 성공은 다 되살렸다는 뜻이 아니므로 적어 둔 값과 견준다. `source`가 `static`이면 `rule update` 대신 `system.toml`에서 그 항목을 지운다 — `rule update`는 `system.toml`의 규칙을 DB로 옮겨 적고, 그 뒤로는 `system.toml`을 고쳐도 듣지 않는다 |
| **같은 유형의 항목이 둘 이상이고, 둘째부터의 항목에 첫 줄의 흠이 있는 규칙.** v0.12.0은 켜진 항목을 모두 평가했으므로 가장 엄한 한도가 돌았다. 올린 뒤에는 어느 유형의 `rule update`든 흠이 있는 둘째부터의 항목을 버리고, **느슨한 첫 항목만 남아도 `rule list`는 성공한다** | 올리기 전에 적어 둔 값에서 같은 `type`이 둘 이상인지 본다 | 올린 뒤, 서버를 띄우기 전: 켜져 있던 항목들에서 키마다 가장 엄한 값을 골라 `ante rule update <유형> --account <계좌> --enabled --param <키>=<값>`으로 모두 적는다(키가 없던 항목은 첫 줄의 기본값으로 치고, 거래 시간은 겹치는 구간으로 한다. 음수와 `position_size`의 0은 고르지 말고 둘 한도를 다시 정한다. 다른 유형의 0은 엄한 한도였으므로 그대로 옮긴다). 첫 항목이 꺼져 있었으면 `--enabled`가 있어야 한도가 산다. 켜진 항목이 하나도 없었으면 `--enabled`를 뺀다. `config get`으로 결과를 본다. `source`가 `static`이면 `system.toml`에서 둘째 항목을 **지우지 말고** 첫 줄처럼 값을 고친다 |
| **켜진 `position_size` 규칙의 한도에 0이 저장된 계좌.** v0.12.0은 `max_position_percent`와 `max_position_amount` 가운데 하나라도 0이면 두 한도를 모두 적용하지 않았다. 올리면 0은 모두 막는다는 뜻이 되어 그 계좌의 매수가 거부되고(매수 정정도 거부될 수 있다), 새 매수가 거부될 때마다 알림이 나간다. 매도와 취소는 된다. 다른 유형의 0은 매수에는 뜻이 그대로 가장 엄한 한도다. `trade_frequency`의 0은 v0.12.0에서 매도도 막았지만 올린 뒤에는 매도를 막지 않는다. 유형마다 세는 것이 달라져(0이 아닌 한도도 같은 기준으로 센다) 답이 바뀌는 자리는 [값이 달라지는 것](#값이-달라지는-것)에 있다 | 올리기 전: 첫 줄에서 적어 둔 값(`ante config get accounts.<계좌>.rules --format json`)에서 `type`이 `position_size`인 항목마다 두 키를 본다. `enabled`가 `false`인 항목은 해당 없다. 올린 뒤의 `rule list`는 이것을 알리지 않는다. 대기 중인 규칙 변경 결재(`ante approval list --status pending --type rule_change --format json`의 ID마다 `ante approval info <ID> --format json`)도 본다 | 모두 막으려던 것이면 그대로 둔다. 아니면 올린 뒤, 서버를 띄우기 전: `ante rule update position_size --account <계좌> --param max_position_percent=<비율> --param max_position_amount=<금액>`. **두 키를 모두 적는다** — 저장된 0은 적지 않으면 남아서 계속 막고, 저장된 적 없는 비율은 10퍼센트로 돈다. 0은 고르지 말고 두 한도를 다시 정한다. 둘 가운데 작은 쪽이 한도다. 비율만 쓰려면 금액을 봇의 예산보다 크게, 금액만 쓰려면 비율을 `1`(봇 예산의 100퍼센트)로 적는다. 종목당 한도를 쓰지 않으려면(v0.12.0에서 돌던 상태) `ante rule update position_size --account <계좌> --disabled`로 그 규칙을 끈다. 결과는 `config get`으로 본다. `source`가 `static`이면 `rule update` 대신 `system.toml`의 그 값을 고친다. 대기 결재의 0은 거절하고 새 값으로 다시 낸다. 같은 유형의 둘째부터의 항목에 든 0은, 저장값(`source`가 `dynamic`)인 계좌에서는 올린 뒤 명령으로 고칠 수 없고 첫 항목을 꺼도 계속 매수를 막는다. 매도와 취소는 되므로, 매수가 필요 없으면 그대로 두어도 된다. 올리기 전에 푸는 길은 [아래](#둘째-항목에-든-포지션-크기의-한도-0을-푸는-길)에 있다 |
| **미체결 주문.** v0.12.0의 봇 정지는 증권사의 주문을 취소하지 않는다. 남기고 올리면 새 버전이 그 주문의 예약을 알지 못하고, 날을 넘긴 주문은 만료로 처리된다 | 증권사 앱의 미체결 목록(매수와 매도)으로만 확인한다. v0.12.0에는 미체결을 보는 명령이 없다. `treasury status`의 `total_reserved`는 봇을 멈추면 주문이 살아 있어도 풀리므로, 0이어도 미체결이 없다는 뜻이 아니다 | 봇을 모두 멈추고, 증권사에서 취소하고, 목록이 빈 것을 본 뒤 서버를 멈춘다 |
| **되살아나는 봇.** v0.12.0의 서버는 다시 뜰 때 봇을 되살리지 않았다. 올리면 DB에 남은 삭제되지 않은 봇이 대부분 「생성됨」으로 돌아온다(시작하지는 않는다). 삭제된 계좌의 봇, 설정이 잘못된 봇, 전략을 준비하지 못한 봇은 건너뛰고 로그 「봇 복원 건너뜀」이 남는다 | 미체결 주문을 비우고 서버를 멈춘 뒤 `ante bot list`, 지우려는 봇마다 `ante bot positions <봇>`(가상 계좌의 보유는 v0.12.0의 DB에 없어 비어 보인다) | 올리기 전에, 보유가 없고 쓰지 않는 봇만 `ante bot remove <봇> --yes`. **보유가 남은 봇은 지우지 않는다** — 멈춘 서버의 삭제는 보유를 묻지도 청산하지도 않고 예산을 환수한다. 지운 ID는 올린 뒤 다시 쓸 수 없다. 돌리던 봇은 올린 뒤 직접 시작한다 |
| **지웠던 ID로 다시 만든 봇.** v0.12.0은 지운 봇의 ID를 다시 받았지만, DB의 그 봇은 삭제된 채 남는다. 올리면 그 봇만 알림도 로그도 없이 돌아오지 않는다. 예산은 묶인 채 남아 미할당이 그만큼 작고, 보유는 맡을 봇이 없다. 올린 뒤에는 같은 ID의 생성은 `BOT_ALREADY_EXISTS`로, 그 봇의 시작·정지·삭제·할당·회수는 `BOT_NOT_FOUND`로 거부된다 | 서버를 멈춘 뒤 `ante treasury budgets`에는 있는데 `ante bot list`에는 없는 봇을 찾는다. `ante bot info <봇>`의 상태가 `deleted`이면 걸린 것이다(떠 있는 서버에서는 `deleted`로 보이지 않는다). 예산을 준 적 없는 봇은 이 견줌에 나오지 않으므로 `bot info`로 직접 본다 — 묶인 예산이 없으니, 보유도 없으면 새 ID로 만들면 된다. 보유가 있으면 행을 고치는 명령도 `0`을 답하므로 이 안내로 풀 수 없다. 이미 올렸으면: 서버를 멈춘 뒤 `treasury budgets`에는 있는데 `bot list`에는 없고 `bot info`가 `BOT_NOT_FOUND`인 봇이다 | [지웠던 ID로 다시 만든 봇을 푸는 길](#지웠던-id로-다시-만든-봇을-푸는-길) |
| **스탑 주문(`stop_limit`)이 처음으로 실제로 나가고 발동한다.** v0.12.0에서는 어느 설치에서도 발동하지 않았다. 올린 뒤에는 실전 모드의 `kis-domestic`, 실전투자 계좌에서 전략이 내는 대로 곧바로 증권사의 스톱지정가 주문으로 나가고, 서버를 꺼도 증권사에 남아 발동할 수 있다([증권사로 나가는 스톱지정가](#증권사로-나가는-스톱지정가)). v0.13.0에서는 시스템이 시세를 지켜보다가 조건이 맞으면 주문을 냈고, `stop`도, 증권사의 모의투자 계좌도 그랬다. 그 다음 릴리스부터 `stop`은 모든 계좌에서, `stop_limit`은 가상 계좌와 모의투자 계좌에서 거부된다([없어진 스탑 주문](#없어진-스탑-주문)). 옛 서버에 등록돼 있던 스탑은 넘어오지 않고, 전략이 다시 내는 것부터다 | 전략 파일에서 `stop`과 `stop_limit`을 찾는다(파일의 자리는 `ante strategy info <이름>`) | 봇을 시작하기 전에 트리거 가격과 수량을 다시 본다. 발동을 바라지 않으면 전략을 고쳐 전략의 새 버전을 제출하기 전에는 시작하지 않는다 |

#### 지웠던 ID로 다시 만든 봇을 푸는 길

먼저 서버가 멈춘 동안 그 봇의 이름과 전략(`ante bot info <봇>`), 계좌(`ante treasury budgets`의 `account_id`), 보유(`ante bot positions <봇>`)를 적어 둡니다. 서버를 띄운 뒤에는 볼 수 없습니다. 가상 계좌의 보유는 v0.12.0의 DB에 없어 늘 비어 보입니다. 푸는 것은 DB를 떠 둔 뒤에 합니다.

**보유가 없는 봇**은 올리기 전에 v0.12.0의 명령으로 지웁니다.

1. v0.12.0의 서버를 다시 띄웁니다. 이 버전은 봇을 되살리지 않으므로 도는 봇이 없습니다.
2. `ante bot create --id <봇> --name <이름> --strategy <전략> --account <계좌>`로 같은 ID를 다시 만들고, 시작하지 않은 채 `ante bot remove <봇> --yes`로 지웁니다.
3. 서버를 멈추고 `ante treasury budgets`에 그 봇이 없는 것을 봅니다. 예산은 미할당으로 돌아왔습니다. 봇이 더 필요하면 새 ID로 만듭니다.

만들기가 거부되면(정지된 계좌는 `ACCOUNT_SUSPENDED`, 전략 파일을 읽지 못하면 `STRATEGY_LOAD_ERROR` 등) 서버를 멈추고 아래처럼 행을 고친 뒤, 서버를 띄우지 않은 채 `ante bot remove <봇> --yes`로 지웁니다.

**보유를 이어 가려는 봇과 이미 올린 뒤에 찾은 봇**은 명령만으로 풀 수 없습니다. 보유가 남은 봇을 지우면 보유를 맡을 봇이 없어집니다. 서버를 멈추고 DB(`-wal`·`-shm`까지)를 떠 둔 뒤, 서버를 돌리는 사용자로 그 봇의 행만 고칩니다. `<DB>`는 설정 디렉터리 아래의 `ante config get db.path`입니다.

```bash
python3 -c "import sqlite3, sys; c = sqlite3.connect('file:' + sys.argv[1] + '?mode=rw', uri=True); print(c.execute('UPDATE bots SET status = ? WHERE bot_id = ? AND status = ? AND EXISTS (SELECT 1 FROM bot_budgets WHERE bot_budgets.bot_id = bots.bot_id)', ('created', sys.argv[2], 'deleted')).rowcount); c.commit()" <DB> <봇>
```

`1`이 나오고 `ante bot list`에 그 봇이 보이면 됩니다. `0`이면 아무것도 바뀌지 않았습니다(ID가 틀렸거나 예산이 없는 봇입니다). 새 버전의 서버를 띄우면 그 봇이 예산과 보유를 가진 「생성됨」으로 돌아오고 스스로 시작하지 않습니다. 이미 올린 뒤에 찾았고 보유가 없어 예산만 돌려받으려면, 행을 고친 다음 서버를 띄우기 전에 `ante bot remove <봇> --yes`로 지웁니다(정리는 다음 기동이 합니다). 이 고침은 이 경우에만 하고, 다른 봇의 상태를 DB에서 고치지 마세요.

#### 둘째 항목에 든 포지션 크기의 한도 0을 푸는 길

`position_size` 항목이 둘 이상이고, 둘째부터의 켜진 항목에 한도 0이 있는 계좌는, 올린 뒤 매수가 막히고 명령으로 풀 수 없습니다. 매도와 취소는 됩니다. **매수가 필요 없는 계좌는 그대로 두어도 됩니다.** `ante config get accounts.<계좌>.rules --format json`의 `source`가 `static`이면 `system.toml`에서 0을 둘 한도로 고치면 끝이고, 아래는 `dynamic`일 때입니다. v0.12.0의 서버가 떠 있고 **봇을 모두 멈춘 뒤에** 합니다.

1. 적어 둔 값(JSON)에서 유형마다 저장할 값을 하나로 정합니다. 켜져 있던 항목에서 키마다 가장 엄한 값을 고릅니다. **키가 없던 항목은 그 유형의 기본값을 적은 것으로 치고**(`position_size`의 비율은 10퍼센트, 나머지는 위 표의 첫 줄), 거래 시간은 겹치는 구간으로 합니다. **`position_size`의 0은** 고르지 말고 둘 한도를 다시 정합니다. 음수와 1을 넘는 비율도 고르지 않습니다 — v0.12.0의 `rule update`가 거부합니다. 다른 유형의 음수는 0으로 적습니다. 다른 유형의 0은 v0.12.0에서도 엄한 한도였으므로 그대로 옮깁니다(`trade_frequency`의 0은 올린 뒤에는 매도를 막지 않습니다). 켜진 항목이 하나도 없었으면 꺼 둡니다(`--disabled`). 그 유형이 읽지 않는 키는 옮기지 않습니다. 그 키로 뜻했던 한도가 위에서 고른 값보다 더 엄하면 맞는 키로 그 값을 적습니다(단위는 위 표의 첫 줄대로 바꿉니다).
2. `ante config set accounts.<계좌>.rules reset`으로 저장된 규칙을 비웁니다.
3. 바로 이어서 유형마다 `ante rule update <유형> --account <계좌> --enabled --param <키>=<값>`을 돌립니다. 꺼 둘 유형은 `--disabled`입니다. 둘 중 하나와 모든 파라미터를 늘 적습니다 — v0.12.0은 빼면 켜고, 적지 않은 파라미터를 지웁니다.
4. `ante config get accounts.<계좌>.rules --format json`이 유형마다 한 항목이고 정한 값과 같은지 봅니다. 다르면 2부터 다시 합니다. 빠진 유형은 오류로 드러나지 않습니다.

마지막 유형을 저장하기 전에는 일부 한도만 도므로 봇을 시작하지 않습니다(에이전트와 결재도 포함). 도중에 서버가 멈추면 v0.12.0의 서버를 다시 띄우고(봇을 되살리지 않습니다) 남은 유형을 이어서 저장합니다. 서버가 멈춘 채 첫 유형을 저장하면 `system.toml`의 그 계좌의 규칙이 0까지 되살아납니다. 올린 뒤의 `ante rule list` 확인은 그대로 합니다.

### 설정, 경로, 결재, 전략

| 걸리는 것 | 확인 | 푸는 길 |
|-----------|------|---------|
| `system.toml`의 `treasury.sync_interval_seconds`, `readiness.self_healing_interval_seconds`·`self_healing_backoff_base_seconds`·`self_healing_backoff_max_seconds`, `reconcile.interval_seconds`(대사가 켜졌을 때)가 유한한 양수가 아니거나, `readiness.self_healing_max_attempts_per_burst`가 양의 정수가 아니거나, `data.path`·`runtime.pid_path`·`runtime.socket_path`가 문자열이 아니거나, `pid_path`가 빈 문자열이다. 서버가 뜨지 않는다(종료 코드 1) | `ante config get <키> --format json`. 따옴표가 붙은 숫자는 `"300"`으로 보인다. `CONFIG_KEY_NOT_FOUND`는 적지 않은 것이라 괜찮다 | 숫자는 따옴표를 떼고, 경로는 문자열로 고친다 |
| 상대 경로의 데이터 디렉터리, 로그 디렉터리, `strategy.dir`(봇의 임시 스냅샷)이 서버의 작업 디렉터리가 아니라 설정 디렉터리 기준이 된다. `logging.directory`는 새로 읽힌다 | `ante config get data.path`와, 서버를 띄운 디렉터리의 `data/`·`logs/` | 저장소의 compose는 [Docker로 실행할 때의 데이터·로그 경로](getting-started.md#docker로-실행할-때의-데이터로그-경로). 그 밖은 서버를 멈춘 뒤 데이터와 로그의 절대 경로를 적거나 디렉터리를 옮긴다. systemd는 `ReadWritePaths`가 새 자리를 덮는지 본다. **등록된 전략 파일은 옮기지 않는다** — 등록된 파일 경로로 읽으므로 옮기면 그 전략의 봇이 복원되지 않는다. 상대 경로로 등록된 전략이 있으면 서버를 띄우는 작업 디렉터리도 바꾸지 않는다 |
| 형식이 맞지 않는 예산 변경·봇 생성의 대기 결재, 이미 채택되거나 폐기된 전략의 채택 결재는 올린 뒤 승인하면 실행이 실패한다 | `ante approval list --status pending --format json` | 서버를 멈추기 전에 처리하거나, 올린 뒤 다시 낸다 |
| 첫 기동이 등록된 전략마다 그때의 파일 내용을 관리 사본으로 고정한다. 등록 뒤의 편집이 검증 없이 실린다 | `ante strategy info <이름>`의 「파일 경로」와 「등록일」을 파일의 수정 시각과 견준다 | 싣지 않을 편집은 되돌린다 |
| `run/ante.pid`·`run/ante.pid.lock`·`run/.starting`이 심볼릭 링크이면 서버가 뜨지 않는다 | `ls -l <설정 디렉터리>/run` | 링크를 지운다. 자리는 `runtime.pid_path`로 옮긴다 |
| 수집 설정의 `blocked_hours`에 시작이 끝보다 늦은 구간이 있으면 `feed start`·`feed run`이 거부된다 | `ante --format json feed status`의 `.feed_dir` 아래 `config.toml` | 자정을 넘는 구간은 둘로 나눈다 |
| `test` 브로커의 실전 모드 계좌는 연결되지 않는다 | `ante account info <계좌> --format json`의 `.broker_type`·`.trading_mode` | 올리기 전에, 서버를 멈춘 뒤 그 계좌의 봇을 먼저 지우고(남아 있으면 계좌가 지워지지 않는다), 계좌를 지우고, 다른 ID의 `virtual` 계좌로 다시 만든다 |
| 채팅 ID를 `secrets.env`에만 둔 설치도 텔레그램 명령(`/halt`, 결재 버튼 등)을 받기 시작한다. 그룹 ID이면 켜지지 않는다 | `secrets.env`의 `TELEGRAM_CHAT_ID` | 끄는 설정은 알림까지 함께 끄는 `notification.telegram_enabled`뿐이다 |

### 올리는 차례

1. 규칙의 값을 적어 두고 위 표의 나머지 확인을 합니다.
2. 봇을 모두 멈추고, 증권사에서 미체결 주문을 취소하고, 미체결 목록이 빈 것을 봅니다. `position_size` 항목이 둘 이상이고 둘째부터의 켜진 항목에 한도 0이 있는 계좌는, 서버가 떠 있는 이때 [푸는 길](#둘째-항목에-든-포지션-크기의-한도-0을-푸는-길)대로 규칙을 다시 저장합니다.
3. `ante --format json system stop`(`.data.pid`)이나 서비스·컨테이너의 정지로 서버를 멈추고, 그 프로세스가 끝난 것을 확인합니다. v0.12.0 이하의 서버는 실행 잠금을 쥐지 않으므로, 확인하기 전에 새 버전의 `update`나 구조 변경을 하지 마세요. 이어서 위 표의 「지웠던 ID로 다시 만든 봇」을 확인하고 이름, 전략, 계좌, 보유를 적어 둡니다. 여기서는 지우지 않습니다.
4. DB(`-wal`·`-shm`까지), `system.toml`, `secrets.env`, 전략 파일을 떠 둡니다. `update`의 자동 백업(`<DB>.bak.v0.12.0`)은 DB만 담습니다. 되돌릴 때는 서버를 멈추고 지금 DB의 `-wal`·`-shm`을 지운 뒤 떠 둔 파일(그 둘이 있으면 함께)을 넣습니다. 이번 `update`의 자동 되돌리기는 v0.12.0의 코드라 그 둘을 지우지 않습니다.
5. 쓰지 않는 봇을 v0.12.0의 명령으로 정리합니다(위 표의 「되살아나는 봇」). 지웠던 ID로 다시 만든 봇도 여기서 풉니다([푸는 길](#지웠던-id로-다시-만든-봇을-푸는-길)). 서버를 다시 띄웠으면 다시 멈추고 프로세스가 끝난 것을 확인합니다.
6. `ante update --yes --version <새 버전>`으로 올립니다. 컨테이너는 이미지를 바꿉니다. 이번 한 번은 v0.12.0의 코드로 돌고 마이그레이션만 새 버전의 코드로 돕니다. `--force`를 쓰지 마세요(서버를 멈추지 않습니다). `--version`을 빼면 v0.12.0이 의존성으로 선언하지 않은 모듈(`packaging`)을 부릅니다.
7. 서버를 띄우기 전에 설정 표의 값(따옴표, 데이터와 로그의 경로, 링크)을 고칩니다. 이어서 계좌마다 `ante rule list --account <계좌>`를 돌리고, 걸리면 위 표대로 고칩니다. `position_size`의 한도 0은 `rule list`가 알리지 않으므로 적어 둔 값에서 봅니다. 이미지의 진입점은 서버이므로 컨테이너는 진입점을 바꿔 이 명령만 돌립니다.
8. 서버를 띄웁니다.
9. 스탑 주문을 내는 전략을 다시 본 뒤 봇을 시작합니다. 실전 계좌의 새 할당은 첫 잔고 동기화 뒤에 합니다([값이 달라지는 것](#값이-달라지는-것)).

---

## ⚠️ 오류 없이 다른 값을 주는 자리

옛 출력이 최상위에 `status`·`message`·`data` 키를 갖고 있던 명령이 있습니다. 봉투도 같은 이름의 키를 최상위에 둡니다. 그래서 옛 경로를 그대로 읽는 스크립트는 실패하지 않고, 봉투의 값을 옛 값으로 알고 계속 돕니다. 다른 자리는 키가 사라지므로 스크립트가 바로 실패합니다. 이 표부터 확인하세요.

### 최상위 `.status`가 도메인 상태였던 명령

이제 최상위 `.status`는 늘 `"ok"`입니다. 옛 값은 `.data.status`에 있습니다.

| 명령 | 옛 `.status` 값의 예 | 고칠 경로 |
|------|----------------------|-----------|
| `account info` | `"active"` (계좌 상태) | `.status` → `.data.status` |
| `member info` | `"active"` (멤버 상태) | `.status` → `.data.status` |
| `member update-scopes` | `"active"` (멤버 상태) | `.status` → `.data.status` |
| `approval info` | `"pending"` (결재 상태) | `.status` → `.data.status` |
| `bot info` | `"stopped"` (봇 상태) | `.status` → `.data.status` |
| `strategy info` | `"registered"` (전략 상태) | `.status` → `.data.status` |
| `strategy set-status` | `"adopted"` (바꾼 전략 상태) | `.status` → `.data.status` |
| `trade info` | `"filled"` (거래 상태) | `.status` → `.data.status` |
| `report view` | `"submitted"` (리포트 상태) | `.status` → `.data.status` |
| `config set` | `"success"` (설정 반영 결과) | `.status` → `.data.status` |

### 최상위 `.message`에 안내 문장을 싣던 명령

이제 최상위 `.message`는 봉투의 것이고 `""`입니다. 옛 문장은 `.data.message`에 있습니다.

| 명령 | 언제 | 옛 `.message` 값의 예 |
|------|------|------------------------|
| `account list` | 빈 결과 | `"등록된 계좌가 없습니다."` |
| `account credentials` | 인증 정보 없음 | `"등록된 인증 정보가 없습니다."` |
| `account set-credentials` | 인증 정보가 필요 없는 브로커 | `"브로커 '…'에는 인증 정보가 필요하지 않습니다."` |
| `member list` | 빈 결과 | `"등록된 멤버가 없습니다."` |
| `bot list` | 빈 결과 | `"등록된 봇이 없습니다."` |
| `bot positions` | 빈 결과 | `"보유 포지션 없음"` |
| `broker positions` | 빈 결과 | `"보유 종목 없음"` |
| `strategy list` | 빈 결과 | `"등록된 전략 없음"` |
| `backtest history` | 빈 결과 | `"'<전략>' 백테스트 이력이 없습니다."` |
| `data validate` | 검증할 데이터 없음 | `"검증할 데이터가 없습니다."` |
| `trade list` | 빈 결과 | `"거래 내역 없음"` |
| `audit list` | 빈 결과 | `"감사 로그가 없습니다."` |
| `report performance` | 빈 결과 | `"집계 데이터가 없습니다."` |
| `rule list` | 빈 결과 | `"등록된 룰이 없습니다."` |
| `instrument sync` | 늘. `US`의 `.data.message`에는 뒤에 `, 겹침 N건, 뺀 행 N건`이 붙는다 | `"동기화 완료: 신규 N건, 갱신 N건, 상폐 N건"` |

### 최상위 `.data`가 배열이던 명령

| 명령 | 고칠 경로 |
|------|-----------|
| `treasury portfolio history` | `.data` → `.data.data` (`start_date`·`end_date`는 `.data.start_date`·`.data.end_date`) |

---

## 🔑 비밀값의 위치

비밀값이 stdout에 나가는 스트림과 횟수(한 번)는 그대로입니다. JSON 안의 자리만 바뀌었습니다.

| 명령 | 전 | 뒤 |
|------|----|----|
| `member register` | `.token` | `.data.token` |
| `member rotate-token` | `.token` | `.data.token` |
| `member regenerate-recovery-key` | `.recovery_key` | `.data.recovery_key` |
| `bot signal-key` (조회) | `.signal_key` | `.data.signal_key` |
| `bot signal-key --rotate` | `.data.signal_key` | 그대로 (전부터 봉투였다) |

```bash
# 전
ante member register --id agent-2 --type agent --name "새 에이전트" --format json | jq -r '.token'
# 뒤
ante member register --id agent-2 --type agent --name "새 에이전트" --format json | jq -r '.data.token'
```

---

## 📋 배열을 그대로 내던 명령

배열은 `data`의 키 하나 아래에 들어갑니다. 그 키는 명령마다 정해져 있습니다.

| 명령 | 뒤의 경로 |
|------|-----------|
| `approval list` | `.data.approvals` |
| `approval audit-types` | `.data.approvals` |
| `instrument list` | `.data.instruments` |
| `instrument search` | `.data.instruments` |
| `report list` | `.data.reports` |
| `treasury snapshot` (`--from`/`--to`) | `.data.snapshots` |

`instrument list`와 `instrument search`는 빈 결과도 행이 있을 때와 같이 `.data.instruments`(빈 배열) 하나를 냅니다. 전에는 빈 결과일 때 배열이 아니라 객체를 냈습니다(`instrument list`는 `instruments`·`count`, `instrument search`는 `results`·`count`).

`treasury snapshot`은 옵션에 따라 모양이 다릅니다. `--from`/`--to`는 배열이라 `.data.snapshots` 아래에 들어갑니다. 날짜 하나를 조회하면(`--date`) 전부터 객체를 냈고, 그 객체가 `.data` 아래에 키 그대로 들어갑니다. 날짜를 생략했을 때의 변화는 [값이 달라지는 것](#값이-달라지는-것)에 있습니다.

```bash
# 전
ante approval list --format json | jq '.[] | .id'
# 뒤
ante approval list --format json | jq '.data.approvals[] | .id'
```

---

## 📦 명령군별 전 → 뒤

일반 규칙은 하나입니다. 옛 객체는 키 하나 바뀌지 않고 `.data` 아래에 들어가며, 옛 객체 안의 `message` 키도 `.data` 안에 남습니다. 예외로, 빈 결과가 행이 있을 때와 다른 키를 내던 명령은 빈 결과에도 행의 키를 냅니다(「뒤」 칸에 적었습니다). 배열은 `.data.<키>` 아래에 들어갑니다(키는 위 표). 「전」 칸의 `/`는 분기(빈 결과, 서버 가동 여부 등)마다 다른 모양을 나눕니다.

```bash
# 전
ante bot list --format json | jq '.bots[]'
# 뒤
ante bot list --format json | jq '.data.bots[]'

# 전
ante config set system.log_level DEBUG --format json | jq -r '.value'
# 뒤
ante config set system.log_level DEBUG --format json | jq -r '.data.value'
```

### account 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `account list` | {`accounts`} / {`message`·`accounts`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `account info` | {`account_id`·`name`·`exchange`·`currency`·`broker_type`·`trading_mode` 외 7개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `account credentials` | {`account_id`·`credentials`} / {`message`·`credentials`} | `.data` 아래 같은 키. 인증 정보가 없을 때도 `account_id`가 있다 | 인증 정보가 없을 때 `.message` → `.data.message` |
| `account set-credentials` | {`message`} | `.data` 아래 같은 키 | 인증 정보가 필요 없는 브로커일 때만 바뀜(`.message` → `.data.message`). 재설정 성공은 전부터 봉투 |

### member 7개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `member list` | {`message`·`members`} / {`members`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `member info` | {`member_id`·`type`·`role`·`org`·`name`·`emoji` 외 5개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `member list-invalid-roles` | {`recommended_action`·`valid_roles`·`actionable_count`·`legacy_revoked_count`·`actionable`·`legacy_revoked`} | `.data` 아래 같은 키 |  |
| `member register` | {`member_id`·`type`·`role`·`org`·`name`·`token`} | `.data` 아래 같은 키 | 비밀값 `.token` → `.data.token` |
| `member update-scopes` | {`member_id`·`scopes`·`status`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `member rotate-token` | {`member_id`·`token`} | `.data` 아래 같은 키 | 비밀값 `.token` → `.data.token` |
| `member regenerate-recovery-key` | {`recovery_key`} | `.data` 아래 같은 키 | 비밀값 `.recovery_key` → `.data.recovery_key` |

### approval 3개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `approval list` | 배열 | `data.approvals` |  |
| `approval info` | {`id`·`type`·`status`·`requester`·`title`·`body` 외 9개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `approval audit-types` | 배열 | `data.approvals` |  |

### bot 9개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `bot list` | {`message`·`bots`} / {`bots`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `bot info` | {`bot_id`·`name`·`strategy_id`·`account_id`·`status`·`interval_seconds` 외 1개} / {`bot_id`·`name`·`strategy_id`·`status`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `bot signal-key` | {`bot_id`·`signal_key`} | `.data` 아래 같은 키 | 비밀값 `.signal_key` → `.data.signal_key`. `--rotate`는 전부터 봉투 |
| `bot positions` | {`message`·`positions`} / {`positions`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `bot update` | {`bot_id`·`updates`·`bot`} | `.data` 아래 같은 키 |  |
| `bot logs` | {`bot_id`·`logs`·`total`} | `.data` 아래 같은 키 |  |
| `bot start` | {`bot`} | `.data` 아래 같은 키 |  |
| `bot stop` | {`bot`} | `.data` 아래 같은 키 |  |
| `bot status` | {`bot`} | `.data` 아래 같은 키 |  |

### treasury 7개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `treasury status` | {`currency`·`account_balance`·`purchasable_amount`·`total_evaluation`·`purchase_amount`·`eval_amount` 외 15개} | `.data` 아래 같은 키 |  |
| `treasury transactions` | {`items`·`total`} | `.data` 아래 같은 키 |  |
| `treasury budgets` | {`budgets`} | `.data` 아래 같은 키 |  |
| `treasury set-balance` | {`account_id`·`total_balance`·`updated_at`} | `.data` 아래 같은 키 |  |
| `treasury snapshot` | {`account_id`·`snapshot_date`·`total_asset`·`ante_eval_amount`·`ante_purchase_amount`·`unallocated` 외 8개} / 배열 | `.data` 아래 같은 키 / `data.snapshots` | `--from`/`--to`는 배열 → `data.snapshots`. 날짜 하나는 객체 |
| `treasury portfolio value` | {`total_value`·`daily_pnl`·`daily_return`·`unrealized_pnl`·`accounts`·`updated_at`} | `.data` 아래 같은 키 |  |
| `treasury portfolio history` | {`data`·`start_date`·`end_date`} | `.data` 아래 같은 키 | `.data` → `.data.data` |

### strategy 6개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `strategy submit` | {`submitted`·`strategy_id`·`name`·`version`·`description`·`author_name` 외 4개} | `.data` 아래 같은 키 |  |
| `strategy list` | {`message`·`strategies`} / {`strategies`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `strategy info` | {`strategy_id`·`name`·`version`·`status`·`description`·`author_name` 외 4개} / {`strategy_id`·`name`·`version`·`status`·`description`·`author_name` 외 9개} / {`strategy_id`·`name`·`version`·`status`·`description`·`author_name` 외 8개} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `strategy performance` | {`strategy_name`·`strategy_id`·`metrics`} | `.data` 아래 같은 키 |  |
| `strategy set-status` | {`strategy_id`·`status`} / {`strategy_id`·`status`·`name`·`version`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `strategy summary` | {`strategy_id`·`period`·`items`} | `.data` 아래 같은 키 |  |

### broker 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `broker status` | {`connected`·`healthy`·`exchange`} / {`connected`·`healthy`·`error`} | `.data` 아래 같은 키 |  |
| `broker balance` | {`cash`·`total_assets`·`purchase_amount`·`eval_amount`·`total_profit_loss`·`substitute_amount` 외 2개} | `.data` 아래 같은 키 |  |
| `broker positions` | {`message`·`positions`} / {`positions`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `broker reconcile` | {`total_symbols`·`discrepancies`·`match`·`fix_applied`·`corrections`} | `.data` 아래 같은 키 |  |

### data 6개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `data list` | {`datasets`·`count`} | `.data` 아래 같은 키 |  |
| `data info` | {`dataset`·`preview`} | `.data` 아래 같은 키 |  |
| `data delete` | {`dataset_id`·`symbol`·`timeframe`·`data_type`·`path`·`deleted`} | `.data` 아래 같은 키 |  |
| `data schema` | {`timestamp`·`symbol`·`open`·`high`·`low`·`close` 외 3개} | `.data` 아래 같은 키 |  |
| `data storage` | {`total_bytes`·`total_mb`·`by_timeframe`} | `.data` 아래 같은 키 |  |
| `data validate` | {`message`·`results`} / {`results`·`summary`} | `.data` 아래 같은 키. 검증할 데이터가 없을 때도 `summary`(값은 0과 `false`)가 있다 | 검증할 데이터가 없을 때 `.message` → `.data.message` |

### instrument 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `instrument list` | {`instruments`·`count`} / 배열 | `data.instruments` | 빈 결과도 `data.instruments`(빈 배열). `count` 없음 |
| `instrument sync` | {`sync_result`·`message`} | `.data` 아래 같은 키 | `.message` → `.data.message` |
| `instrument search` | {`results`·`count`} / 배열 | `data.instruments` | 빈 결과도 `data.instruments`(빈 배열). `results`·`count` 없음 |
| `instrument import` | {`dry_run`·`total`·`preview`} | `.data` 아래 같은 키 | `--dry-run`만 바뀜. 실제 import는 전부터 봉투 |

### trade 2개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `trade list` | {`message`·`trades`} / {`trades`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `trade info` | {`trade_id`·`bot_id`·`strategy_id`·`symbol`·`side`·`quantity` 외 7개} | `.data` 아래 같은 키 | `.status` → `.data.status` |

### backtest 2개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `backtest run` | {`strategy`·`period`·`initial_balance`·`final_balance`·`total_return_pct`·`total_trades` 외 9개} | `.data` 아래 같은 키 |  |
| `backtest history` | {`message`·`runs`} / {`strategy_name`·`runs`} | `.data` 아래 같은 키. 빈 결과일 때도 `strategy_name`이 있다 | 빈 결과일 때 `.message` → `.data.message` |

### report 4개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `report schema` | {`required_fields`·`optional_fields`·`format`·`example`} | `.data` 아래 같은 키 |  |
| `report list` | 배열 | `data.reports` |  |
| `report performance` | {`message`·`summaries`} / {`period`·`summaries`} | `.data` 아래 같은 키. 빈 결과일 때도 `period`가 있다 | 빈 결과일 때 `.message` → `.data.message` |
| `report view` | {`report_id`·`strategy`·`status`·`submitted_at`·`submitted_by`·`backtest_period` 외 10개} | `.data` 아래 같은 키 | `.status` → `.data.status` |

### system 1개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `system status` | {`trading_state`·`bot_count`} | `.data` 아래 같은 키 |  |

### config 3개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `config get` | {`key`·`value`·`source`} / {`configs`} | `.data` 아래 같은 키 |  |
| `config set` | {`status`·`key`·`value`} | `.data` 아래 같은 키 | `.status` → `.data.status` |
| `config history` | {`key`·`history`} | `.data` 아래 같은 키 |  |

### rule 3개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `rule list` | {`message`·`rules`} / {`rules`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |
| `rule info` | {`rule_id`·`name`·`scope`·`enabled`·`priority`·`description`} | `.data` 아래 같은 키 |  |
| `rule update` | {`account_id`·`rule_type`·`rule`} / {`account_id`·`rule_type`} | `.data` 아래 같은 키 |  |

### audit 1개

| 명령 | 전 (최상위 키) | 뒤 | 주의 |
|------|----------------|-----|------|
| `audit list` | {`message`·`logs`} / {`logs`} | `.data` 아래 같은 키 | 빈 결과일 때 `.message` → `.data.message` |

---

## v0.12.0에서 올린 뒤 달라지는 것

봉투 말고 달라지는 출력과 동작입니다. 봇의 시작·정지·삭제는 [봇의 수명주기를 감독자가 맡은 뒤의 출력](#봇의-수명주기를-감독자가-맡은-뒤의-출력)에, 서버가 실행 중인지의 판정은 [서버 실행 여부의 판정](#서버-실행-여부의-판정)에 따로 있습니다.

### 권한

`approval review`가 요구하는 권한이 `approval:read`에서 `approval:write`로 바뀌고, `broker reconcile --fix`는 `broker:read`에 더해 새 권한 `broker:admin`을 요구합니다. 권한이 모자란 에이전트는 `permission_denied`로 거부됩니다. 저장된 권한은 바뀌지 않으므로 `ante member update-scopes`로 더하세요. 이 명령은 목록을 통째로 바꾸므로 기존 권한까지 모두 적습니다. v0.12.0은 `broker:admin`을 모르므로 올린 뒤에 더합니다.

### 없어진 것

| 칸 | 전 | 뒤 |
|----|----|----|
| `update --force` | 서버가 실행 중이어도 진행 | 없는 옵션. `CLI_USAGE_ERROR`(종료 코드 text 2, JSON 1) |
| `bot create --param` | 값을 저장하지 않고 버림(형식이 틀리면 `BOT_INVALID_PARAM`) | 위와 같음. 코드 `BOT_INVALID_PARAM`도 없음 |

### 거부되는 것

| 칸 | 전 | 뒤 |
|----|----|----|
| `bot create`의 `--id` | 빼면 자동 생성, 형식 검사 없음, 삭제한 ID를 다시 쓸 수 있음 | 필수. 빼거나 영문·숫자·밑줄·하이픈 3자에서 30자가 아니면 `VALIDATION_ERROR`, 삭제한 ID는 `BOT_ALREADY_EXISTS`. 이미 있는 봇은 그대로 |
| `strategy set-status … --status adopted` | 채택됨 | `STRATEGY_INVALID_STATUS_TRANSITION`(종료 코드 1). 채택은 `strategy_adopt` 결재로만 한다 |
| 채택되지 않은 전략을 실전 계좌의 봇에, 폐기된 전략을 어느 계좌의 봇에든(가상 포함) 묶기 | 받음 | `STRATEGY_NOT_ADOPTED` |
| `config set accounts.<계좌>.rules`·`accounts.<계좌>.strategy_rules` | 받음 | `CONFIG_UNSUPPORTED_KEY`. 계좌 규칙은 `rule update`로 고친다 |
| `rule update`의 그 유형이 읽지 않는 키, 형식 밖의 거래 시간, `enabled`·`type`·`id`를 준 `--param` | 저장됨(거래 시간은 일부만 거부) | `RULE_UPDATE_ERROR`(종료 코드 1) |
| 규칙을 싣지 못한 계좌의 `rule list`·`rule info` | 드러나지 않음(`rule list`는 종료 코드 0) | `RULE_CONFIG_ERROR`(종료 코드 1) |
| 정지된 계좌의 `bot start` | 시작됨 | `ACCOUNT_SUSPENDED` |
| 가상 계좌의 `broker reconcile`(`--fix` 없이도) | 대사함 | `ACCOUNT_RECONCILE_NOT_APPLICABLE` |
| 기본값과 합쳐 뒤집힌 날짜 구간의 `treasury snapshot`·`treasury portfolio history`(`--from`만 미래 등) | 빈 결과(종료 코드 0) | `INVALID_DATE_RANGE`(종료 코드 1) |
| `strategy submit`·`strategy validate`의 이름과 버전 | 형식 검사 없음 | 이름은 영문·숫자·`_`·`-` 1자에서 30자, 버전은 숫자 한 마디에서 세 마디(`1.2.0`)만. 한글·공백이 든 이름과 `-rc` 꼬리표는 거부. 등록된 전략은 그대로 |
| `instrument sync` | `system.toml`의 옛 `[broker]` 절에 앱 키가 있어야 함. 한 시장을 못 받아도 성공 | 앱 키가 필요 없고, 한 시장이라도 못 받으면 실패(종료 코드 1) |
| KRX가 아닌 행에 `symbol` 값이 없는 `instrument import` | 앞의 행이 저장된 채 실패할 수 있음. `--dry-run`은 그 값이 `null`이거나 CSV의 칸이 빠졌으면 성공 | 아무것도 쓰지 않고 실패. `--dry-run`도 `INSTRUMENT_MISSING_COLUMNS`(종료 코드 1) |
| `member register`·`member update-scopes`의 `--scopes`에 낀 빈 칸(`a,,b`, 끝의 쉼표)이나 공백뿐인 값 | 권한이 지워지거나 줄어듦 | `MEMBER_INVALID_SCOPE` |

### 값이 달라지는 것

| 칸 | 전 | 뒤 |
|----|----|----|
| 봇 정지와 계좌 정지(`account suspend`, `system halt`) | 봇만 멈추고 열린 주문은 증권사에 남음 | 그 봇이나 그 계좌의 열린 주문(스톱지정가 포함)의 취소를 요청한다. 계좌 정지는 취소를 기다리지 않고 돌아오며 결과는 알림으로 온다. 서버의 종료는 열린 주문을 취소하지 않는다 |
| 정지된 계좌에서 뒤늦게 내는 스톱지정가 | 등록될 수 있음 | 내지 않고 「주문 차단: account not_ready」(error) 알림을 낸다. 계좌의 상태를 읽지 못할 때도 같다 |
| 다시 뜬 서버의 봇 | 목록에 없음 | DB의 봇이 [되살아난다](#돈과-주문) |
| `position_size`의 한도 0(`max_position_percent`, `max_position_amount`) | 하나만 0이어도 두 한도 모두 적용되지 않음 | 매수를 거부한다(매수 정정도 거부될 수 있다). 확인과 푸는 길은 [돈과 주문](#돈과-주문) |
| `position_size`의 0이 아닌 한도가 세는 것 | 주문 금액만 셈(이미 가진 그 종목은 세지 않음). 시장가 주문은 0으로 셈. 매도와 매도 정정도 판정 | 이미 가진 그 종목의 보유액에 주문 금액을 더해 판정하고, 시장가 매수는 조회한 시세로 센다. 매수 정정은 전과 같이 주문 금액만 센다. **더 거부된다**: 이미 가진 종목의 매수, 한도를 넘는 시장가 매수. **덜 거부된다**: 한도보다 큰 지정가 매도와 매도 정정 |
| `daily_loss_limit`이 세는 손실 | 마지막 일별 스냅샷의 손익. 어제의 스냅샷이 없으면 판정하지 않음 | 오늘(KST) 실현된 손익. 어제의 스냅샷이 없어도 그 앞의 가장 최근 스냅샷이 있으면 판정한다. 매수와 매수 정정만 거부하는 것은 같다. **더 거부된다**: 오늘 실현한 손실이 한도를 넘은 뒤의 매수. **덜 거부된다**: 지난 스냅샷의 손실만 한도를 넘는 날의 매수 |
| `total_exposure_limit`이 세는 시장가 매수 | 주문 금액을 0으로 셈 — 총 노출이 이미 한도를 넘었을 때만 거부 | 실전 계좌에서는 조회한 시세의 주문 금액을 더해 판정한다. **더 거부된다**: 더하면 한도를 넘는 시장가 매수(한도 0이면 노출이 없어도) |
| `unrealized_loss_limit`이 세는 손실 | 주문하는 종목의 손익만 그 주문가로 셈. 시장가 매수는 그 종목의 매입액 전부를 손실로 셈. 매수 정정도 판정 | 봇의 모든 보유의 평가 손익을 시세로 합친 값. 시세가 없는 보유가 있으면 매수가 거부될 수 있다. 매수 정정은 판정하지 않는다. **더 거부된다**: 다른 종목의 손실까지 합쳐 한도를 넘는 봇의 매수. **덜 거부된다**: 이미 가진 종목의 시장가 매수, 다른 종목의 이익이 손실을 메우는 봇의 매수, 매수 정정 |
| `trade_frequency`가 세는 거래 | 세지 않음 — 양수의 한도는 아무것도 막지 않고, 0은 매수, 매도, 정정을 모두 거부 | 최근 60분에 그 계좌에서 체결된 주문(매수와 매도)의 수가 한도에 이르면 매수를 거부한다. 매도와 정정은 거부하지 않는다. **더 거부된다**: 양수의 한도에 이른 뒤의 매수. **덜 거부된다**: 한도 0에서의 매도와 정정 |
| 실전 계좌의 미할당(`treasury status`) | 예수금총금액에서 모든 봇의 할당액의 합을 뺀 값 | D+2 예수금에서 모든 봇의 가용과 예약의 합을 뺀 값. 봇의 가용은 바뀌지 않는다. 올린 직후에는 저장돼 있던 옛 기준의 잔고로 계산하므로, 결제되지 않은 순매수만큼 크게 보일 수 있다. **새 할당은 첫 잔고 동기화 뒤에 한다** — `ante treasury status --account <계좌> --format json`의 `.data.last_sync_time`(UTC)이 서버를 띄운 시각보다 뒤인지 본다. 로그에 「cash_d2(D+2 예수금)를 판단할 수 없어」가 있으면 동기화가 이 값을 바로잡지 못한 것이다. 증권사의 D+2 예수금을 `ante treasury set-balance <금액> --account <계좌>`로 넣는다 |
| `rule update`에 적지 않은 것 | `--enabled`를 빼면 켜지고, 그 유형의 항목이 준 파라미터만으로 바뀜 | 켜짐과 꺼짐은 유지된다. 저장된 항목이 유효하면 적지 않은 파라미터도 유지되고(지우는 길은 없다), 싣지 못하던 항목이면 준 파라미터만 남는다. 응답에 `dropped_items`(버린 항목, 없으면 빈 목록)가 있다 |
| `rule list`·`rule info`가 보이는 규칙 | `system.toml`의 `rules.global`·`rules.strategy`만. 계좌에 저장된 규칙은 보이지 않음 | 그 계좌에 실제로 적용되는 규칙. `rules.global`·`rules.strategy`의 행은 사라진다 |
| `broker reconcile --fix`의 `fix_applied` | 늘 `true` | 보정을 하는 길을 탔을 때만(봇이 정확히 하나인 계좌) `true`. text에는 「자동 보정: 안 함」 줄이 나온다 |
| 날짜 없는 `treasury snapshot` | 오늘(UTC)의 것, 없으면 `SNAPSHOT_NOT_FOUND` | 가장 최근 것. 날짜 구간의 기본값과 `treasury portfolio history`의 「오늘」도 UTC에서 KST로 바뀐다 |
| `trade list`·`report performance`·`strategy summary`·`strategy performance`의 날짜 | UTC | KST(날짜의 조건, 일·주·월의 묶음, `active_days`). `treasury transactions`·`audit list`·`bot logs`는 UTC 그대로 |
| `strategy performance`의 성과 | 최대 낙폭을 마지막 고점으로 나눔, 거래마다의 샤프 비율, 순손익에서 매도 수수료를 두 번 뺌, 손익 이력이 없는 매도를 수수료만큼의 손실로 셈 | 시작 자본(할당 예산)부터 잰 최대 낙폭(대개 커진다. 모르면 `null`), 일간 수익률의 연환산 샤프 비율(없을 수 있다), 수수료를 한 번만 뺀 순손익, 이력 없는 매도는 손익 0. **올리기 앞뒤의 수치를 견줄 수 없습니다** |
| 가상 계좌의 `signal connect`의 `fill` 프레임의 `fill_dedup_key` | 빈 문자열 | `order_id:수량` |
| `feed config check`의 인증·권한 오류 | 「검증 불가 (네트워크)」나 「유효」 | 「인증 실패」, `valid`는 `false`(구분은 `detail`). 해석할 수 없는 응답은 「검증 불가 (응답 형식)」 |

### 오류 코드와 종료 코드

오류의 `message` 문장이 여러 곳에서 바뀌었습니다(백테스트 실패는 트레이스백 대신 한 줄입니다). `message`가 아니라 `code`로 분기하세요.

| 칸 | 전 | 뒤 |
|----|----|----|
| `system halt`·`system clear-halt`가 일부 계좌에서 실패할 때 | `EXECUTION_ERROR`. 둘 다 첫 실패에서 멈춘다 — `halt`는 나머지 계좌가 정지되지 않았다 | `halt`는 `ACCOUNT_SUSPEND_ALL_FAILED`이고 실패한 계좌를 지나 나머지를 정지한다. `clear-halt`는 `ACCOUNT_ACTIVATE_ALL_FAILED`이고 첫 실패에서 멈춘다(종료 코드는 전후 모두 1) |
| 서버가 살아 있는데 연결이 안 될 때 | `IPC_SERVER_NOT_RUNNING` | 시간 초과는 `IPC_TIMEOUT`, 권한 거부 등은 `EXECUTION_ERROR` |
| 떠 있는 서버가 오류나 시간 초과를 답한 `broker status`·`balance`·`positions`·`reconcile` | 증권사에 직접 연결해 성공(종료 코드 0) | 그 오류(종료 코드 1). 직접 연결은 서버가 멈췄을 때만 한다 |
| 이미 폐기된 멤버의 폐기, 비활성 멤버의 권한 변경과 토큰 회전 | `EXECUTION_ERROR` | `MEMBER_STATE_CONFLICT` |
| 서버 실행 중 없는 전략의 `bot create`, 허용되지 않은 `strategy set-status` | `EXECUTION_ERROR` | 차례로 `STRATEGY_NOT_FOUND`, `STRATEGY_INVALID_STATUS_TRANSITION` |
| 증권사의 토큰 발급 응답을 해석하지 못할 때 | `EXECUTION_ERROR` | `BROKER_AUTH_FAILED` |
| 같은 ID의 계좌 생성이 겹칠 때 | `EXECUTION_ERROR`일 수 있음 | `ACCOUNT_ALREADY_EXISTS` |
| IPC의 `bot.create`·`bot.update`에 준 범위 밖의 실행 간격과 런타임 값 | `EXECUTION_ERROR` | `VALIDATION_ERROR` |
| `member`의 비밀 파일 옵션이 디렉터리이거나 읽을 수 없는 파일일 때 | `CLI_USAGE_ERROR`(종료 코드 text 2, JSON 1) | `MEMBER_PASSWORD_FILE_NOT_FOUND`(종료 코드 1) |
| `--` 뒤에 적은 `--format json`의 사용 오류 | JSON, 종료 코드 1 | 읽지 않는다. text, 종료 코드 2(앞에도 `--format json`이 있으면 그대로) |
| `instrument sync`의 실패, `update`의 디스크 부족, `config set`의 예상 밖 오류 | 코드가 없음. `config set`은 종료 코드 0 | 차례로 `INSTRUMENT_SYNC_FAILED`, `UPDATE_INSUFFICIENT_DISK_SPACE`, 그 오류의 코드. 종료 코드는 모두 1 |
| 처리되지 않은 예외 | traceback(종료 코드 1) | `EXECUTION_ERROR` 한 줄(종료 코드 1) |

### text 출력

| 칸 | 전 | 뒤 |
|----|----|----|
| 거의 모든 명령의 오류 줄(stderr) | `Error: <message>`. `bot`의 IPC 오류와 `config set` 등 일부만 코드가 있었음 | `Error: <code>: <message>` |
| 인증과 권한의 실패 | 머리 없는 한 줄. 하위 명령 뒤에 적은 `--format json`에서도 stdout이 비어 있음 | `Error: auth_failed: …`처럼 코드가 붙고, 그 자리의 `--format json`에서도 JSON 봉투가 stdout으로 나간다(종료 코드는 둘 다 1) |
| 빈 결과 등 사전을 그대로 찍던 자리 | `{'message': '등록된 전략 없음', 'strategies': []}` | `등록된 전략 없음` 같은 문장이나 키·값 줄 |

### 더해진 것

새 명령 `broker order-history`, `report list`의 `--limit`·`--offset`, `report performance`·`trade list`·`strategy summary`의 `--account`, `trade list`의 행의 `account_id`가 더해졌습니다.

---

## ❌ 실패 출력의 변경

JSON 모드의 실패는 다음 모양의 에러 봉투로 stdout에 한 줄로 나갑니다. text 모드의 실패는 stderr에 `Error: <code>: <message>` 줄을 냅니다. 다음 자리에서는 그 줄의 앞이나 뒤로 줄이 더 나갑니다.

- `strategy validate`·`strategy submit`의 검증 실패(text): 첫 줄 뒤에 오류마다 `  - <오류>` 줄이 이어지고, `validate`는 경고마다 `  [warn] <경고>` 줄도 이어집니다.
- `update`의 마이그레이션 실패(text): 에러 줄 앞에 마이그레이션 실패·롤백 안내 줄이 먼저 나갑니다(stderr. 롤백이 끝났다는 안내는 stdout).
- `init`이 master를 만든 뒤 테스트 계좌 생성에 실패할 때(JSON): 에러 봉투 앞에 복구용 한 줄 JSON이 stderr로 먼저 나갑니다.

```json
{"status": "error", "code": "<STABLE_ERROR_CODE>", "message": "<사람이 읽는 메시지>", "details": {"stage": "load"}}
```

`details`는 선택 키라서 상세가 있는 실패에만 있습니다. 에러 봉투의 JSON은 비 ASCII 문자를 `\uXXXX`로 이스케이프합니다. JSON 파서로 읽으면 원래 문자열이 나옵니다.

### `strategy validate`·`strategy submit`

| 자리 | 전 | 뒤 |
|------|----|----|
| `validate` 실패 (text) | `Error: Validation failed: <파일>` | `Error: STRATEGY_VALIDATION_FAILED: Validation failed: <파일>` |
| `validate` 실패 (JSON) | 여러 줄. `{"status": "error", "code", "message", "data": {"valid": false, "errors": [...], "warnings": [...]}}` | 한 줄. `{"status": "error", "code", "message", "details": {"errors": [...], "warnings": [...]}}` |
| `submit` 검증 실패 (text) | `Error: Validation failed: <파일>` | `Error: STRATEGY_VALIDATION_ERROR: Validation failed: <파일>` |
| `submit` 검증 실패 (JSON) | `{"submitted": false, "stage": "validate", "code", "errors": [...]}` | `{"status": "error", "code", "message", "details": {"stage": "validate", "errors": [...]}}` |
| `submit` 로드 실패 (JSON) | `{"submitted": false, "stage": "load", "code": "STRATEGY_LOAD_ERROR", "error": "<원인>"}` | `{"status": "error", "code": "STRATEGY_LOAD_ERROR", "message": "Load test failed: <원인>", "details": {"stage": "load"}}` |
| `submit` meta 실패 (JSON) | `{"submitted": false, "stage": "meta_validation", "code": "STRATEGY_VALIDATION_ERROR", "error": "<한국어 문장>"}` | `{"status": "error", "code": "STRATEGY_VALIDATION_ERROR", "message": "Invalid meta shape: expected StrategyMeta, got <타입>", "details": {"stage": "meta_validation"}}` |
| `submit` 등록 실패 (JSON) | `{"submitted": false, "stage": "register", "code": <예외의 code, 기본 "STRATEGY_ERROR">, "error": "<원인>"}` | `{"status": "error", "code": <예외의 code, 기본 "STRATEGY_ERROR">, "message": "<원인>", "details": {"stage": "register"}}` |

`submit`의 실패 출력에서 바뀐 것은 다음과 같습니다.

- `submitted: false`가 사라지고 `status: "error"`가 그 자리를 맡습니다.
- `stage`는 `.details.stage`로, `errors`는 `.details.errors`로 옮겨졌습니다.
- `error`는 `.message`가 됩니다. 로드 실패와 meta 실패의 `.message`는 text 출력의 문장과 같습니다.

### `signal connect`

연결 실패의 text 출력(stderr)에 `Error: <code>: ` 접두가 붙습니다. JSON 모드에서 연결 실패 다섯 자리(소켓 없음·연결 거부·시간 초과·응답 끊김·데몬 거부)는 전부터 에러 봉투를 냈고 그대로입니다. 종료 코드(1)도 그대로입니다.

| 실패 | 전 (text) | 뒤 (text) |
|------|-----------|-----------|
| 소켓 없음·연결 거부·응답 끊김 | `<서버 미기동 안내>` | `Error: IPC_SERVER_NOT_RUNNING: <서버 미기동 안내>` |
| 시간 초과 | `서버 응답 시간 초과` | `Error: IPC_TIMEOUT: 서버 응답 시간 초과` |
| 데몬이 거부 | `Invalid signal key` 등 | `Error: INVALID_SIGNAL_KEY: Invalid signal key` 등 |

---

## `strategy info`의 text 출력 변경

`get_params()`가 Mapping이 아닌 값을 돌려주거나 `get_risks()`가 리스트·튜플이 아닌 값을 돌려주는 전략에서 `strategy info`의 text 출력과 종료 코드가 달라졌습니다. 비어 있는 값은 전과 같이 생략됩니다. 그 밖의 전략은 아래의 stderr 경고 한 줄을 빼고 text 출력과 종료 코드가 그대로입니다.

- 이제: 그 값이 내장 타입만으로 이루어져 있으면 `파라미터`·`리스크` 줄에 `repr` 한 줄로 내고 종료 코드 0으로 끝납니다.
- 전에는: 값의 종류에 따라 달랐습니다. traceback(종료 코드 1)으로 끝나거나(예: 리스트 파라미터, 숫자 위험 고지), 항목·글자마다 한 줄을 냈습니다(예: 문자열 위험 고지).

이와 별개로, 전략 파일을 로드·인스턴스화하거나 메타를 읽다 실패하면 text·JSON 두 모드 모두 stderr에 경고 한 줄이 새로 나옵니다. stdout과 종료 코드는 전과 같습니다.

---

## `bot stop`·`bot remove`가 기다리는 시간

`bot stop`은 서버의 답을 4분, 서버 실행 중의 `bot remove`는 6분까지 기다립니다(전에는 30초). 다른 명령은 30초 그대로입니다.

---

## 봇의 수명주기를 감독자가 맡은 뒤의 출력

서버는 봇마다 감독자 하나로 시작·정지·삭제를 처리합니다. 봇 명령은 멱등합니다 — 이미 그 상태이거나 그리로 가는 중이면 성공합니다. 종료 코드의 규칙(실패는 1)은 그대로이고, 아래 칸의 JSON, 오류 코드, 성공과 실패, 봇의 상태, 알림이 바뀝니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| `bot stop`의 JSON | `data.bot` | `data.bot`에 더해 `data.cleanup`(`cancelled`, `failed`, `lookup_failed`, `incomplete`, `steps_failed`) |
| `bot remove`의 JSON | `data.removed`, `data.bot_id` | 더해 `data.cleanup`. 서버가 멈춘 동안의 삭제는 접수만 하므로(아래 칸) `cancelled`·`failed`·`incomplete`·`steps_failed`는 0, `lookup_failed`는 `false` |
| 서버가 멈춘 동안의 `bot remove` | 시그널 키 폐기, 스냅샷 삭제, 예산 환수, 삭제 표시를 바로 하고(주문은 정리하지 않음) 「봇 삭제 완료(cold-path): <bot_id>」 | 삭제의 의도만 적고 「봇 삭제 접수 — 다음 기동에서 정리: <bot_id>」. `data.signal_key_revoked`는 `false`, `data.budget_released`는 0. 다음 기동이 열린 주문의 취소와 예산 환수까지 삭제의 단계를 모두 밟는다. 그때까지 그 봇은 목록에 남고 그 계좌의 `account delete`는 거부된다 |
| 실행 중인 봇의 `bot start` | `BOT_STATE_CONFLICT`(종료 코드 1) | 성공(실행은 그대로 하나) |
| 정지 중인 봇의 `bot stop`·`bot start` | `bot stop`은 `BOT_STATE_CONFLICT`(종료 코드 1), `bot start`는 받아들여짐 | `bot stop`은 같은 정지의 답을 받아 성공. `bot start`는 그 정지가 끝난 뒤 시작하고 성공(그 사이에 다시 정지하면 `BOT_STATE_CONFLICT`) |
| 텔레그램 `/stop`과 다른 요청이 겹친 정지의 「봇 중지」 알림 | 먼저 온 정지의 것 | 더 나가거나 빠질 수 있다 — 예: 텔레그램 `/stop`의 정지 중에 시작·재개나 삭제가 오면 나가고, 명령의 정지 뒤 시작을 기다리는 중에 텔레그램 `/stop`이 오면 빠진다(서버 종료 중에는 전달되지 않을 수 있다) |
| 에러(자동 재시작 대기)인 봇의 `bot start` | 시작, 재시작 횟수와 오류 메시지가 남고 「봇 시작」 알림 | 바로 시작, 횟수와 오류 메시지를 지우고 알림 없음 |
| 이미 멈춘 봇(생성됨·중지됨)의 `bot stop` | `BOT_STATE_CONFLICT` | 성공, `cleanup`의 `cancelled`·`failed`·`incomplete`·`steps_failed`는 0, `lookup_failed`는 `false` |
| 결재의 봇 정지가 이미 멈춘 봇을 만남 | 성공(충돌을 삼킴) | 성공(멱등). 감독자가 닫힌 봇이면 실행 실패 |
| 텔레그램 `/stop` — 생성됨·중지됨 | 「이미 중지된 봇입니다」 | 확인 없이 「상태: 이미 중지됨」 |
| 텔레그램 `/stop` — 에러(재시작 대기)·중지 중 | 「이미 중지된 봇입니다」 | 확인 뒤 정지, 머리의 「상태:」에 이전 상태 |
| 결재 `bot_resume`의 사전 검증 | 중지·에러만 통과 | 봇이 있으면 통과(실행 중이면 그대로 성공, 생성됨이면 시작) |
| 삭제 중인 봇의 `bot stop` | 봇의 상태로 정함 | `BOT_NOT_FOUND` |
| 조회 뒤 삭제가 끝난 봇의 `bot stop` | `BOT_STATE_CONFLICT` | `BOT_NOT_FOUND` |
| 삭제 중이거나 조회 뒤 삭제가 끝난 봇의 `bot start` | 받아들여지거나 `BOT_STATE_CONFLICT` | `BOT_NOT_FOUND` |
| 열린 주문이나 예산 환수나 저장에서 멈춘 삭제 뒤의 `bot start` | 시작됨 | `BOT_NOT_FOUND` (그 삭제는 `BOT_STATE_CONFLICT`, 다시 삭제하면 처음 단계부터 돈다) |
| 열린 주문이 남은 봇의 `bot remove`, 결재 `bot_delete`(취소가 거절되거나 증권사에 닿지 않음, 이미 체결됐지만 아직 반영되지 않음, 증권사에 제출을 시작해 추적 기록이 끝나기 전) | 성공 — 주문이 열린 채 예산이 돌아옴 | 예산을 환수하지 않고 멈춘다: `BOT_STATE_CONFLICT`(종료 코드 1, 결재는 실행 실패), 「삭제가 끝나지 않은 봇입니다 — 다시 삭제하세요」, 「봇 정리 미완」 알림. 기동이 잇는 삭제도 같다. 정지가 끊어 접수 여부 미상으로 끝난 제출은 세지 않는다. 봇은 목록에 남고 예산이 묶인다. 주문이 닫히면(취소, 체결의 반영, 날이 바뀐 뒤의 만료) 다시 삭제가 끝낸다. 만료는 체결의 조회가 성공해야 적히므로 실전 계좌의 증권사 연결이 돌아오지 않으면 그 봇과 계좌를 지울 수 없다. 멈춘 뒤 그 봇에 포지션이 생기면 새 결재 요청과 재상신은 사전 검증에서 거부된다 — 실행 실패한 결재를 다시 승인하거나 `ante bot remove`로 끝낸다 |
| 삭제 중이거나 삭제된 봇이 이미 요청한 주문, 정정, 스탑 | 주문과 정정은 증권사로 나가고 스탑은 등록될 수 있음 | 나가지 않는다(열린 주문의 취소는 나간다). 주문(스톱지정가 포함)이면 「삭제 중이거나 삭제된 봇의 주문을 내지 않음」(warning) 알림이 나가고, 매도였으면 포지션이 남으므로 직접 확인한다. 정정은 `bot_deleted`로 거부되고 알림이 없다 |
| 삭제 중인 봇의 `bot remove` | 둘이 함께 돌아 하나가 오류로 끝날 수 있음 | 같은 삭제를 기다려 성공 |
| 삭제 중이거나 삭제가 멈춘 봇의 `treasury allocate`·`deallocate`, 결재 `budget_change` | 받음 | `TREASURY_BOT_NOT_STOPPED`(결재는 실행 실패) — 문구는 다시 삭제하라고 안내한다 |
| 없는 봇, 다른 계좌의 봇, 삭제 중이거나 삭제가 멈춘 봇의 결재 `budget_change` | 요청을 받음 | 요청·재상신은 `APPROVAL_VALIDATION_ERROR`. 요청 뒤에 봇이 없어지거나 계좌가 맞지 않으면 실행이 `BOT_NOT_FOUND`·`VALIDATION_ERROR`로 실패한다 |
| 실행 중·정지 중인 봇의 `bot update` | `EXECUTION_ERROR` | `BOT_STATE_CONFLICT` |
| 에러(자동 재시작 대기)인 봇의 `bot update`, 결재의 전략 교체·배정 | 받음(결재의 전략 교체는 요청에서 거부) | `BOT_STATE_CONFLICT`(결재는 실행 실패) — 먼저 `bot stop`(예약된 재시작도 취소된다) |
| `bot list`·`bot status`·`bot info`의 봇 | 멈춘 사유 없음 | `stop_reason` 키(`command`, `approval`, `telegram`, `rule_engine`, `account_suspended`, `restart_exhausted`, `shutdown`, `server_restart`, 또는 `null`). 서버가 멈춘 동안의 `bot list`·`bot info`에도 이 키가 있고(아래 칸), `bot status`는 서버가 있어야 한다(`IPC_SERVER_NOT_RUNNING`) |
| 서버가 멈춘 동안의 `bot list`·`bot info` | 상태는 DB의 행(늘 생성됨), 사유의 키 없음, 삭제가 끝난 봇도 `bot info`에 보임 | 상태와 `stop_reason`을 저장된 바라는 상태에서 채운다. 삭제가 적힌 봇은 목록에 남고(생성됨이나 중지됨, 사유 `null`), 삭제가 끝난 봇의 `bot info`는 `BOT_NOT_FOUND`(종료 코드 1) |
| 서버가 다시 뜬 뒤의 봇 | 목록에 없음(DB의 행은 남음) | 실행 중이던 봇은 중지됨과 `server_restart`(시작하지 않는다), 멈춘 봇은 중지됨과 저장된 사유, 한 번도 돌지 않은 봇은 생성됨. 끝나지 않은 삭제는 기동이 이어 간다. 올린 첫 기동에는 되살린 봇이 모두 생성됨 |
| 재시작 한도를 다 쓴 봇, 자동 재시작을 끈 봇의 실패 | 에러에 남고 주문을 정리하지 않음 | 열린 주문(스톱지정가 포함) 취소 뒤 중지됨, 사유 `restart_exhausted` |
| 시그널 수 초과 | 한도 전에도 「봇 에러」 알림과 재시작 횟수, 한도에서 중지됨과 「봇 중지」 | 한도 전에는 스텝 이벤트만, 한도에서 실행의 실패(에러와 자동 재시작 정책) |
| 계좌 정지를 만난 봇 | 실행 중은 중지됨, 에러(재시작 대기)는 에러에 남음 | 둘 다 정지 중을 거쳐 중지됨, 사유 `account_suspended` |
| 정리의 실패와 기한, 감독자의 결함 | 알림 없음 | 「봇 정리 미완 — 직접 확인 필요」(warning) 알림, 감독자가 예상 밖 예외로 멈추면 「봇 감독자 결함 — 닫힌 채 멈춤」(error) 알림과 그 봇의 명령 거부(서버를 다시 띄울 때까지) |
| 정지의 `on_stop` 예외 | 명령은 실패하고 봇이 정지 중에 남음 | 정지는 성공, 예외는 서버 로그 |
| 전략의 생성자나 `on_start`가 실패하는 `bot start`, 결재의 재개·배정 | `EXECUTION_ERROR`(종료 코드 1), 결재는 실행 실패 | 성공(종료 코드 0, 결재는 승인 완료), 그 실패는 봇의 실행의 실패(「봇 에러」 알림과 자동 재시작 정책) |

- 봇의 바라는 상태와 `stop_reason`은 DB의 새 표에 저장되어 서버가 다시 떠도 남습니다(위 칸). 자동 재시작 대기(에러)인 봇과 삭제가 멈춘 봇은 `null`입니다. 앞 버전으로 내리기 전에 서버를 띄워 끝나지 않은 봇 삭제(서버가 멈춘 동안 접수된 삭제 포함)를 끝내세요 — v0.12.0은 그 표를 읽지 않습니다. 내리면 서버의 목록에 봇이 없고, 서버를 멈춘 `bot list`에는 접수만 된 삭제의 봇이 남습니다.
- 계좌 정지(`account suspend`, `system halt`)는 봇의 정지를 기다리지 않고 돌아옵니다. 그 직후의 `bot list`에는 정지 중(`stopping`)인 봇이 보일 수 있습니다.
- 설정 수정과 전략 교체에는 30초 기한이 있습니다. 넘기면 「편집이 기한 30초를 넘김 — 반영 여부 확인 필요」로 `BOT_STATE_CONFLICT`입니다.

---

## 서버 실행 여부의 판정

`system start`·`system stop`·`update`와 서버가 멈춰 있어야 하는 구조 변경 명령은 서버가 실행 중인지를 PID 파일만이 아니라 서버가 쥔 실행 잠금(PID 파일 이름에 `.lock`을 붙인 파일, 기본 `run/ante.pid.lock`)으로 먼저 봅니다. 서버를 평소처럼 띄우고 멈출 때의 결과는 그대로이고, 아래 칸이 바뀝니다.

| 칸 | 전 | 뒤 |
|----|----|----|
| 죽은 서버가 남긴 PID 파일의 값이 CLI 자신의 PID와 같을 때의 `system start`·`update` | `ALREADY_RUNNING`·`UPDATE_SERVER_RUNNING` | 통과 |
| 같은 때의 `system stop` | CLI 자신에게 종료 시그널 | `PROCESS_NOT_FOUND`(종료 코드 1), PID 파일을 정리 |
| 서버가 실행 중이지만 PID 파일의 값이 CLI 자신의 PID이거나 죽은 PID일 때(다른 컨테이너에서 돌린 CLI 등)의 `system stop` | CLI 자신에게 종료 시그널을 보내거나 PID 파일을 지움 | 새 코드 `SERVER_PID_UNREACHABLE`(종료 코드 1). 시그널을 보내지 않고 PID 파일을 남긴다. 서버를 띄운 쪽에서 멈추세요 |
| 서버의 기동의 처음과 종료의 끝(PID 파일이 없거나 옛 값인 동안) | 실행 중이 아님 | 실행 중으로 본다: `system start`·`update`와 구조 변경은 거부. `system stop`은 PID 파일이 없으면 전과 같이 `PID_NOT_FOUND`(종료 코드 1)이고, 옛 값이 CLI 자신의 PID이거나 죽은 PID이면 위 칸의 `SERVER_PID_UNREACHABLE`. 종료를 기다리는 스크립트는 PID 파일이 사라지는 것이 아니라 프로세스가 끝나는 것을 기다리세요 |
| 다른 계정으로 띄운 서버가 살아 있고 이 CLI가 시그널을 보낼 수 없을 때 | 실행 중이 아님. `system stop`은 `PROCESS_NOT_FOUND`를 내며 그 서버의 PID 파일을 지움 | 실행 중으로 본다: `system start`·`update`와 구조 변경은 거부되고, 서버가 멈췄다고 보고 직접 하던 명령은 거부되거나 서버로 넘어간다. `system stop`은 `EXECUTION_ERROR`(종료 코드 1)이고 PID 파일이 남는다 |
| 잠금 파일을 열거나 걸 수 없을 때 | PID 파일만 보고 판정 | 거부(종료 코드 1). 문구에 잠금 파일의 경로가 있다 |

- 잠금 파일은 서버를 띄운 계정만 열 수 있고 서버가 끝나도 남습니다. 서버를 다른 계정으로 띄운 적이 있어 `Permission denied`로 거부되면, 서버가 멈춘 것을 확인하고 그 파일의 소유자를 서버와 CLI를 돌리는 계정으로 바꾸세요.
- v0.12.0의 서버를 멈추고 올리는 순서는 [올리는 차례](#올리는-차례)에 있습니다.

---

## ✅ 바뀌지 않은 것

- **text 출력과 종료 코드** — [v0.13.0에서 올린 뒤 달라지는 것](#v0130에서-올린-뒤-달라지는-것), [v0.12.0에서 올린 뒤 달라지는 것](#v0120에서-올린-뒤-달라지는-것), [실패 출력의 변경](#-실패-출력의-변경), [`strategy info`의 text 출력 변경](#strategy-info의-text-출력-변경), [봇의 수명주기를 감독자가 맡은 뒤의 출력](#봇의-수명주기를-감독자가-맡은-뒤의-출력), [서버 실행 여부의 판정](#서버-실행-여부의-판정)에 적은 것을 빼고 그대로입니다.
- **전부터 봉투였던 명령의 JSON** — 다음 명령은 전부터 `{"status": "ok", "message", "data"}`를 냈고 그대로입니다.
  - `account activate`·`create`·`delete`·`repair-timezone`·`suspend`
  - `approval approve`·`cancel`·`cancel-invalid`·`reject`·`reopen`·`request`·`review`
  - `bot create`·`remove`
  - `member reactivate`·`reset-password`·`revoke`·`set-emoji`·`suspend`
  - `report submit`
  - `strategy validate`(성공)
  - `system clear-halt`·`halt`·`stop`
  - `treasury allocate`·`deallocate`
  - 위 표에서 「전부터 봉투」로 적은 분기
- **`feed`·`init`·`update`** — 이 문서의 봉투 전환 대상이 아니며, 각자의 JSON을 직접 냅니다.
- **`system start`** — 자식 프로세스를 띄우기 전에 봉투를 한 번 직접 냅니다. JSON 모드에서는 자식의 출력을 stderr로 보냅니다. 자식의 종료 코드로 끝나고, Ctrl+C에서는 종료 코드 0으로 끝납니다. 모두 그대로입니다.
- **`signal connect`의 스트림** — stdin·stdout 위의 JSON Lines 스트림은 그대로입니다. 성공 봉투는 내지 않고, 연결 실패는 위와 같이 에러 봉투를 냅니다.
