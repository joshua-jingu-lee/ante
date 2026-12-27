"""가진 금액과 요청한 금액의 견줌 — 의존 없는 순수 정의."""

from __future__ import annotations

import math

_SMALLEST = 1e-6
_ULPS = 8


def slack(*amounts: float) -> float:
    """금액들의 셈에서 같은 것으로 보는 차이.

    100만 분의 1과 그 금액들의 부동소수의 눈금 여덟 가운데 큰 쪽이다. 유한하지 않은
    금액이 하나라도 있으면 0이다.
    """
    if not all(map(math.isfinite, amounts)):
        return 0.0
    return max(_SMALLEST, *(_ULPS * math.ulp(amount) for amount in amounts))


def movable(want: float, have: float, *terms: float) -> float | None:
    """요청한 금액 가운데 옮길 금액. 옮길 수 없으면 ``None`` 이다.

    ``terms`` 는 ``have`` 를 셈한 금액들이다. 모자람이 ``slack`` 안이면 가진 금액을
    돌려주고, 돌려준 금액은 가진 금액을 넘지 않는다.
    """
    if have >= want:
        return want
    if have > 0 and want - have <= slack(want, have, *terms):
        return have
    return None
