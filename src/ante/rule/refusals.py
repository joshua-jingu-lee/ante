"""새 주문을 거부하는 까닭과, 까닭마다 사람에게 알리는 방식의 표."""

from __future__ import annotations

from enum import StrEnum
from typing import NamedTuple


class Refusal(StrEnum):
    """규칙 엔진이 새 주문을 거부하는 까닭. 거부를 만드는 자리가 적는다.

    ``TREASURY_UNAVAILABLE``과 ``POSITIONS_UNAVAILABLE``의 값은 사유에 그대로 든다.
    """

    ACCOUNT_SUSPENDED = "account_suspended"
    ACCOUNT_STATUS_UNAVAILABLE = "account_status_unavailable"
    ACCOUNT_METADATA_UNAVAILABLE = "account_metadata_unavailable"
    ACCOUNT_NOT_READY = "account_not_ready"
    RULES_UNAVAILABLE = "rules_unavailable"
    SIDE = "side"
    ORDER_TYPE = "order_type"
    SYMBOL = "symbol"
    STOP_LIMIT_PRICE = "stop_limit_price"
    PRICE = "price"
    QUANTITY = "quantity"
    UNRECOVERED_BUY = "unrecovered_buy"
    TREASURY_UNAVAILABLE = "treasury_unavailable"
    POSITIONS_UNAVAILABLE = "positions_unavailable"
    MARKET_QUOTE = "market_quote"
    HOLDING_QUOTE = "holding_quote"
    FILLS_UNSETTLED = "fills_unsettled"
    PREFLIGHT_ERROR = "preflight_error"
    DAILY_LOSS = "daily_loss"
    TOTAL_EXPOSURE = "total_exposure"
    EXPOSURE_UNAVAILABLE = "exposure_unavailable"
    TRADING_HOURS_CLOSED = "trading_hours_closed"
    TRADING_HOURS_TIMEZONE = "trading_hours_timezone"
    POSITION_SIZE = "position_size"
    UNREALIZED_LOSS = "unrealized_loss"
    TRADE_FREQUENCY = "trade_frequency"
    TRADE_COUNT_UNAVAILABLE = "trade_count_unavailable"


class Notice(StrEnum):
    """거부를 사람에게 알리는 방식.

    - ``EACH``: 거부마다 알린다.
    - ``PACED``: ``NoticeInterval``을 지나 알린다.
    - ``ACTION``: 규칙이 정한 ``RuleAction.NOTIFY``가 거부마다 알린다.
    - ``SILENT``: 알리지 않는다. 거래 행과 전략의 ``rejected``는 남는다.
    - ``ABSENT``: 그 방향에서는 나지 않는 거부다.
    """

    EACH = "each"
    PACED = "paced"
    ACTION = "action"
    SILENT = "silent"
    ABSENT = "absent"


class RefusalNotice(NamedTuple):
    """까닭 하나의 매수와 매도의 알림과 그 근거."""

    buy: Notice
    sell: Notice
    basis: str


_EACH, _PACED, _ACTION = Notice.EACH, Notice.PACED, Notice.ACTION
_SILENT, _ABSENT = Notice.SILENT, Notice.ABSENT

_GATE = "rule-engine/07의 관문과 정정의 알림"
_LIQUIDATION = "rule-engine/07의 「청산 SELL 비대칭 정책」"
_RULE_LOAD = "rule-engine/07의 「규칙 로드 실패」"
_NO_SIDE = "방향이 매수도 매도도 아니다"
_ORDER_TYPE = "rule-engine/07의 「받지 않는 주문 유형」(#3853)"
_INPUTS = "rule-engine/07의 「판정 입력 조회 실패」(#3047)"
_QUOTE = "rule-engine/07의 「시장가 매수 시세」(#3097)"
_HOLDING = "rule-engine/07의 「보유 종목 시세」(#3102)"
_FILLS = "rule-engine/07의 「빠진 체결이 있는 동안의 매수」(#4000)"
_EXPOSURE = "동기화의 알림이 까닭을 말한다(#3955)"
_ACTIONS = "rule-engine/06의 「조치의 범위」"
_KEPT = "전부터 알리지 않는다"
_SELL = "매수는 전부터 알리지 않고, 매도가 거부되면 보유가 남을 수 있다(#3904)"

