"""결재의 기한의 판정의 속성 테스트 (#3822).

저장된 기한과 지금은 둘 다 UTC ``isoformat()``이다. 마이크로초가 0이면 그 자리가
빠지므로 글자의 비교가 시각의 비교와 같은지 임의의 두 시각에서 본다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hypothesis import example, given
from hypothesis import strategies as st

from ante.approval.service import _is_overdue

_AT = datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC)
_TICK = timedelta(microseconds=1)
_MOMENTS = st.datetimes(min_value=datetime(2000, 1, 1), timezones=st.just(UTC))
_NEAR = st.one_of(
    st.integers(-2, 2).map(lambda n: n * _TICK),
    st.timedeltas(min_value=timedelta(days=-400), max_value=timedelta(days=400)),
)


@given(now=_MOMENTS.filter(lambda at: at.year < 9990), gap=_NEAR, whole=st.booleans())
@example(now=_AT, gap=_TICK, whole=True)
@example(now=_AT, gap=-_TICK, whole=True)
@example(now=_AT, gap=timedelta(0), whole=True)
def test_text_comparison_is_the_comparison_of_moments(
    now: datetime, gap: timedelta, whole: bool
) -> None:
    if whole:
        now = now.replace(microsecond=0)
    deadline = now + gap

    assert _is_overdue(deadline.isoformat(), now.isoformat()) == (deadline < now)


@given(now=_MOMENTS)
def test_empty_deadline_is_never_overdue(now: datetime) -> None:
    assert not _is_overdue("", now.isoformat())
