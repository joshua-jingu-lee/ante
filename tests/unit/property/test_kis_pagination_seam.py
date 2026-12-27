"""연속 조회의 공통부의 속성 테스트 (#3921).

임의의 쪽의 열에서, 기본의 선택의 결과는 고치기 전의 함수의 사본과 같고, 새 인자를 준
결과는 사본의 결과에서 얻은 기대와 같다. 고정된 칸의 표는
``tests/unit/test_kis_pagination_seam.py``에 있다. 증권사의 응답은 모두 가짜다.
"""

from __future__ import annotations

import asyncio
from typing import Any

from hypothesis import find, given
from hypothesis import strategies as st

from ante.broker.kis import KISDomesticAdapter
from tests.unit.kis_pagination_before import (
    ABSENT,
    AdapterBefore,
    Reply,
    compare_options,
    make_adapter,
    page,
    run_core,
)

_scalars = st.none() | st.booleans() | st.integers(-3, 3) | st.text(max_size=4)
_objects = st.dictionaries(st.sampled_from(["id", "qty", "odno"]), _scalars, max_size=2)
_rows = (
    st.just(ABSENT) | _scalars | _objects | st.lists(_objects | _scalars, max_size=3)
)
_cursors = (
    st.just(ABSENT)
    | st.sampled_from(["", "  ", "F-1", " N-2 ", "0"])
    | _scalars
    | st.lists(st.just("K"), max_size=1)
)
_marks = st.sampled_from(["F", "M"]) | st.sampled_from(
    ["D", "E", "", " F", "M ", "f", "FM"]
)
_going = st.builds(
    page,
    st.lists(_objects, max_size=2),
    st.sampled_from(["F", "M"]),
    st.sampled_from(["F-1", " F-2"]),
    st.sampled_from(["", "N-1", "N-2 "]),
)
_pages = st.tuples(
    st.lists(_going, max_size=4),
    st.lists(st.builds(page, _rows, _marks, _cursors, _cursors), max_size=3),
).map(lambda parts: [*parts[0], *parts[1]])
_options = st.fixed_dictionaries(
    {},
    optional={
        "cursor_suffix": st.sampled_from(["100", "200"]),
        "strict": st.booleans(),
        "object_row": st.booleans(),
    },
)


@given(pages=_pages, exempt=st.booleans())
def test_the_default_options_answer_like_the_copy(
    pages: list[Reply], exempt: bool
) -> None:
    """기본의 선택에서 값, 오류, 요청마다의 인자, 로그가 사본과 같다."""

    async def run() -> list[str]:
        return [
            (
                await run_core(
                    make_adapter(cls), pages, options={"cb_exempt_timeout": exempt}
                )
            ).seen()
            for cls in (AdapterBefore, KISDomesticAdapter)
        ]

    before, after = asyncio.run(run())
    assert after == before


@given(pages=_pages, options=_options)
def test_the_new_options_answer_as_derived_from_the_copy(
    pages: list[Reply], options: dict[str, Any]
) -> None:
    """새 인자의 어떤 짝에서도 결과가 사본에서 얻은 기대와 같다."""
    adapters = make_adapter(AdapterBefore), make_adapter(KISDomesticAdapter)
    assert asyncio.run(compare_options(adapters, pages, options))[2] == []


def test_the_generator_reaches_a_list_that_could_not_be_finished() -> None:
    """생성한 쪽의 열에 둘 넘게 이어 받고 경고로 끝나는 것이 있다."""

    def warned(pages: list[Reply]) -> bool:
        outcome = asyncio.run(run_core(make_adapter(AdapterBefore), pages))
        return len(outcome.calls) > 2 and bool(outcome.logs)

    find(_pages, warned)