REFUSAL_NOTICES: dict[Refusal, RefusalNotice] = {
    Refusal.ACCOUNT_SUSPENDED: RefusalNotice(_EACH, _EACH, _GATE),
    Refusal.ACCOUNT_STATUS_UNAVAILABLE: RefusalNotice(_EACH, _EACH, _GATE),
    Refusal.ACCOUNT_METADATA_UNAVAILABLE: RefusalNotice(_EACH, _EACH, _GATE),
    Refusal.ACCOUNT_NOT_READY: RefusalNotice(_EACH, _EACH, _LIQUIDATION),
    Refusal.RULES_UNAVAILABLE: RefusalNotice(_EACH, _EACH, _RULE_LOAD),
    Refusal.SIDE: RefusalNotice(_SILENT, _SILENT, _NO_SIDE),
    Refusal.ORDER_TYPE: RefusalNotice(_PACED, _PACED, _ORDER_TYPE),
    Refusal.SYMBOL: RefusalNotice(_SILENT, _PACED, _SELL),
    Refusal.STOP_LIMIT_PRICE: RefusalNotice(_PACED, _PACED, _ORDER_TYPE),
    Refusal.PRICE: RefusalNotice(_SILENT, _PACED, _SELL),
    Refusal.QUANTITY: RefusalNotice(_SILENT, _PACED, _SELL),
    Refusal.UNRECOVERED_BUY: RefusalNotice(_SILENT, _ABSENT, _KEPT),
    Refusal.TREASURY_UNAVAILABLE: RefusalNotice(_EACH, _ABSENT, _INPUTS),
    Refusal.POSITIONS_UNAVAILABLE: RefusalNotice(_EACH, _ABSENT, _INPUTS),
    Refusal.MARKET_QUOTE: RefusalNotice(_SILENT, _ABSENT, _QUOTE),
    Refusal.HOLDING_QUOTE: RefusalNotice(_SILENT, _ABSENT, _HOLDING),
    Refusal.FILLS_UNSETTLED: RefusalNotice(_PACED, _ABSENT, _FILLS),
    Refusal.PREFLIGHT_ERROR: RefusalNotice(_SILENT, _PACED, _SELL),
    Refusal.DAILY_LOSS: RefusalNotice(_ACTION, _ABSENT, _ACTIONS),
    Refusal.TOTAL_EXPOSURE: RefusalNotice(_ACTION, _ABSENT, _ACTIONS),
    Refusal.EXPOSURE_UNAVAILABLE: RefusalNotice(_SILENT, _ABSENT, _EXPOSURE),
    Refusal.TRADING_HOURS_CLOSED: RefusalNotice(_SILENT, _PACED, _SELL),
    Refusal.TRADING_HOURS_TIMEZONE: RefusalNotice(_SILENT, _PACED, _SELL),
    Refusal.POSITION_SIZE: RefusalNotice(_ACTION, _ABSENT, _ACTIONS),
    Refusal.UNREALIZED_LOSS: RefusalNotice(_ACTION, _ABSENT, _ACTIONS),
    Refusal.TRADE_FREQUENCY: RefusalNotice(_SILENT, _ABSENT, _ACTIONS),
    Refusal.TRADE_COUNT_UNAVAILABLE: RefusalNotice(_SILENT, _ABSENT, _KEPT),
}

SELL_HINTS: dict[Refusal, str] = {
    Refusal.SYMBOL: "전략이 낸 종목의 값이 틀렸습니다. 전략을 확인하세요.",
    Refusal.PRICE: "전략이 낸 가격의 값이 틀렸습니다. 전략을 확인하세요.",
    Refusal.QUANTITY: "전략이 낸 수량의 값이 틀렸습니다. 전략을 확인하세요.",
    Refusal.TRADING_HOURS_CLOSED: "계좌의 거래 시간 밖에 낸 매도입니다.",
    Refusal.TRADING_HOURS_TIMEZONE: (
        "계좌의 시간대를 읽지 못했습니다. 서버를 멈춘 뒤 "
        "`ante account repair-timezone`으로 고치세요."
    ),
    Refusal.PREFLIGHT_ERROR: (
        "서버가 이 주문을 판정하지 못했습니다. 서버 로그의 오류와 "
        "`ante trade list --bot <봇 ID>`의 상태를 확인하세요."
    ),
}


def refusal_notice(refusal: Refusal, side: object) -> Notice:
    """그 방향의 알림의 방식. ``"sell"``이 아닌 방향은 매수의 칸을 읽는다."""
    row = REFUSAL_NOTICES[refusal]
    return row.sell if isinstance(side, str) and str.__eq__(side, "sell") else row.buy
