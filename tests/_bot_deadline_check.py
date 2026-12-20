"""봇이 종료의 상한이나 단계의 기한에 닿은 칸을 실패로 만드는 플러그인 (#3694).

칸이 도는 동안(준비, 본문, 정리) ``ante.bot`` 의 로거가 낸 경고 가운데 ``PHRASES`` 의
문구를 모아, 칸이 끝날 때 그 칸의 정리 단계의 오류로 만든다. 그 사실을 일부러 시험하는
칸은 ``@pytest.mark.deadline_fact(종류, 까닭)`` 을 달고, 그 종류의 문구만 허락받는다
(종류: ``cap`` 은 종료의 상한, ``step`` 은 단계의 기한). 두 종류를 다 시험하는 칸은
표지를 둘 단다. 본문이 이미 실패한 칸은 그 실패와 정리의 오류로 두 번 보고된다.

칸의 본문이 끝난 때와 칸이 끝날 때 ``ante.bot`` 과 그 아래의 로거가 경고를 내보낼 수
있는지도 본다 — 유효 수준이 WARNING보다 높거나, 전파가 꺼졌거나, 로거나
``logging.disable`` 로 꺼졌으면 검사가 볼 수 없게 된 것이라 그 칸도 오류다(표지와 무관).

같은 프로세스의 안쪽 실행(pytester)이 이 모듈을 실으면 그 동안의 경고는 안쪽의 칸이
받는다(바깥의 칸에 세지 않는다).

루트 conftest가 이 파일을 경로로 읽어 ``ante_deadline_check``로 등록한다
(``-p no:ante_deadline_check``로 끈다). 하위 프로세스는
``-p tests._bot_deadline_check``로 싣는다.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest

CAP = "cap"
STEP = "step"
KINDS = {CAP: "종료의 상한", STEP: "단계의 기한"}
MARKER = "deadline_fact"
LOGGER = "ante.bot"
PHRASES: dict[str, str] = {
    "봇 종료 — 상한 %s초 안에 끝나지 않은 태스크 %d개: %s": CAP,
    "봇 종료 — 상한 안에 가라앉지 않은 봇이 있다": CAP,
    "봇 종료 — 상한 안에 끝나지 않은 정리를 두고 돌아간다": CAP,
    "봇 정리 단계 버림: %s %s": STEP,
    "봇 편집 버림: %s": STEP,
    "봇 편집이 기한을 넘김: %s": STEP,
    "봇 스탑 주문 만료가 기한을 넘김: %s": STEP,
    "봇 닫힌 채 멈춤의 %s가 기한을 넘김: %s": STEP,
}
_HANDLER_FLAG = "ante_deadline_check"
_BLIND = pytest.StashKey[list[str]]()


class _Collector(logging.Handler):
    """``PHRASES`` 의 경고를 가장 안쪽에서 도는 칸의 목록(``stack`` 의 끝)에 넣는다."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.stack: list[list[logging.LogRecord]] = []
        setattr(self, _HANDLER_FLAG, True)

    def emit(self, record: logging.LogRecord) -> None:
        if self.stack and isinstance(record.msg, str) and record.msg in PHRASES:
            self.stack[-1].append(record)


def _collector() -> Any:
    """``ante.bot`` 로거에 달린 모으개. 프로세스에 하나이고 없으면 단다.

    이 모듈이 경로와 이름으로 두 번 실려도(안쪽 실행) 같은 모으개를 쓴다.
    """
    logger = logging.getLogger(LOGGER)
    for handler in logger.handlers:
        if getattr(handler, _HANDLER_FLAG, False):
            return handler
    handler = _Collector()
    logger.addHandler(handler)
    return handler


def allowed_kinds(item: pytest.Item) -> set[str]:
    """칸의 표지가 허락한 종류. 표지의 인자가 (알려진 종류, 까닭)이 아니면 실패다."""
    kinds: set[str] = set()
    for mark in item.iter_markers(MARKER):
        args = mark.args
        if (
            len(args) != 2
            or mark.kwargs
            or args[0] not in KINDS
            or not isinstance(args[1], str)
            or not args[1].strip()
        ):
            pytest.fail(
                f"@pytest.mark.{MARKER}는 종류({', '.join(KINDS)})와 까닭을 받는다: "
                f"{mark.args!r} {mark.kwargs!r}",
                pytrace=False,
            )
        kinds.add(args[0])
    return kinds


def blind_loggers() -> list[str]:
    """``ante.bot`` 과 그 아래의 로거 가운데 경고가 모으개에 닿지 못하게 된 것."""
    blind: list[str] = []
    if logging.root.manager.disable >= logging.WARNING:
        blind.append("logging.disable")
    names = [LOGGER] + sorted(
        name
        for name, logger in logging.root.manager.loggerDict.items()
        if name.startswith(LOGGER + ".") and isinstance(logger, logging.Logger)
    )
    for name in names:
        logger = logging.getLogger(name)
        if logger.disabled:
            blind.append(f"{name}: 꺼짐")
        elif logger.getEffectiveLevel() > logging.WARNING:
            level = logging.getLevelName(logger.getEffectiveLevel())
            blind.append(f"{name}: 수준 {level}")
        if name != LOGGER and not logger.propagate:
            blind.append(f"{name}: 전파 꺼짐")
    return blind


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Any:
    try:
        return (yield)
    finally:
        blind = blind_loggers()
        if blind:
            item.stash[_BLIND] = blind


def _describe(records: list[logging.LogRecord]) -> str:
    lines = []
    for record in records:
        kind = PHRASES[str(record.msg)]
        lines.append(f"  [{kind} — {KINDS[kind]}] {record.name}: {record.getMessage()}")
    return "\n".join(lines)


@pytest.fixture(autouse=True)
def _ante_bot_deadline_check(request: pytest.FixtureRequest) -> Iterator[None]:
    allowed = allowed_kinds(request.node)
    collector = _collector()
    records: list[logging.LogRecord] = []
    collector.stack.append(records)
    try:
        yield
    finally:
        collector.stack[:] = [r for r in collector.stack if r is not records]
    blind = list(dict.fromkeys([*request.node.stash.get(_BLIND, []), *blind_loggers()]))
    if blind:
        pytest.fail(
            "봇의 로거가 경고를 내보낼 수 없게 되어 검사가 볼 수 없게 됐다 (#3694): "
            + ", ".join(blind),
            pytrace=False,
        )
    hits = [r for r in records if PHRASES[str(r.msg)] not in allowed]
    if hits:
        pytest.fail(
            "봇이 종료의 상한이나 단계의 기한에 닿았다 (#3694). 틀이나 칸이 닫기를 "
            "기다리게 고치거나, 그 사실을 시험하는 칸이면 "
            f"@pytest.mark.{MARKER}(종류, 까닭)을 단다:\n{_describe(hits)}",
            pytrace=False,
        )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"{MARKER}(kind, reason): 칸이 일부러 시험하는 봇의 종료의 상한(cap)이나 "
        "단계의 기한(step)의 경고를 허락한다 (#3694).",
    )
