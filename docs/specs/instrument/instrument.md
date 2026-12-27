# Instrument 모듈 세부 설계

> ⚠️ 이 문서는 설계 의도와 인터페이스 계약을 기술합니다. 구현 코드는 `src/ante/instrument/` 을 참조하세요.

> 참조: [architecture.md](../../architecture/README.md), [notification.md](../notification/notification.md) 종목명 병기, [cli/README.md](../cli/README.md) instrument 커맨드

## 개요

Instrument 모듈은 **종목 마스터 데이터를 중앙 관리하는 모듈**이다.
종목코드(symbol)와 거래소(exchange)를 복합 키로 관리하며, 종목명·유형 등 메타데이터를 제공한다.

**주요 기능:**
- **Instrument 모델**: 종목 메타데이터 불변 객체 (frozen dataclass)
- **InstrumentService**: 전체 종목 메모리 캐시 + SQLite 영속화
- **CLI**: `ante instrument list`, `ante instrument search`

## 설계 결정

### 복합 PK (symbol, exchange)

동일 종목코드가 거래소별로 다른 종목을 가리킬 수 있다. 복수 거래소 지원을 위해 `(symbol, exchange)` 복합 PK를 사용한다.

### TTL 기반 메모리 캐시

한국 상장 종목 ~2,500개는 전체를 메모리에 적재해도 합리적인 수준이다. 미국을 동기화하면 어림으로 1만 건쯤이 더해진다.
`initialize()` 시 전체 로드 후 `bulk_upsert()` 시 캐시도 즉시 갱신한다(`delisted`로 상폐 표시한 종목은 제외).
`get_name()`은 동기 메서드로 제공하여 알림 핸들러 등에서 `await` 없이 호출 가능하다.

캐시는 `cache_ttl_seconds` (기본 3600초) 경과 후 자동 만료되며, 다음 `get` 호출 때 DB에서 재로드된다. 도는 서버의 이름(`get_name`·`format_label`)은 명령으로 받은 것을 다음 기동에 읽는다.
`time.monotonic()` 기반으로 캐시 로드 시각을 추적한다.

### exchange 기본값 "KRX"

symbol 관련 필드/파라미터의 `exchange: str = "KRX"` 기본값은 하위 호환을 위한 것이다. `InstrumentService`의 `get`·`get_name`·`format_label`은 `exchange`가 필수다.

