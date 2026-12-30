"""해외의 신규 주문은 한도로 돌려보낸 답에서만 다시 나간다 (#3963, 스펙 10).

기대는 스펙의 표에서 손으로 적었다. 목록에 없는 답의 끝은 접수 여부 미상이다. 요청은
가짜 세션으로만 나간다.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any

import pytest

from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN, APIError
from ante.broker.kis import _StopLimitCall
from tests.unit._breaker_matrix import MODEL, AnyWire, unpack
from tests.unit._overseas_ends import BEFORE, EXTRAS, domestic_ends, wide_answers
from tests.unit.kis_overseas_adapter_kit import overseas
from tests.unit.test_kis_order_outcome_unknown import Outcome

ORDER_TRS = ("TTTT1002U", "TTTT1006U", "VTTT1002U", "VTTT1001U")
URL = "https://example.invalid/uapi/overseas-stock/v1/trading/order"
MOST = 4
"기본값에서 요청 하나가 나가는 수의 상한."

RESENT, REFUSED, UNKNOWN, ACCEPTED = "다시 보냄", "거부", "미상", "받음"
LIMITED = {
    "429/absent/absent",
    "429/absent/EGW00201",
    "429/one/absent",
    "429/one/EGW00201",
    "200/one/EGW00201",
    "500/one/EGW00201",
    "502/one/EGW00201",
    "503/one/EGW00201",
    "429/upper-case-name",
    *(
        f"{status}/{shape}"
        for status in (200, 429, 500, 502, 503)
        for shape in ("two-names-limit", "empty-number")
    ),
}
"""증권사가 호출의 한도로 돌려보낸 답. 이 밖의 답 뒤에는 요청이 더 나가지 않는다.

