"""바라는 상태의 저장과 복원의 길 단위 속성 테스트 (#3718).

사건의 임의의 열(전수 탐색의 알파벳)을 전이 함수에 접으며 낸 저장을 차례로 메모리의
가짜 저장소에 적용하고(「돈 적이 있는가」는 큰 쪽을 둔다), 열의 끝에서 그 저장소의
값을 복원한 것이 마지막의 살아 있는 상태에서 기동의 표가 말하는 것과 같은지 본다.
기동의 표는 전수 탐색과 같은 ``expected_boot`` 다 — 모델의 복원을 기대로 쓰지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass

from hypothesis import given
from hypothesis import strategies as st

from ante.bot.lifecycle import (
    Desired,
    Effect,
    Policy,
    Reason,
    Saved,
    SaveDesired,
    restore,
    step,
)
from tests.unit._bot_lifecycle_helpers import (
    BOOT_SAVED,
    alphabet,
    booted,
    expected_boot,
)

POLICIES = (Policy(1, True), Policy(2, True), Policy(3, True), Policy(3, False))


@dataclass
class FakeStore:
    """봇 하나의 저장된 행: 바라는 상태, 사유, 돈 적이 있는가."""

    desired: Desired
    reason: Reason
    ran: bool

    def apply(self, effects: tuple[Effect, ...], never_ran: bool) -> None:
        for f in effects:
            if isinstance(f, SaveDesired):
                self.desired, self.reason = f.desired, f.reason
                self.ran = self.ran or not never_ran

    def saved(self) -> Saved:
        return Saved(self.desired, self.reason, never_ran=not self.ran)


@given(
    policy=st.sampled_from(POLICIES),
    boot=st.sampled_from(BOOT_SAVED),
    picks=st.lists(st.integers(min_value=0), max_size=80),
)
def test_saves_of_any_path_restore_to_the_boot_table(
    policy: Policy, boot: Saved, picks: list[int]
) -> None:
    store = FakeStore(boot.desired, boot.reason, ran=not boot.never_ran)
    state, effects = restore(boot)
    store.apply(effects, state.never_ran)
    for pick in picks:
        events = alphabet(state)
        state, effects = step(state, events[pick % len(events)], policy)
        store.apply(effects, state.never_ran)
    got, started = booted(store.saved())
    assert not started, (store, state)
    assert got == expected_boot(state), (store, state)
