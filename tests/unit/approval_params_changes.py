"""#3575가 바꾸는 칸 — 칸의 이름(유형, 꼴의 번호, 길)에서만 계산한다.

봇 유형 다섯의 칸 가운데 전결 평가기의 길이 아니고 ``bot_id``(배정·교체는
``strategy_id``도)의 값이 하나라도 있고 null이 아니며 문자열이 아닌 칸만 고른다.
없음·null·빈 문자열의 칸은 고르지 않는다. 구현의 판정 함수를 부르지 않는다.
"""

from __future__ import annotations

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
