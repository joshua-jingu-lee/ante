"""Bot 설정 및 상태 정의."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from ante.account.scoping import require_account_id
from ante.bot.exceptions import InvalidBotIdError
from ante.core.bot_interval import MAX_INTERVAL_SECONDS as MAX_INTERVAL_SECONDS
from ante.core.bot_interval import MIN_INTERVAL_SECONDS as MIN_INTERVAL_SECONDS
from ante.core.bot_interval import IntervalSeconds as IntervalSeconds
from ante.core.bot_interval import validate_interval as validate_interval


class BotStatus(StrEnum):
    """봇 상태."""

    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"
    DELETED = "deleted"


BOT_STATUS_TRANSITIONS: dict[BotStatus, set[BotStatus]] = {
    BotStatus.CREATED: {BotStatus.RUNNING, BotStatus.DELETED},
    BotStatus.RUNNING: {
        BotStatus.RUNNING,
        BotStatus.STOPPING,
        BotStatus.STOPPED,
        BotStatus.ERROR,
        BotStatus.DELETED,
    },
    BotStatus.STOPPING: {
        BotStatus.STOPPED,
        BotStatus.ERROR,
        BotStatus.DELETED,
    },
    BotStatus.STOPPED: {
        BotStatus.RUNNING,
        BotStatus.STOPPED,
        BotStatus.ERROR,
        BotStatus.DELETED,
    },
    BotStatus.ERROR: {
        BotStatus.RUNNING,
        BotStatus.STOPPING,
        BotStatus.STOPPED,
        BotStatus.ERROR,
        BotStatus.DELETED,
    },
    BotStatus.DELETED: {
        BotStatus.STOPPED,
        BotStatus.ERROR,
        BotStatus.DELETED,
    },
}

BOT_ID_PATTERN: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9_\-]{3,30}$")


def validate_new_bot_id(bot_id: str, *, context: str) -> str:
    """새 봇 ID가 ``BOT_ID_PATTERN`` 을 어기면 :class:`InvalidBotIdError`.

    봇을 새로 만드는 진입점만 부른다. 이미 저장된 봇(복원·수정)은 지나지 않는다.
    """
    if not BOT_ID_PATTERN.fullmatch(bot_id):
        raise InvalidBotIdError(
            f"({context}) bot_id 형식이 올바르지 않습니다: {bot_id!r}. "
            "영문, 숫자, 밑줄, 하이픈만 허용하며 3~30자여야 합니다."
        )
    return bot_id


MIN_MAX_RESTART_ATTEMPTS = 1
MAX_MAX_RESTART_ATTEMPTS = 10
MIN_RESTART_COOLDOWN_SECONDS = 10
MAX_RESTART_COOLDOWN_SECONDS = 600
MIN_STEP_TIMEOUT_SECONDS = 5
MAX_STEP_TIMEOUT_SECONDS = 120
MIN_MAX_SIGNALS_PER_STEP = 1
MAX_MAX_SIGNALS_PER_STEP = 200


@dataclass
class BotConfig:
    """봇 설정.

    ``account_id`` 는 봇 생성 진입점에서 검증된다. fallback (`""`, ``None``,
    ``"default"``) 또는 형식 위반 값은 거부된다.
    """

    bot_id: str
    """봇의 고유 ID. 새로 만들 때만 `BOT_ID_PATTERN`(영문·숫자·밑줄·하이픈,
    3자 이상 30자 이하)으로 검사한다."""
    strategy_id: str
    """전략 레지스트리에 등록된 전략의 ID. 봇을 되살리거나 전략을 바꿀 때
    레지스트리에서 찾아 로드하고, 없으면 거부한다."""
    name: str = ""
    account_id: str = ""
    """소속 계좌 ID. `""`·`"default"`·형식 위반은 만들 때 거부되므로 사실상
    필수다. 생성 후 바꿀 수 없다(`update_bot`이 거부한다)."""
    interval_seconds: int = 60
    """`on_step()` 호출 주기(초). 스텝이 끝난 뒤 이만큼 쉬고 다음 스텝을 부른다."""
    auto_restart: bool = True
    """봇 에러(`BotErrorEvent`) 뒤 자동으로 다시 시작하는가. 다시 시작은
    `restart_cooldown_seconds`초 뒤에, `max_restart_attempts`회까지 한다."""
    max_restart_attempts: int = 3
    restart_cooldown_seconds: int = 60
    """자동 재시작 전에 기다리는 시간(초)."""
    step_timeout_seconds: int = 30
    """`on_step()` 한 번의 시간 제한(초). 넘으면 경고 로그를 남기고 연속 실패로
    세며, 연속 실패가 한도에 이르면 봇이 ERROR가 된다."""
    max_signals_per_step: int = 50
    """한 스텝에서 허용하는 최대 시그널 수. 초과하면 그 스텝의 시그널을 모두
    거부한다."""

    def __post_init__(self) -> None:
        self.account_id = require_account_id(self.account_id, context="BotConfig")
        validate_interval(self.interval_seconds)
        validate_runtime_controls(
            max_restart_attempts=self.max_restart_attempts,
            restart_cooldown_seconds=self.restart_cooldown_seconds,
            step_timeout_seconds=self.step_timeout_seconds,
            max_signals_per_step=self.max_signals_per_step,
        )


def validate_runtime_controls(
    *,
    max_restart_attempts: int,
    restart_cooldown_seconds: int,
    step_timeout_seconds: int,
    max_signals_per_step: int,
) -> None:
    """Runtime control 4개 필드 범위 검증. 범위 밖이면 ``ValueError``."""
    if (
        max_restart_attempts < MIN_MAX_RESTART_ATTEMPTS
        or max_restart_attempts > MAX_MAX_RESTART_ATTEMPTS
    ):
        raise ValueError(
            f"max_restart_attempts는 {MIN_MAX_RESTART_ATTEMPTS} 이상 "
            f"{MAX_MAX_RESTART_ATTEMPTS} 이하여야 합니다. "
            f"(입력값: {max_restart_attempts})"
        )
    if (
        restart_cooldown_seconds < MIN_RESTART_COOLDOWN_SECONDS
        or restart_cooldown_seconds > MAX_RESTART_COOLDOWN_SECONDS
    ):
        raise ValueError(
            f"restart_cooldown_seconds는 {MIN_RESTART_COOLDOWN_SECONDS}초 이상 "
            f"{MAX_RESTART_COOLDOWN_SECONDS}초 이하여야 합니다. "
            f"(입력값: {restart_cooldown_seconds}초)"
        )
    if (
        step_timeout_seconds < MIN_STEP_TIMEOUT_SECONDS
        or step_timeout_seconds > MAX_STEP_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"step_timeout_seconds는 {MIN_STEP_TIMEOUT_SECONDS}초 이상 "
            f"{MAX_STEP_TIMEOUT_SECONDS}초 이하여야 합니다. "
            f"(입력값: {step_timeout_seconds}초)"
        )
    if (
        max_signals_per_step < MIN_MAX_SIGNALS_PER_STEP
        or max_signals_per_step > MAX_MAX_SIGNALS_PER_STEP
    ):
        raise ValueError(
            f"max_signals_per_step는 {MIN_MAX_SIGNALS_PER_STEP} 이상 "
            f"{MAX_MAX_SIGNALS_PER_STEP} 이하여야 합니다. "
            f"(입력값: {max_signals_per_step})"
        )
