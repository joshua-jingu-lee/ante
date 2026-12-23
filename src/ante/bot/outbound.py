"""봇에서 나가는 것의 표 ``OUTBOUND`` 와 게이트웨이의 관문의 표 ``DEPARTURES``."""

from __future__ import annotations

from enum import Enum


class Kind(Enum):
    """봇에서 나가는 것의 종류."""

    NEW_ORDER = "new_order"
    FOLLOW_UP = "follow_up"
    CANCEL = "cancel"
    MODIFY = "modify"
    ON_STOP = "on_stop"
    DRAWN_CANCEL = "drawn_cancel"
    DRAWN_MODIFY = "drawn_modify"


class Phase(Enum):
    """봇의 때. ``PRIORITY`` 의 앞의 것이 이긴다."""

    BLOCKED = "blocked"
    DELETING = "deleting"
    CLOSED = "closed"
    OPEN = "open"


class Answer(Enum):
    """판정의 답: 곧바로 낸다, 대기 액션으로 둔다, 버린다."""

    SEND = "send"
    KEEP = "keep"
    DROP = "drop"


PRIORITY: tuple[Phase, ...] = (Phase.BLOCKED, Phase.DELETING, Phase.CLOSED, Phase.OPEN)
"때의 우선순위: 참인 때 가운데 앞의 것이 그 봇의 때다(열림은 나머지가 모두 거짓일 때)."

OUTBOUND: dict[tuple[Kind, Phase], Answer] = {
    (Kind.NEW_ORDER, Phase.OPEN): Answer.SEND,
    (Kind.NEW_ORDER, Phase.CLOSED): Answer.DROP,
    (Kind.NEW_ORDER, Phase.DELETING): Answer.DROP,
    (Kind.NEW_ORDER, Phase.BLOCKED): Answer.DROP,
    (Kind.FOLLOW_UP, Phase.OPEN): Answer.SEND,
    (Kind.FOLLOW_UP, Phase.CLOSED): Answer.SEND,
    (Kind.FOLLOW_UP, Phase.DELETING): Answer.DROP,
    (Kind.FOLLOW_UP, Phase.BLOCKED): Answer.DROP,
    (Kind.CANCEL, Phase.OPEN): Answer.KEEP,
    (Kind.CANCEL, Phase.CLOSED): Answer.KEEP,
    (Kind.CANCEL, Phase.DELETING): Answer.DROP,
    (Kind.CANCEL, Phase.BLOCKED): Answer.KEEP,
    (Kind.MODIFY, Phase.OPEN): Answer.KEEP,
    (Kind.MODIFY, Phase.CLOSED): Answer.DROP,
    (Kind.MODIFY, Phase.DELETING): Answer.DROP,
    (Kind.MODIFY, Phase.BLOCKED): Answer.DROP,
    (Kind.ON_STOP, Phase.OPEN): Answer.DROP,
    (Kind.ON_STOP, Phase.CLOSED): Answer.DROP,
    (Kind.ON_STOP, Phase.DELETING): Answer.DROP,
    (Kind.ON_STOP, Phase.BLOCKED): Answer.DROP,
    (Kind.DRAWN_CANCEL, Phase.OPEN): Answer.SEND,
    (Kind.DRAWN_CANCEL, Phase.CLOSED): Answer.SEND,
    (Kind.DRAWN_CANCEL, Phase.DELETING): Answer.SEND,
    (Kind.DRAWN_CANCEL, Phase.BLOCKED): Answer.SEND,
    (Kind.DRAWN_MODIFY, Phase.OPEN): Answer.SEND,
    (Kind.DRAWN_MODIFY, Phase.CLOSED): Answer.DROP,
    (Kind.DRAWN_MODIFY, Phase.DELETING): Answer.DROP,
    (Kind.DRAWN_MODIFY, Phase.BLOCKED): Answer.DROP,
}
"나가는 것의 종류와 봇의 때마다의 답. 종류와 때의 모든 짝이 한 번씩 있다."


class Departure(Enum):
    """게이트웨이에서 증권사로 나가거나 스탑으로 등록되는 것의 종류."""

    SUBMIT = "submit"
    REGISTER_STOP = "register_stop"
    MODIFY = "modify"
    CANCEL = "cancel"


class Standing(Enum):
    """관리자의 목록에서 본 봇의 처지. 삭제가 멈춘 봇도 삭제로 간다."""

    LISTED = "listed"
    DELETING = "deleting"
    ABSENT = "absent"


DEPARTURES: dict[tuple[Departure, Standing], Answer] = {
    (Departure.SUBMIT, Standing.LISTED): Answer.SEND,
    (Departure.SUBMIT, Standing.DELETING): Answer.DROP,
    (Departure.SUBMIT, Standing.ABSENT): Answer.DROP,
    (Departure.REGISTER_STOP, Standing.LISTED): Answer.SEND,
    (Departure.REGISTER_STOP, Standing.DELETING): Answer.DROP,
    (Departure.REGISTER_STOP, Standing.ABSENT): Answer.DROP,
    (Departure.MODIFY, Standing.LISTED): Answer.SEND,
    (Departure.MODIFY, Standing.DELETING): Answer.DROP,
    (Departure.MODIFY, Standing.ABSENT): Answer.DROP,
    (Departure.CANCEL, Standing.LISTED): Answer.SEND,
    (Departure.CANCEL, Standing.DELETING): Answer.SEND,
    (Departure.CANCEL, Standing.ABSENT): Answer.SEND,
}
"게이트웨이의 관문의 답. 종류와 처지의 모든 짝이 한 번씩 있다."


def departs(departure: Departure, standing: Standing) -> bool:
    """그 처지의 봇의 것이 게이트웨이에서 나가는가."""
    return DEPARTURES[(departure, standing)] is Answer.SEND


def phase_of(*, blocked: bool, deleting: bool, closed: bool) -> Phase:
    """참인 때 가운데 ``PRIORITY`` 의 앞의 것. 모두 거짓이면 열림."""
    held = {Phase.BLOCKED: blocked, Phase.DELETING: deleting, Phase.CLOSED: closed}
    return next((p for p in PRIORITY if held.get(p, True)), Phase.OPEN)


def admit(kind: Kind, phase: Phase) -> Answer:
    """그 종류가 그 때에 받는 답."""
    return OUTBOUND[(kind, phase)]
