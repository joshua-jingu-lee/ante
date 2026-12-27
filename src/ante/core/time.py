"""UTC ISO 8601 직렬화 / 압축 날짜 변환 / 계좌의 하루 helper."""

from __future__ import annotations

import functools
import logging
import re
import struct
import zoneinfo
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ante.core import clock

logger = logging.getLogger(__name__)


def format_utc(dt: datetime) -> str:
    """UTC ``datetime``을 ISO 8601 + ``Z`` suffix 문자열로 직렬화한다.

    Args:
        dt: tzinfo가 UTC인 ``datetime``. naive 또는 다른 timezone은 reject한다.

    Raises:
        ValueError: ``dt``가 naive이거나 UTC가 아닌 경우.
    """
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) != UTC.utcoffset(dt):
        msg = (
            "format_utc는 UTC tzinfo가 명시된 datetime만 받는다. "
            f"got tzinfo={dt.tzinfo!r}"
        )
        raise ValueError(msg)
    return dt.isoformat().replace("+00:00", "Z")


class InvalidIsoDateError(ValueError):
    """ISO ``YYYY-MM-DD`` 형식/캘린더 위반.

    ``code`` class attribute 로 안정 코드를 보유한다. IPC server 의
    ``ipc_error_payload`` 와 CLI 진입점 훅이 이 값을 그대로 surface 하므로,
    invalid 날짜가 ``EXECUTION_ERROR`` 로 접히지 않는다.
    코드 값은 SSOT(``InvalidAccountIdError.code``)와 동일한
    ``VALIDATION_ERROR`` 를 재사용하며 신규 코드를 도입하지 않는다.
    """

    code = "VALIDATION_ERROR"


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def iso_to_kis_date(value: str | None) -> str | None:
    """공개 표면 ISO ``YYYY-MM-DD`` → broker 경계 압축 ``YYYYMMDD``.

    Raises:
        InvalidIsoDateError: regex mismatch 또는 존재하지 않는 캘린더 날짜.
            이미 ``YYYYMMDD`` 인 값(``"20260701"``)도 거부한다 — 공개 표면의
            날짜 어휘는 ISO 단일이며, 압축형 우회 입력을 통과시키면 표면
            어휘가 조용히 이중화된다.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        msg = f"{value!r}은(는) YYYY-MM-DD 형식이어야 합니다 (zero-padded)."
        raise InvalidIsoDateError(msg)
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        msg = f"{value!r}은(는) 유효한 달력 날짜가 아닙니다."
        raise InvalidIsoDateError(msg) from exc
    return value.replace("-", "")


_KST = timezone(timedelta(hours=9), "KST")


@functools.cache
def _warn_unreadable_zone(name: str) -> None:
    """시간대의 자료를 읽지 못했다는 경고를 이름마다 프로세스에서 한 번만 낸다."""
    logger.warning("시간대의 자료를 읽지 못해 한국 시각으로 센다: timezone=%r", name)


class UnreadableTimezoneError(Exception):
    """시간대의 자료를 읽지 못함."""

    code = "ACCOUNT_TIMEZONE_UNREADABLE"


_UNREADABLE = (
    LookupError,
    ValueError,
    TypeError,
    ArithmeticError,
    AssertionError,
    OSError,
    MemoryError,
    struct.error,
)

_zones: dict[str, ZoneInfo] = {}


def read_zone(name: str) -> ZoneInfo:
    """이름의 시간대. 읽은 것은 기억하고, 어떤 까닭이든 읽지 못하면 예외다."""
    if name not in _zones:
        try:
            _zones[name] = ZoneInfo(name)
        except _UNREADABLE as exc:
            raise UnreadableTimezoneError(
                f"시간대의 자료를 읽지 못했습니다: {name!r}"
            ) from exc
    return _zones[name]


def zone_data_is_broken(name: str) -> bool:
    """읽지 못한 까닭이 이름이 아니라 이 호스트의 자료인지. 로그의 글만 정한다.

    예외를 올리지 않는다. 볼 수 없는 자리나 이름이 될 수 없는 글이면 거짓이다.
    """
    try:
        read_zone("UTC")
    except UnreadableTimezoneError:
        return True
    try:
        if not name or ".." in name.split("/"):
            return False
        return any(Path(root, name).is_file() for root in zoneinfo.TZPATH)
    except (OSError, ValueError, TypeError):
        return False


def market_zone(name: str) -> tzinfo:
    """실제 시장의 시간대. 읽지 못하면 예외고, 한국만 고정된 시각으로 답한다."""
    try:
        return read_zone(name)
    except UnreadableTimezoneError:
        if name != "Asia/Seoul":
            raise
        _warn_unreadable_zone(name)
        return _KST


def account_zone(name: str) -> tzinfo:
    """이름이 이르는 시간대. IANA 이름이 아니면 한국 시각이다.

    그 시간대의 자료를 읽지 못해도 한국 시각이다. 이름을 찾지 못했거나 값의 오류인
    때의 경고는 계좌를 읽는 쪽이 내고, 그 밖의 때에만 여기서 남긴다.
    """
    try:
        return read_zone(name)
    except UnreadableTimezoneError as exc:
        if not isinstance(exc.__cause__, (ZoneInfoNotFoundError, ValueError)):
            _warn_unreadable_zone(name)
        return _KST


def local_date(moment: datetime, zone: tzinfo) -> date:
    """``moment`` 의 ``zone`` 의 달력 날짜. 시간대가 없는 시각이면 ``ValueError``."""
    if moment.utcoffset() is None:
        raise ValueError(f"local_date needs an aware datetime. got {moment!r}")
    return moment.astimezone(zone).date()


def stored_date(moment: datetime, zone: tzinfo) -> date:
    """저장된 시각의 ``zone`` 의 달력 날짜. 시간대 없는 시각은 UTC로 본다."""
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return local_date(aware, zone)


def business_date(moment: datetime, zone: tzinfo) -> str:
    """``local_date`` 를 ``YYYYMMDD`` 로 적은 날짜. 주문의 제출일과 폴의 오늘이다."""
    return local_date(moment, zone).strftime("%Y%m%d")


def day_bounds(day: date, zone: tzinfo) -> tuple[datetime, datetime]:
    """``day`` 의 시작(포함)과 끝(제외) — 그 날과 다음 날의 ``zone`` 의 자정.

    하루는 23시간이나 25시간일 수 있다. 길이는 UTC 로 바꾼 뒤에 셈한다.
    """
    start, end = (
        datetime.combine(d, time(), tzinfo=zone) for d in (day, day + timedelta(days=1))
    )
    return start, end


def day_first(day: date, zone: tzinfo) -> datetime:
    """``day`` 의 첫 순간(포함)의 UTC 시각. 다음 날을 만들지 않는다."""
    return datetime.combine(day, time(), tzinfo=zone).astimezone(UTC)


def day_last(day: date, zone: tzinfo) -> datetime:
    """``day`` 의 마지막 순간(포함)의 UTC 시각 — 다음 날의 첫 순간의 1마이크로초 앞.

    다음 날이 없는 ``9999-12-31`` 이면 표현할 수 있는 가장 늦은 시각이다.
    """
    if day == date.max:
        return datetime.max.replace(tzinfo=UTC)
    return day_first(day + timedelta(days=1), zone) - timedelta(microseconds=1)


def default_order_history_range(today: date) -> tuple[date, date]:
    """주문 이력의 기본 구간 ``(오늘 - 7일, 오늘)``. 오늘은 부르는 쪽이 정한다."""
    return today - timedelta(days=7), today


def business_date_kst(when: datetime | None = None) -> str:
    """KST 기준 달력 날짜 ``YYYYMMDD`` (KIS ord_dt 매칭용).

    주말·휴일을 거르지 않는 KST 달력 날짜다.
    """
    moment = when or clock.now(UTC)
    return moment.astimezone(_KST).strftime("%Y%m%d")


def duration_text(duration: timedelta) -> str:
    """걸린 시간을 큰 단위부터 둘까지 적는다(0인 둘째 단위는 뺀다)."""
    rest = int(duration.total_seconds())
    if rest < 1:
        return "1초 미만"
    counts = []
    for unit, size in (("일", 86400), ("시간", 3600), ("분", 60), ("초", 1)):
        count, rest = divmod(rest, size)
        counts.append((count, unit))
    first = next(i for i, (count, _) in enumerate(counts) if count)
    return " ".join(f"{n}{unit}" for n, unit in counts[first : first + 2] if n)


def kst_clock_texts(start: datetime, end: datetime) -> tuple[str, str]:
    """두 시각의 한국 시간 표기. 날짜가 같으면 시각만, 다르면 월-일을 붙인다."""
    first, last = start.astimezone(_KST), end.astimezone(_KST)
    form = "%H:%M:%S" if first.date() == last.date() else "%m-%d %H:%M:%S"
    return first.strftime(form), last.strftime(form)


__all__ = [
    "InvalidIsoDateError",
    "UnreadableTimezoneError",
    "account_zone",
    "business_date",
    "business_date_kst",
    "day_bounds",
    "day_first",
    "day_last",
    "default_order_history_range",
    "duration_text",
    "format_utc",
    "iso_to_kis_date",
    "kst_clock_texts",
    "local_date",
    "market_zone",
    "read_zone",
    "stored_date",
    "zone_data_is_broken",
]
