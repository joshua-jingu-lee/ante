"""#3575와 #3579가 바꾸는 칸 — 칸의 이름(유형, 꼴의 번호, 길)에서만 계산한다.

#3575: 봇 유형 다섯의 칸 가운데 전결 평가기의 길이 아니고 ``bot_id``(배정·교체는
``strategy_id``도)의 값이 하나라도 있고 null이 아니며 문자열이 아닌 칸. #3579: 계좌를
받는 세 유형의 칸 가운데 먼저 보는 계좌(설정 속의 null이 아닌 계좌, 아니면 최상위)가
null이 아니고 문자열이 아니며 길이 ``ACCOUNT_PATHS``에 있는 칸, 그리고 전략의 채택과
폐기의 칸 가운데 ``strategy_id``가 형식 밖이고 길이 ``STRATEGY_ID_PATHS``에 있거나
``report_id``가 형식 밖이고 길이 ``REPORT_ID_PATHS``에 있는 칸. 없음·null·빈 문자열의
칸은 고르지 않는다. #3593: 봇 생성의 칸 가운데 설정의 텍스트 키가 형식 밖이고 길이
``BOT_CREATE_TEXT_PATHS``에 있는 칸, 그리고 설정의 계좌만 형식 밖이고 길이
``BOT_CREATE_ACCOUNT_PATHS``에 있는 칸. #3658: 봇 정지의 칸 가운데 길이
``STOP_REASON_PATHS``에 있고 ``bot_id``가 있으며 형식 밖이 아닌 칸(정지의 호출이 사유를
싣는다). #3654: 봇 재개의 칸 가운데 사전 검증의 길이고 ``bot_id`` 가 쉬지 않는 가짜
봇(``RESUME_UNRESTED_BOTS``)인 칸(재개의 사전 검증이 봇이 있는지만 본다). #3690:
예산 변경의 칸 가운데 봇의 확인에 닿는 칸(``budget_target_changed``). 구현의
판정 함수를 부르지 않는다.
"""

from __future__ import annotations

import math
import re
from typing import Any

from tests.unit import approval_params_matrix as matrix

BOT_KEYS: dict[str, tuple[str, ...]] = {
    "bot_stop": ("bot_id",),
    "bot_resume": ("bot_id",),
    "bot_delete": ("bot_id",),
    "bot_assign_strategy": ("bot_id", "strategy_id"),
    "bot_change_strategy": ("bot_id", "strategy_id"),
}
CHANGED_PATHS = frozenset({"submit", "reopen", "approve", "exec"})
REASON = "봇 유형의 형식 밖 요청은 모델로 거부/실행 실패(#3575)"


def split(name: str) -> tuple[str, int, str]:
    """칸 이름 ``{유형}-{번호}-{길}-{on|off}``의 (유형, 번호, 길)."""
    head, index, path, _ = name.rsplit("-", 3)
    return head, int(index), path


def _off_format(params: Any, keys: tuple[str, ...]) -> bool:
    return any(
        key in params and params[key] is not None and not isinstance(params[key], str)
        for key in keys
    )


def changed(name: str) -> bool:
    """칸이 이 조각으로 바뀌는 칸인가."""
    approval_type, index, path = split(name)
    keys = BOT_KEYS.get(approval_type)
    if keys is None or path not in CHANGED_PATHS:
        return False
    return _off_format(matrix.SHAPES[approval_type][index], keys)


