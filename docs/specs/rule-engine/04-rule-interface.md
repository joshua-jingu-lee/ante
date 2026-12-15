# Rule Engine 모듈 세부 설계 - 룰 인터페이스 (Rule ABC)

> 인덱스: [README.md](README.md)

# 룰 인터페이스 (Rule ABC)

> 소스: `src/ante/rule/base.py`

### Rule 클래스 메서드

공개 메서드: `src/ante/rule/base.py`의 `Rule`(시그니처와 설명은 소스의 독스트링이 정본이다).

### RuleResult (Enum)

> 소스: `src/ante/rule/base.py`

| 값 | 설명 |
|----|------|
| `PASS` | 통과 |
| `WARN` | 경고 (통과하되 로깅) |
| `BLOCK` | 차단 (거래 중지) |
| `REJECT` | 거부 (이 주문만 취소) |

### RuleAction (Enum)

> 소스: `src/ante/rule/base.py`

| 값 | 설명 |
|----|------|
| `LOG` | 로깅만 |
| `NOTIFY` | 알림 발송 |
| `STOP_BOT` | 봇 중지 |
| `HALT_ACCOUNT` | 계좌 중지 |

### RuleEvaluation (dataclass, frozen)

> 소스: `src/ante/rule/base.py`

| 필드 | 타입 | 설명 |
|------|------|------|
| `rule_id` | `str` | 룰 고유 ID |
| `rule_name` | `str` | 룰 표시 이름 |
| `result` | `RuleResult` | 평가 결과 |
| `action` | `RuleAction` | 위반 시 조치 |
| `message` | `str` | 평가 메시지 |
| `metadata` | `Dict[str, Any]` | 추가 메타데이터 |
