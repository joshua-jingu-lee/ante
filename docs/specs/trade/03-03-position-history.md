# Trade 모듈 세부 설계 - 설계 결정 - PositionHistory — 포지션 변동 추적

> 인덱스: [03-design-decisions.md](03-design-decisions.md) | 모듈 인덱스: [README.md](README.md)

# PositionHistory — 포지션 변동 추적

구현: `src/ante/trade/position.py` 참조

> **체결(fill) 적용 경로 (#1946)**: `on_trade(record)`는 fill 경로에서 **FillApplier
> 단일 권위자**가 단일 DB 트랜잭션 안에서 호출한다(`Database.transaction()` 내
> `_db.execute`는 commit하지 않으므로 한 트랜잭션에 묶임). CAS advance + trade insert
> 와 원자적으로 묶여 crash-safe exactly-once를 보장한다. 상세:
> [03-08-fill-recovery.md](03-08-fill-recovery.md).
> 인메모리 포지션 캐시는 커밋된 DB의 미러다 — fill 경로에서는 FillApplier 트랜잭션이
> 예외 없이 COMMIT된 뒤에만 반영되고, 롤백되면 캐시는 바뀌지 않는다.

#### PositionSnapshot 필드

| 필드 | 타입 | 기본값 | 설명 |
|------|------|--------|------|
| `account_id` | `str` | — | 계좌 ID |
| `bot_id` | `str` | — | 봇 ID |
| `symbol` | `str` | — | 종목 코드 |
| `quantity` | `float` | — | 보유 수량 (0이면 청산 완료) |
| `avg_entry_price` | `float` | — | 평균 매입 가격 |
| `realized_pnl` | `float` | `0.0` | 실현 손익 (누적) |
| `updated_at` | `str` | `""` | 마지막 갱신 시각 |
| `exchange` | `str` | `"KRX"` | 거래소 코드 |

#### 퍼블릭 메서드

공개 메서드: `src/ante/trade/position.py`의 `PositionHistory`(시그니처와 설명은 소스의 독스트링이 정본이다).

> **보유를 넘는 매도 체결**: 매도 체결의 수량이 그 봇의 보유보다 크면 `on_trade`는 포지션
> 수량을 0으로 두고, 손익과 포지션 이력의 매도 수량을 보유 수량까지만 계산하며 경고 로그를
> 남긴다. `trades`에는 체결 수량 전부가 남는다 — 거래 기록은 증권사의 체결 사실이고 포지션은
> 봇의 장부다. `trades`와 포지션의 수량 차이는 대사가 비교하지 않는다. 넘친 수량은 그 봇의
> 장부 밖 보유(같은 계좌 다른 봇의 포지션이나 어느 봇에도 속하지 않은 보유)를 판 것이다 —
> 다른 봇의 포지션에서 나왔으면 증권사의 보유와 봇들의 포지션 합의 차이로 대사에 드러나고,
> 속하지 않은 보유에서 나왔으면 매도 전에 있던 차이가 줄어든다. 이 갈래는 실전 경로에서만
> 닿는다 — 가상 경로는 `FillApplier`가 `on_trade`보다 먼저 거부한다([03-08](03-08-fill-recovery.md)
> 「보유 초과 매도」).

**근거**:
- 체결 기록(TradeRecord)과 포지션 상태는 별도 관리 — 체결은 개별 이벤트, 포지션은 누적 상태
- 평균 매입 가격(avg_entry_price) 추적으로 실현 손익 정확 계산
- 포지션 변동 이력으로 "진입 → 추가 매수 → 일부 청산 → 전량 청산" 전체 경로 추적
