"""Broker 데이터 모델."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ante.broker.exceptions import APIError
from ante.core.fill_report import order_number_key, sent_symbol
from ante.core.price import is_valid_price


@dataclass(frozen=True)
class CommissionInfo:
    """증권사별 수수료율 정보.

    buy_commission_rate: 매수 수수료율 (예: 0.00015 = 0.015%)
    sell_commission_rate: 매도 수수료율 (세금 포함, 예: 0.00195 = 0.195%)

    변경 이유: 기존 commission_rate + sell_tax_rate 분리 방식은 국내주식 전용이었다.
    해외주식은 매도 세금 구조가 다르므로, 매수/매도 총비용을 각각 단일 필드로
    표현하여 시장에 무관하게 동일한 인터페이스를 제공한다.
    """

    buy_commission_rate: float = 0.00015
    sell_commission_rate: float = 0.00195

    def calculate(self, side: str, filled_value: float) -> float:
        """체결 금액 기반 수수료 계산.

        매수: filled_value × buy_commission_rate
        매도: filled_value × sell_commission_rate
        """
        if side == "sell":
            return filled_value * self.sell_commission_rate
        return filled_value * self.buy_commission_rate


@dataclass(frozen=True)
class StopLimitTerms:
    """스톱지정가 주문의 지정가와 조건 가격."""

    limit_price: float | None
    stop_price: float | None

    def truncated(self) -> tuple[int, int] | None:
        """정수로 자른 지정가와 조건 가격.

        둘 가운데 하나라도 유한한 양수가 아니거나 자른 값이 1보다 작으면 ``None``.
        """
        if not is_valid_price(self.limit_price) or not is_valid_price(self.stop_price):
            return None
        limit, stop = int(self.limit_price), int(self.stop_price)
        return (limit, stop) if min(limit, stop) >= 1 else None


@dataclass(frozen=True, slots=True)
class LivingOrder:
    """증권사에 살아 있는 주문 하나. ``left`` 는 정정하거나 취소할 수 있는 수량."""

    number: str
    original: str
    left: float


@dataclass(frozen=True, slots=True)
class LivingAnswer:
    """살아 있는 주문을 물은 답. ``orders`` 가 없으면 모름, ``asked_at`` 은 물은 때."""

    orders: list[LivingOrder] | None
    asked_at: float


def traced_numbers(number: str, originals: dict[str, str]) -> Sequence[str]:
    """그 번호에서 원주문번호를 따라간 번호들(그 번호부터). 고리는 한 번만 돈다.

    ``originals`` 의 열쇠는 견주는 꼴(``order_number_key``)이다."""
    chain, seen = [number], {order_number_key(number), ""}
    while (before := originals.get(order_number_key(chain[-1]), "")) and (
        order_number_key(before) not in seen
    ):
        chain.append(before)
        seen.add(order_number_key(before))
    return chain


def without_repeats(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """종목과 수량과 평단이 같은 행의 되풀이를 뒤의 것 하나로 센 보유의 목록."""
    return list({(sent_symbol(r["symbol"]), *_held(r)): r for r in rows}.values())


def one_row_each(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """보유의 목록을 종목마다 한 행으로 만든다(규칙은 broker-adapter/15).

    되풀이가 아닌데 두 번 온 종목은 어느 것이 전부인지 모르므로 ``APIError`` 다.
    """
    kept, seen = without_repeats(rows), set()
    for row in kept:
        if sent_symbol(row["symbol"]) in seen:
            raise APIError(f"보유의 한 종목이 다른 값으로 두 번 왔다: {row['symbol']}")
        seen.add(sent_symbol(row["symbol"]))
    return kept


def _held(row: dict[str, Any]) -> tuple[Any, Any]:
    """대사가 쓰는 수량과 평단."""
    return row["quantity"], row.get("avg_price", 0.0)