> canonical exchange 허용값·검증 계약 SSOT: [core.md `## Canonical Exchange Vocabulary`](../core/core.md#canonical-exchange-vocabulary).
> Instrument는 canonical-only(`*` 거부) 표면이며, instrument CLI `list`/`sync`/`import`의
> non-canonical 신규 입력은 `INSTRUMENT_INVALID_EXCHANGE` 코드 + non-zero exit + 구조화 error
> payload로 거부된다 (#1577 완료).

## Instrument 모델

정의: `ante.instrument.models.Instrument` (코드가 정본이다).

- `symbol`: 종목코드 (예: "005930")
- `exchange`: 거래소 (예: "KRX")
- `name`: 한글명 (예: "삼성전자")
- `name_en`: 영문명 (예: "Samsung Electronics")
- `instrument_type`: 유형 (예: "stock", "etf", "etn")
- `logo_url`: 로고 이미지 URL
- `listed`: 상장 여부
- `updated_at`: 마지막 갱신 시각 (datetime string)

`symbol`·`exchange`는 기본값이 없다(필수). `listed`의 기본값은 `True`, 나머지 필드의 기본값은 `""`이다.

## DB 스키마

테이블 정의: [`instruments`](../../architecture/generated/db-schema.md#instruments) (코드의 DDL에서 생성된다).

## InstrumentService

생성자 인자: `src/ante/instrument/service.py`의 `InstrumentService.__init__`(시그니처와 설명은 소스의 독스트링이 정본이다).

공개 메서드: `src/ante/instrument/service.py`의 `InstrumentService`(시그니처와 설명은 소스의 독스트링이 정본이다).

구현: `src/ante/instrument/service.py` 참조

## CLI 커맨드

CLI 명령 시그니처의 SSOT는
[cli/03-commands.md](../cli/03-commands.md#ante-instrument--종목-관리)다. 이 절은
Instrument 도메인의 조회·동기화 동작만 설명한다.

### `ante instrument list`

```
ante instrument list [--exchange KRX] [--type stock|etf|etn...] [--listed-only] [--db-path <경로>]
```

옵션: [CLI 레퍼런스의 `ante instrument list`](../../../guide/cli.md#ante-instrument-list) (코드에서 생성된다).

출력 컬럼: `symbol`, `name`, `name_en`, `type`, `listed`

### `ante instrument search <keyword>`

```
ante instrument search <keyword> [--limit 20] [--listed-only] [--db-path <경로>]
```

옵션: [CLI 레퍼런스의 `ante instrument search`](../../../guide/cli.md#ante-instrument-search) (코드에서 생성된다).

출력 컬럼: `symbol`, `exchange`, `name`, `name_en`, `type`

### `ante instrument sync`

```
ante instrument sync [--exchange KRX|US] [--db-path <경로>]
```

증권사의 공개 종목 마스터 파일(`KRX`는 코스피·코스닥, `US`는 미국의 세 거래소)에서 종목 마스터 데이터를 받아 DB에 동기화한다.

증권사의 공개 종목 마스터 파일을 인증(토큰 발급) 없이 내려받으며, 설정 파일의 `[broker]` 절과 계좌의 인증값을 쓰지 않는다. 받은 목록이 비면 `INSTRUMENT_SYNC_FAILED`다. 코스피·코스닥 중 한 시장이라도 받지 못하면(그 시장이 0건인 경우 포함) 받은 목록 전체를 버리고 같은 `INSTRUMENT_SYNC_FAILED`(종료 1)로 끝나며, 상폐 표시와 등록·갱신을 하지 않는다(서버 기동의 종목 적재는 받은 시장만 적재한다).

이번 목록에 없는 상장 종목의 상폐 표시와 목록의 등록·갱신은 한 트랜잭션이라, 쓰는 도중에 실패하면 이 동기화의 상폐 표시와 등록·갱신은 어느 것도 반영되지 않는다. 서버가 도는 동안 실행하면 이 명령의 쓰기가 끝날 때까지 서버의 쓰기가 기다린다. 기다림이 5초를 넘기면 서버의 그 쓰기가 실패한다. 잰 값(개발 기기, 1만 3천 행)은 보통의 동기화가 0.3~0.8초, 전량 교체가 1.2초다.

`US`는 세 파일 가운데 하나라도 받지 못하거나 꼴이 다르면 `INSTRUMENT_SYNC_FAILED`(종료 1)로 끝나고 아무것도 쓰지 않는다. 뜻을 모르는 종목([겹친 종목](../broker-adapter/09-kis-overseas-adapter.md#거래소와-종목)과, 글자나 유형이나 통화를 몰라 뺀 행에만 있는 종목)은 저장하지 않고, 이미 저장된 행은 이름도 상장 표시도 그대로 둔다. 출력의 `overlapping`은 겹친 종목의 수이고 `dropped`는 뜻을 모르고 뺀 행의 수다. `dropped`는 지수와 워런트와 달러가 아닌 행을 세지 않는다.

### `ante instrument import <filepath>`

```
ante instrument import <filepath> [--dry-run] [--db-path <경로>]
```

CSV/JSON 파일에서 종목 데이터를 일괄 등록/갱신한다. 파일 확장자로 형식을 자동 감지한다. `--dry-run` 옵션으로 실제 반영 없이 미리 확인 가능.

DB에 접근하기 전에(`--dry-run`에서도) 모든 행을 검사해, 거부할 행이 있으면 아무것도 쓰지 않고 실패한다. 첫 행에 `symbol`·`exchange` 키가 없는 경우, 객체가 아닌 행, KRX가 아닌 정본 거래소의 행에 `symbol` 값이 없는 경우(키 없음·`null`·CSV의 빠진 칸)의 거부 코드는 `INSTRUMENT_MISSING_COLUMNS`이고, `KRX`와 `US`의 행의 종목이 [꼴](../core/core.md#krx-symbol-shape)과 다르면 `INSTRUMENT_INVALID_SYMBOL`이다. 거부할 행이 여럿이면 그 가운데 하나만 보고한다. 쓰기는 한 트랜잭션이라, 쓰는 도중에 실패하면 이 가져오기의 어떤 행도 반영되지 않는다.

> 파일 구조: [docs/architecture/generated/project-structure.md](../../architecture/generated/project-structure.md) 참조

## 타 모듈 설계 시 참고

- **Notification**: 종목코드를 직접 포맷하는 **알림 발행자**(`TradeRecorder`·`PositionReconciler`·`FillReconcileScheduler`·`RuleEngine` 등)에 `instrument_service`를 선택 주입(`instrument_service: InstrumentService | None = None`)하고, 발행 지점에서 `format_label`로 `{symbol} (종목명)`을 병기한다. 표기 SSOT는 `format_label` 한 곳이며, 각 발행자가 `get_name`을 개별 조합하지 않는다. 미주입(`None`)이면 종목코드만 표기하는 기존 경로를 유지한다(`NotificationService` 자체가 아니라 발행자 측 주입 — #2377).
  - **직접 reply consumer (`TelegramCommandReceiver` `/stop`)**: 위 발행자들은 `NotificationEvent`를 `parse_mode="Markdown"`으로 전송하므로 `format_label`을 `markdown=True`로 호출하지만, `TelegramCommandReceiver`는 `/stop` 보유종목 응답을 `_reply()`로 **직접 전송**하며 `parse_mode`를 설정하지 않는 **plain transport**다. 따라서 `format_label(symbol, exchange, markdown=False)`(plain 모드)로 호출한다. exchange는 `bot.config.account_id` → `account_service.get(...).exchange`로 해석하되 실패/미주입 시 `KRX`로 폴백하고, `instrument_service` 미주입 시 종목코드만 표기하는 기존 경로를 유지한다. plain 모드도 종목명을 Markdown 특수문자 escape 처리하므로(발행자 측 plain 라벨이 `NotificationEvent` Markdown 전송에 삽입되는 경로의 발송 실패 방지 계약 공유), 특수문자를 포함한 종목명은 plain reply에서 백슬래시가 리터럴로 보일 수 있다(bounded known-limitation — KRX 주식/ETF 종목명은 실무상 `_ * [` 백틱을 쓰지 않으며 종목코드는 항상 정확).
- **Data Pipeline**: 시세 데이터 수집 시 종목 메타데이터도 함께 갱신하는 설계 고려
- **CLI**: 종목 검색/조회 명령은 InstrumentService를 통해 구현한다.