def changed_cells() -> list[str]:
    """생성기의 표에서 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if changed(c.name))


ACCOUNT_PATHS: dict[str, frozenset[str]] = {
    "budget_change": frozenset(
        {"submit-off", "submit-on", "reopen-off", "approve-off", "exec-off"}
    ),
    "rule_change": frozenset(
        {"submit-off", "submit-on", "reopen-off", "approve-off", "exec-off"}
    ),
    "bot_create": frozenset({"submit-off", "submit-on", "reopen-off", "evaluate-on"}),
}
ACCOUNT_REASON = "계좌가 문자열이 아닌 요청은 계좌의 형식 오류로 분류(#3579)"


def _first_account(params: Any) -> Any:
    config = params.get("config")
    if isinstance(config, dict) and config.get("account_id") is not None:
        return config["account_id"]
    return params.get("account_id")


def account_changed(name: str) -> bool:
    """칸이 #3579의 첫 PR(계좌의 한 입구)로 바뀌는 칸인가."""
    head, index, path, suffix = name.rsplit("-", 3)
    paths = ACCOUNT_PATHS.get(head)
    if paths is None or f"{path}-{suffix}" not in paths:
        return False
    account = _first_account(matrix.SHAPES[head][int(index)])
    return account is not None and not isinstance(account, str)


def account_changed_cells() -> list[str]:
    """생성기의 표에서 계좌의 한 입구로 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if account_changed(c.name))


STRATEGY_TYPES = ("strategy_adopt", "strategy_retire")
STRATEGY_ID_PATHS = frozenset(
    {"submit-off", "submit-on", "reopen-off", "approve-off", "exec-off"}
)
REPORT_ID_PATHS = frozenset({"submit-off", "submit-on", "reopen-off"})
STRATEGY_REASON = "전략의 채택과 폐기의 형식 밖 요청은 모델로 거부/실행 실패(#3579)"


def strategy_changed(name: str) -> bool:
    """칸이 #3579의 둘째 PR(전략의 채택과 폐기의 모델)로 바뀌는 칸인가."""
    head, index, path, suffix = name.rsplit("-", 3)
    if head not in STRATEGY_TYPES:
        return False
    shape = matrix.SHAPES[head][int(index)]
    cell_path = f"{path}-{suffix}"
    return (
        cell_path in STRATEGY_ID_PATHS and _off_format(shape, ("strategy_id",))
    ) or (cell_path in REPORT_ID_PATHS and _off_format(shape, ("report_id",)))


def strategy_changed_cells() -> list[str]:
    """생성기의 표에서 전략의 채택과 폐기의 모델로 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if strategy_changed(c.name))


BOT_CREATE_TEXT_KEYS = ("bot_id", "strategy_id", "name")
BOT_CREATE_TEXT_PATHS = frozenset(
    {"submit-off", "submit-on", "reopen-off", "approve-off", "exec-off"}
)
BOT_CREATE_ACCOUNT_PATHS = frozenset({"approve-off", "exec-off"})
BOT_CREATE_REASON = "봇 생성의 형식 밖 설정은 모델로 거부/실행 실패(#3593)"
_NEW_BOT_ID = re.compile(r"^[a-zA-Z0-9_\-]{3,30}$")


def _bot_create_config(name: str) -> Any:
    head, index, _, _ = name.rsplit("-", 3)
    return matrix.SHAPES[head][int(index)].get("config")


def bot_create_text_off(name: str) -> bool:
    """봇 생성의 칸의 설정이 객체이고 텍스트 키 하나가 null이 아니고 문자열이 아닌가."""
    config = _bot_create_config(name)
    return isinstance(config, dict) and _off_format(config, BOT_CREATE_TEXT_KEYS)


def bot_create_changed(name: str) -> bool:
    """칸이 #3593(봇 생성의 결재의 설정의 모델)으로 바뀌는 칸인가."""
    head, _, path, suffix = name.rsplit("-", 3)
    if head != "bot_create":
        return False
    cell_path = f"{path}-{suffix}"
    if bot_create_text_off(name):
        return cell_path in BOT_CREATE_TEXT_PATHS
    config = _bot_create_config(name)
    if not isinstance(config, dict) or cell_path not in BOT_CREATE_ACCOUNT_PATHS:
        return False
    bot_id = config.get("bot_id")
    return (
        _off_format(config, ("account_id",))
        and isinstance(bot_id, str)
        and _NEW_BOT_ID.fullmatch(bot_id) is not None
        and bool(config.get("strategy_id"))
    )