이름이 대문자인 칸은 저장소가 코드로 읽지 않아 코드가 없는 답과 같다.
"""
REFUSALS = {
    "200/one/absent",
    "200/one/empty",
    "200/one/blank",
    "200/one/null",
    "200/one/number",
    f"200/one/{MODEL}",
    "200/one/APBK0919",
    f"400/one/{MODEL}",
    "400/one/APBK0919",
    f"403/one/{MODEL}",
    "403/one/APBK0919",
    f"418/one/{MODEL}",
    "418/one/APBK0919",
    *(
        f"{status}/{shape}"
        for status in (200, 400, 403, 418)
        for shape in ("refused-empty-number", "refused-plain-two-names")
    ),
}
SHAPES: dict[str, Outcome] = {
    **wide_answers(),
    "new-kind": lambda: RuntimeError("fake"),
}


def expected(name: str) -> str:
    if name in LIMITED:
        return RESENT
    if name in REFUSALS:
        return REFUSED
    return ACCEPTED if name.startswith("200/zero/") else UNKNOWN


def counted(name: str) -> int:
    """그 답 하나가 차단기에 적는 실패의 수(스펙 10의 「무엇을 세는가」)."""
    if "/" not in name:
        return int(name in ("timeout", "reset"))
    status, result, *rest = name.split("/")
    code = rest[0] if rest else EXTRAS.get(result, {}).get("msg_cd", "")
    known = bool(rest) or result in EXTRAS
    permanent = code in ("APBK0919", "APBK0013")
    if status == "200":
        text = code not in ("null", "number")
        refused = expected(name) in (REFUSED, ACCEPTED)
        plain = text and not permanent and code != "EGW00133"
        return int(known and plain and not refused)
    if status not in ("429", "500", "502", "503"):
        return 0
    read = known and result not in ("absent", "empty", "zero")
    return int(not (read and permanent))


async def send(tr_id: str, script: Sequence[Outcome]) -> dict[str, Any]:
    """요청 하나를 각본의 답으로 끝까지 보낸다."""
    made, _ = overseas(is_paper=tr_id.startswith("V"))
    wire, waits = AnyWire(*script), []
    made._session = wire

    async def free() -> None:
        return None

    async def wait(attempt: int, *_: Any) -> None:
        waits.append(attempt)

    made._rate_limit_wait = free  # type: ignore[method-assign]
    made._retry_handler.wait_and_log = wait  # type: ignore[method-assign]
    call, error, end = _StopLimitCall(), None, ACCEPTED
    try:
        await made._request_with_cont("POST", URL, tr_id, json_data={}, stop_limit=call)
    except APIError as caught:
        error = caught
        end = REFUSED
        if caught.error_code == ORDER_OUTCOME_UNKNOWN:
            end = UNKNOWN
            assert not caught.retryable
    assert {sent for sent, _ in wire.sent} == {tr_id}
    assert len(waits) == len(wire.sent) - 1
    return {
        "sent": len(wire.sent),
        "end": end,
        "counted": made.circuit_breaker.failure_count,
        "in_doubt": call.in_doubt,
        "error": error,
    }


def told(name: str, before: int = 0) -> dict[str, Any]:
    """한도의 답 ``before`` 번 뒤에 그 답이 이어질 때의 기대."""
    end = expected(name)
    sent = MOST if end == RESENT else before + 1
    return {
        "sent": sent,
        "end": REFUSED if end == RESENT else end,
        "counted": {RESENT: MOST, ACCEPTED: 0}.get(end, before + counted(name)),
        "in_doubt": end in (UNKNOWN, ACCEPTED),
    }


async def test_only_a_limit_reply_sends_the_order_again() -> None:
    """응답의 격자와 거래 코드 넷의 곱에서 보낸 수와 끝과 차단기의 값."""
    assert LIMITED | REFUSALS <= SHAPES.keys()
    wrong, ends = [], Counter[str]()
    for name, answer in SHAPES.items():
        for tr_id in ORDER_TRS:
            got = await send(tr_id, [answer])
            got.pop("error")
            if got != told(name):
                wrong.append(f"{tr_id} {name}: {got}")
            ends[expected(name)] += 1
    assert not wrong, (len(wrong), wrong[:20])
    assert ends == {RESENT: 76, REFUSED: 84, ACCEPTED: 72, UNKNOWN: 8192}


@pytest.mark.parametrize("limits", [1, 2, 3])
async def test_the_reply_after_a_limit_decides_the_end(limits: int) -> None:
    """한도의 뒤에 온 답이 끝을 정한다. 한도의 답의 꼴은 가리지 않는다."""
    wrong = []
    for limit in ("429/absent/absent", "200/one/EGW00201"):
        for name, answer in SHAPES.items():
            got = await send("TTTT1002U", [*[SHAPES[limit]] * limits, answer])
            got.pop("error")
            if got != told(name, limits):
                wrong.append(f"{limit} x{limits} {name}: {got}")
    assert not wrong, (len(wrong), wrong[:20])


@pytest.mark.parametrize(
    "name",
    [
        "429/absent/EGW00301",
        "429/absent/EGW00302",
        f"429/absent/{MODEL}",
        "429/absent/empty",
        "429/absent/blank",
        "429/absent/null",
        "429/absent/number",
        "429/one/blank",
        "429/one/number",
        "429/zero/absent",
        "429/zero/EGW00201",
        "429/blank/EGW00201",
        "429/not-json",
        "429/one/APBK0919",
        "200/one/APBK0013",
        "400/one/APBK0013",
        "403/one/APBK0013",
        "500/one/APBK0919",
        "504/one/EGW00201",
        "408/one/APBK0919",
        "400/one/absent",
        "200/one/APBK0600",
        "200/one/EGW00133",
        "429/nothing",
        "429/other-name-unsure",
        "429/other-name-unknown",
        "429/two-names-differ",
        "429/numbered-limit",
        "429/numbered-no-code",
        "200/numbered-limit",
        "500/numbered-by-int",
        "200/refused-other-name-301",
        "200/refused-other-name-302",
        "200/refused-two-names",
        "400/refused-permanent-two-names",
        "200/refused-numbered-no-code",
        "200/refused-numbered-permanent",
        "400/refused-numbered",
        "200/padded-APBK0919",
        "400/padded-APBK0919",
        "200/padded-EGW00301",
        "timeout",
        "new-kind",
    ],
)
async def test_the_named_replies_end_unknown_after_one_request(name: str) -> None:
    for tr_id in ORDER_TRS:
        got = await send(tr_id, [SHAPES[name]])
        assert (got["sent"], got["end"]) == (1, UNKNOWN), tr_id


async def test_the_failure_tells_the_reply() -> None:
    """미상은 까닭의 글을 싣고, 거부와 끝까지 한도인 주문은 증권사의 코드로 끝난다."""
    for tr_id in ORDER_TRS:
        late = (await send(tr_id, [SHAPES["timeout"]]))["error"]
        assert str(late).endswith("다시 보내지 않음: 타임아웃 (10초 초과)")
        for name, code in (
            ("200/one/APBK0919", "APBK0919"),
            ("429/one/EGW00201", "EGW00201"),
        ):
            assert (await send(tr_id, [SHAPES[name]]))["error"].error_code == code


async def test_the_domestic_requests_end_as_before() -> None:
    """국내의 부름은 거래 코드의 두 벌에서 모두 고치기 전과 글자까지 같다."""
    before = unpack(BEFORE.read_text(encoding="utf-8"))
    cells = 0
    for is_paper in (False, True):
        now = await domestic_ends(is_paper=is_paper)
        assert list(now) == list(before)
        for name, row in now.items():
            for what, after in row.items():
                assert after == before[name][what], f"{is_paper} {name} {what}"
                cells += 1
    assert cells == 27365
