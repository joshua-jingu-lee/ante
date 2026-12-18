"""거래 시간 규칙의 설정 해석의 속성 테스트(#3590).

검사를 통과한 설정은 생성과 평가가 같은 뜻으로 읽고, 이전 코드가 설정의 두
시각을 그대로 쓰던 값은 같은 구간과 같은 판정을 낸다.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from hypothesis import given
from hypothesis import strategies as st

from ante.core import clock
from ante.rule.base import RuleContext, RuleResult
from ante.rule.exceptions import RuleConfigError
from ante.rule.global_rules import TradingHoursRule

_ZONES = st.one_of(
    st.none(),
    st.just(UTC),
    st.just(timezone(timedelta(hours=9))),
    st.just(timezone(timedelta(hours=-5))),
)
_SPECS = st.sampled_from(["hours", "minutes", "seconds", "milliseconds", "auto"])
_SPACES = st.sampled_from(["", " ", "  ", "\t"])


def _format(draw: st.DrawFn, moment: time) -> str:
    text = moment.isoformat(timespec=draw(_SPECS))
    if draw(st.booleans()):
        text = text.replace("+00:00", "Z")
    if draw(st.booleans()):
        text = text.replace(":", "")
    if draw(st.booleans()):
        text = "T" + text
    return draw(_SPACES) + text + draw(_SPACES)


@st.composite
def _time_text(draw: st.DrawFn) -> str:
    return _format(draw, draw(st.times(timezones=_ZONES)))


@st.composite
def _ordered_window_text(draw: st.DrawFn) -> str:
    start, end = sorted([draw(st.times()), draw(st.times())])
    if draw(st.integers(min_value=0, max_value=3)) == 0:
        start = start.replace(tzinfo=draw(_ZONES))
        end = end.replace(tzinfo=draw(_ZONES))
    return f"{_format(draw, start)}-{_format(draw, end)}"


@st.composite
def _window_text(draw: st.DrawFn) -> str:
    first = draw(_time_text())
    second = draw(_time_text())
    shape = draw(st.integers(min_value=0, max_value=3))
    if shape == 0:
        return f"{first}-{second}"
    if shape == 1:
        return f"{first}--{second}"
    if shape == 2:
        return f"{first}-{second}-{draw(_time_text())}"
    return first


_ALLOWED_HOURS = st.one_of(
    _ordered_window_text(),
    _window_text(),
    st.text(alphabet="0123456789:-+.TZ ", max_size=16),
    st.just(""),
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False),
    st.lists(st.text(max_size=5), max_size=2),
    st.dictionaries(st.text(max_size=3), st.integers(), max_size=2),
)
_TIMEZONE = st.one_of(
    st.just("Asia/Seoul"),
    st.text(max_size=8),
    st.none(),
    st.integers(),
    st.lists(st.text(max_size=3), max_size=2),
)


def _reference_validate(params: dict[str, Any]) -> list[str]:
    """이전 ``validate_config``의 해석을 글자대로 옮긴 참조."""
    errors: list[str] = []
    if "allowed_hours" in params:
        v = params["allowed_hours"]
        if isinstance(v, str) and "-" in v:
            parts = v.split("-")
            if len(parts) == 2:
                for part in parts:
                    try:
                        time.fromisoformat(part.strip())
                    except (TypeError, ValueError):
                        errors.append("allowed_hours must be 'HH:MM-HH:MM' format")
                        break
        elif isinstance(v, str) and v:
            errors.append("allowed_hours must be 'HH:MM-HH:MM' format")
    return errors


def _reference_strings(config: dict[str, Any]) -> tuple[str, str]:
    """이전 ``evaluate``가 기본값 계좌에서 고르던 두 문자열(글자대로)."""
    _default_start, _default_end = "09:00", "15:30"
    allowed_hours_cfg = config.get("allowed_hours", "")
    if allowed_hours_cfg:
        parts = allowed_hours_cfg.split("-")
        start_str = parts[0].strip() if len(parts) == 2 else _default_start
        end_str = parts[1].strip() if len(parts) == 2 else _default_end
    else:
        start_str = _default_start
        end_str = _default_end
    return start_str, end_str


def _reference_uses_config_times(value: str) -> tuple[time, time] | None:
    """이전 코드가 예외 없이 설정의 두 시각을 그대로 쓰던 값이면 그 구간."""
    config = {"allowed_hours": value}
    if _reference_validate(config) or not value:
        return None
    if len(value.split("-")) != 2:
        return None
    start_str, end_str = _reference_strings(config)
    start, end = time.fromisoformat(start_str), time.fromisoformat(end_str)
    if start.tzinfo is not None or end.tzinfo is not None or start > end:
        return None
    return start, end


def _probes(start: time, end: time) -> list[time]:
    """경계와 그 바로 바깥, 하루의 양 끝의 시각."""
    day = datetime(2000, 1, 1)
    step = timedelta(microseconds=1)
    probes = [start, end, time(0, 0), time(23, 59, 59, 999999), time(12, 0)]
    if start != time(0, 0):
        probes.append((datetime.combine(day, start) - step).time())
    if end != time(23, 59, 59, 999999):
        probes.append((datetime.combine(day, end) + step).time())
    return probes


def _judge(rule: TradingHoursRule, now: time) -> RuleResult:
    context = RuleContext(account_id="acc-3590", metadata={"current_time": now})
    return rule.evaluate(context).result


@given(_ALLOWED_HOURS)
def test_previously_working_values_keep_the_same_window(value: Any) -> None:
    """이전 코드가 설정의 두 시각을 쓰던 값과 빈 문자열은 같은 구간·판정이다."""
    if isinstance(value, str) and value == "":
        window: tuple[time, time] | None = (time(9, 0), time(15, 30))
    elif isinstance(value, str):
        window = _reference_uses_config_times(value)
    else:
        window = None
    if window is None:
        return
    config = {"type": "trading_hours", "allowed_hours": value}
    assert TradingHoursRule.config_errors(config) == []
    rule = TradingHoursRule("trading_hours", config)
    start, end = window
    for now in _probes(start, end):
        expected = RuleResult.PASS if start <= now <= end else RuleResult.REJECT
        assert _judge(rule, now) == expected


@given(_ALLOWED_HOURS, st.one_of(st.none(), _TIMEZONE))
def test_accepted_config_constructs_and_evaluates(value: Any, zone: Any) -> None:
    """검사가 빈 설정은 생성·평가가 예외 없이 끝나고, 아니면 생성이 거부된다."""
    config: dict[str, Any] = {"type": "trading_hours", "allowed_hours": value}
    if zone is not None:
        config["timezone"] = zone
    if TradingHoursRule.config_errors(config):
        try:
            TradingHoursRule("trading_hours", config)
        except RuleConfigError:
            return
        raise AssertionError("rejected config was constructed")
    rule = TradingHoursRule("trading_hours", config)
    if value == "":
        start, end = time(9, 0), time(15, 30)
    else:
        first, second = value.split("-")
        start = time.fromisoformat(first.strip())
        end = time.fromisoformat(second.strip())
    assert start.tzinfo is None and end.tzinfo is None and start <= end
    for now in _probes(start, end):
        expected = RuleResult.PASS if start <= now <= end else RuleResult.REJECT
        assert _judge(rule, now) == expected


class _FixedClock:
    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self, tz: tzinfo | None) -> datetime:
        return self._at.astimezone(tz or UTC)

    def monotonic(self) -> float:
        return 1000.0


@given(
    _ALLOWED_HOURS,
    st.sampled_from(["Asia/Seoul", "America/New_York", "UTC", "Pacific/Kiritimati"]),
    st.datetimes(
        min_value=datetime(2000, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.just(UTC),
    ),
)
def test_config_timezone_decides_the_clock_reading(
    value: Any, zone: str, at: datetime
) -> None:
    """계좌 시간대가 비면 현재 시각을 설정의 ``timezone``으로 읽어 구간과 견준다."""
    config = {"type": "trading_hours", "allowed_hours": value, "timezone": zone}
    if TradingHoursRule.config_errors(config):
        return
    rule = TradingHoursRule("trading_hours", config)
    if value == "":
        start, end = time(9, 0), time(15, 30)
    else:
        first, second = value.split("-")
        start = time.fromisoformat(first.strip())
        end = time.fromisoformat(second.strip())
    now = at.astimezone(ZoneInfo(zone)).time()
    expected = RuleResult.PASS if start <= now <= end else RuleResult.REJECT

    with clock.use_clock(_FixedClock(at)):
        result = rule.evaluate(RuleContext(account_id="acc-3590", timezone=""))

    assert result.result == expected
    assert "reject_code" not in result.metadata