def bot_create_changed_cells() -> list[str]:
    """생성기의 표에서 봇 생성의 모델로 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if bot_create_changed(c.name))


STOP_REASON_PATHS = frozenset({"submit-on", "approve-off", "exec-off"})
STOP_REASON = "결재의 봇 정지가 사유 approval을 넘긴다(#3658)"


def stop_reason_changed(name: str) -> bool:
    """칸이 #3658(결재의 봇 정지의 사유)로 바뀌는 칸인가.

    봇 정지의 칸 가운데 실행에 닿는 길이고 ``bot_id`` 가 있고 형식 밖이 아닌 칸.
    """
    head, index, path, suffix = name.rsplit("-", 3)
    if head != "bot_stop" or f"{path}-{suffix}" not in STOP_REASON_PATHS:
        return False
    shape = matrix.SHAPES[head][int(index)]
    return "bot_id" in shape and not _off_format(shape, ("bot_id",))


def stop_reason_changed_cells() -> list[str]:
    """생성기의 표에서 결재의 봇 정지의 사유로 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if stop_reason_changed(c.name))


RESUME_CHECK_PATHS = frozenset({"submit-off", "submit-on", "reopen-off"})
RESUME_UNRESTED_BOTS = frozenset({"b-running", "b-created", "b-stopping"})
RESUME_CHECK_REASON = "결재의 재개 사전 검증은 봇이 있는지만 본다(#3654)"


def resume_check_changed(name: str) -> bool:
    """칸이 #3654(재개의 사전 검증)로 바뀌는 칸인가.

    봇 재개의 칸 가운데 사전 검증의 길이고 ``bot_id`` 가 중지·오류 밖의 가짜 봇인 칸.
    """
    head, index, path, suffix = name.rsplit("-", 3)
    if head != "bot_resume" or f"{path}-{suffix}" not in RESUME_CHECK_PATHS:
        return False
    bot_id = matrix.SHAPES[head][int(index)].get("bot_id")
    return isinstance(bot_id, str) and bot_id in RESUME_UNRESTED_BOTS


def resume_check_changed_cells() -> list[str]:
    """생성기의 표에서 재개의 사전 검증으로 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if resume_check_changed(c.name))


BUDGET_TARGET_PATHS = frozenset(
    {"submit-off", "submit-on", "reopen-off", "approve-off", "exec-off"}
)
BUDGET_TARGET_CHECKED_PATHS = frozenset({"submit-off", "submit-on", "reopen-off"})
BUDGET_TARGET_MISSING_BOTS = frozenset({"b-new", "b-missing"})
BUDGET_TARGET_REASON = "예산 변경이 봇의 존재와 계좌와 삭제 중을 확인한다(#3690)"


def _budget_amount_ok(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number >= 0


def budget_target_changed(name: str) -> bool:
    """칸이 #3690(예산 변경의 봇의 확인)으로 바뀌는 칸인가.

    예산 변경의 칸 가운데 계좌가 가짜 Treasury의 계좌이고 ``bot_id`` 가 비어 있지
    않은 문자열이며 금액이 형식 안인 칸(사전 검증의 길은 ``current`` 도 없거나 형식
    안). 그 칸은 확인에 닿아 봇의 조회가 기록에 더해진다.
    """
    head, index, path, suffix = name.rsplit("-", 3)
    cell_path = f"{path}-{suffix}"
    if head != "budget_change" or cell_path not in BUDGET_TARGET_PATHS:
        return False
    shape = matrix.SHAPES[head][int(index)]
    bot_id = shape.get("bot_id")
    if shape.get("account_id") != "acc-a" or not isinstance(bot_id, str) or not bot_id:
        return False
    if not _budget_amount_ok(shape.get("amount")):
        return False
    if cell_path in BUDGET_TARGET_CHECKED_PATHS and "current" in shape:
        return _budget_amount_ok(shape["current"])
    return True


def budget_target_changed_cells() -> list[str]:
    """생성기의 표에서 예산 변경의 봇의 확인으로 바뀌는 칸의 이름, 이름 순."""
    return sorted(c.name for c in matrix.cells() if budget_target_changed(c.name))
