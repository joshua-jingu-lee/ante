"""제출과 취소와 정산의 발행을 붙드는 끼움과 그 틀 (#3827). 서버와 신호 없이 돈다."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from tests.e2e import harness
from tests.e2e.harness import DaemonHarness, HarnessError
from tests.e2e.netguard import cancel_gate

PID = 910001
WAIT_SECONDS = 10.0
ORDER = {
    "symbol": "000001",
    "side": "buy",
    "quantity": 3,
    "order_type": "limit",
    "price": 10_000,
}
CALLS = {
    cancel_gate.TARGET: ({"order_id": "o-1"}, "o-1"),
    cancel_gate.ORDER_TARGET: (ORDER, "000001 buy 3 limit 10000"),
}
"대상마다 게이트웨이가 넘기는 인자와, 끼움이 pid 뒤에 적을 글."

each_target = pytest.mark.parametrize("target", list(CALLS))


def _broker(answer: Callable[[], Any]) -> type:
    """대상 둘을 가진 증권사. 받은 인자를 적고 ``answer``의 것을 돌려준다."""

    class Broker:
        def __init__(self) -> None:
            self.got: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

        async def place_order(self, *args: Any, **kwargs: Any) -> Any:
            self.got.append((args, kwargs))
            return answer()

        async def cancel_order(self, *args: Any, **kwargs: Any) -> Any:
            self.got.append((args, kwargs))
            return answer()

    return Broker


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


async def _until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "기한 안에 서지 않았다"
        await asyncio.sleep(0.01)


class TestGate:
    @each_target
    def test_a_held_call_waits_for_the_release_and_passes_through(
        self, tmp_path: Path, target: str
    ) -> None:
        """들어온 줄이 적힌 뒤에도 원래의 함수는 불리지 않고, 놓으면 그대로 불린다."""
        result = object()
        cls = _broker(lambda: result)
        cancel_gate.install(cls, tmp_path, None, target=target)
        broker = cls()
        kwargs, line = CALLS[target]
        held: list[bool] = []

        async def _scenario() -> object:
            call = asyncio.create_task(getattr(broker, target)(**kwargs))
            try:
                await _until(lambda: _lines(tmp_path / cancel_gate.ENTERED))
                await asyncio.sleep(cancel_gate.POLL_SECONDS * 3)
                held.append(not call.done() and broker.got == [])
            finally:
                (tmp_path / cancel_gate.RELEASE).touch()
                answer = await asyncio.wait_for(call, WAIT_SECONDS)
            return answer

        assert asyncio.run(_scenario()) is result
        assert held == [True]
        assert broker.got == [((), kwargs)]
        assert _lines(tmp_path / cancel_gate.ENTERED) == [f"{os.getpid()} {line}"]

    @each_target
    def test_positional_arguments_are_written_and_passed(
        self, tmp_path: Path, target: str
    ) -> None:
        cls = _broker(lambda: None)
        cancel_gate.install(cls, tmp_path, None, target=target)
        (tmp_path / cancel_gate.RELEASE).touch()
        broker = cls()
        kwargs, line = CALLS[target]
        first, *rest = kwargs.items()
        asyncio.run(getattr(broker, target)(first[1], **dict(rest)))
        assert broker.got == [((first[1],), dict(rest))]
        assert _lines(tmp_path / cancel_gate.ENTERED) == [f"{os.getpid()} {line}"]

    @each_target
    def test_the_error_of_the_original_is_raised_as_it_is(
        self, tmp_path: Path, target: str
    ) -> None:
        refused = RuntimeError("거절")

        def _refuse() -> None:
            raise refused

        cls = _broker(_refuse)
        cancel_gate.install(cls, tmp_path, None, target=target)
        (tmp_path / cancel_gate.RELEASE).touch()
        with pytest.raises(RuntimeError) as raised:
            asyncio.run(getattr(cls(), target)(**CALLS[target][0]))
        assert raised.value is refused

    @each_target
    def test_the_call_passes_after_the_deadline(
        self, tmp_path: Path, target: str
    ) -> None:
        cls = _broker(lambda: "late")
        cancel_gate.install(cls, tmp_path, None, target=target, hold_seconds=0.3)
        started = time.monotonic()
        call = getattr(cls(), target)(**CALLS[target][0])
        assert asyncio.run(asyncio.wait_for(call, WAIT_SECONDS)) == "late"
        assert time.monotonic() - started >= 0.3
        assert not (tmp_path / cancel_gate.RELEASE).exists()

    @each_target
    def test_only_the_target_is_wrapped_and_then_marked(
        self, tmp_path: Path, target: str
    ) -> None:
        cls = _broker(lambda: None)
        before = {name: cls.__dict__[name] for name in CALLS}
        cancel_gate.install(cls, tmp_path, str(tmp_path / "pids"), target=target)
        changed = [name for name in CALLS if cls.__dict__[name] is not before[name]]
        assert changed == [target]
        assert cls.__dict__[target].__wrapped__ is before[target]
        assert cls.__dict__[target].__name__ == target
        assert _lines(tmp_path / "pids") == [str(os.getpid())]

    @each_target
    def test_a_class_without_the_function_leaves_no_marker(
        self, tmp_path: Path, target: str
    ) -> None:
        cls = _broker(lambda: None)
        delattr(cls, target)
        with pytest.raises(cancel_gate.CancelGateError, match=target):
            cancel_gate.install(cls, tmp_path, str(tmp_path / "pids"), target=target)
        assert list(tmp_path.iterdir()) == []


class TestManyTargets:
    """한 끼움이 두 클래스를 감쌀 때의 표지."""

    TARGETS = (("gate_a", "A", "send"), ("gate_b", "B", "send"))

    @staticmethod
    def _modules(monkeypatch: pytest.MonkeyPatch, *names: str) -> list[type]:
        made = []
        for name in names:

            async def send(self: Any, value: str) -> str:
                return value

            cls = type(name, (), {"send": send})
            module = ModuleType(f"gate_{name.lower()}")
            setattr(module, name, cls)
            monkeypatch.setitem(sys.modules, module.__name__, module)
            made.append(cls)
        return made

    def test_both_are_held_in_one_place_and_marked_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        classes = self._modules(monkeypatch, "A", "B")
        cancel_gate.install_all(self.TARGETS, tmp_path, str(tmp_path / "pids"))
        assert _lines(tmp_path / "pids") == [str(os.getpid())]
        (tmp_path / cancel_gate.RELEASE).touch()
        said = [asyncio.run(cls().send(cls.__name__)) for cls in classes]
        assert said == ["A", "B"]
        entered = _lines(tmp_path / cancel_gate.ENTERED)
        assert entered == [f"{os.getpid()} A", f"{os.getpid()} B"]

    @pytest.mark.parametrize("missing", [0, 1], ids=["first", "last"])
    def test_one_that_cannot_be_wrapped_leaves_no_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: int
    ) -> None:
        delattr(self._modules(monkeypatch, "A", "B")[missing], "send")
        with pytest.raises(cancel_gate.CancelGateError):
            cancel_gate.install_all(self.TARGETS, tmp_path, str(tmp_path / "pids"))
        assert list(tmp_path.iterdir()) == []


# ── 틀 ──────────────────────────────────────────────────────────────────

GATES = ("cancel", "order", "settle")
NAMES = {
    "cancel": "취소를 붙드는 끼움",
    "order": "주문의 제출을 붙드는 끼움",
    "settle": "정산의 발행을 붙드는 끼움",
}
each_gate = pytest.mark.parametrize("gate", GATES)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """임시 루트만 만든 하네스. 신호를 보내는 함수는 대역이다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    monkeypatch.setattr(harness, "terminate_process_group", lambda *a, **k: "gone")
    made = DaemonHarness.create()
    try:
        yield made
    finally:
        made._close_log()
        shutil.rmtree(made.root, ignore_errors=True)


def _turn_on(env: DaemonHarness, *gates: str) -> None:
    for gate in gates:
        setattr(env, f"{gate}_gate", True)


def _pids(env: DaemonHarness) -> dict[str, set[int]]:
    return {gate: getattr(env, f"{gate}_gate_pids")() for gate in GATES}


class TestEnv:
    def test_nothing_is_added_until_the_gate_is_on(self, env: DaemonHarness) -> None:
        before = env.env()
        assert [name for name in before if "GATE" in name] == []
        env.order_gate = True
        assert env.env() == before | {
            "ANTE_E2E_ORDER_GATE_DIR": f"{env.root}/order-gate",
            "ANTE_E2E_ORDER_GATE_MARKER": f"{env.root}/order-gate-pids",
        }

    @pytest.mark.parametrize(
        "gates", [(), ("cancel",), ("order",), ("settle",), GATES], ids="-".join
    )
    def test_a_child_of_that_environment_wraps_only_what_is_on(
        self, env: DaemonHarness, gates: tuple[str, ...]
    ) -> None:
        """CLI와 데몬이 받는 환경 그대로 파이썬을 띄운다(서버는 없다)."""
        _turn_on(env, *gates)
        code = """
            import json, os
            from ante.broker.mock import MockBrokerAdapter as broker
            from ante.trade.fill_applier import FillApplier
            from ante.trade.fill_outbox import FillOutboxPublisher
            wrapped = [
                gate for gate, methods in (
                    ("cancel", [broker.cancel_order]),
                    ("order", [broker.place_order]),
                    ("settle", [FillOutboxPublisher._publish_row,
                                FillApplier.publish_direct]),
                )
                if all(hasattr(method, "__wrapped__") for method in methods)
            ]
            print(json.dumps([os.getpid(), wrapped]))
        """
        proc = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(code)],
            env=env.env(),
            cwd=env.work_dir,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        pid, wrapped = json.loads(proc.stdout)
        assert wrapped == list(gates)
        assert _pids(env) == {gate: {pid} if gate in gates else set() for gate in GATES}
        assert "sitecustomize" not in proc.stderr


class TestRelease:
    def test_the_gates_are_released_apart(self, env: DaemonHarness) -> None:
        def _released() -> tuple[bool, bool, bool]:
            return env.cancel_released(), env.order_released(), env.settle_released()

        assert _released() == (False, False, False)
        env.release_orders()
        env.release_orders()
        assert _released() == (False, True, False)
        env.release_cancels()
        assert _released() == (True, True, False)
        env.release_settlements()
        env.release_settlements()
        assert _released() == (True, True, True)

    def test_entries_are_read_apart(self, env: DaemonHarness) -> None:
        assert (env.cancel_entries(), env.order_entries()) == ([], [])
        (env.order_gate_dir / cancel_gate.ENTERED).write_text("1 a\n2 b\n")
        assert (env.cancel_entries(), env.order_entries()) == ([], ["1 a", "2 b"])
        assert env.settle_entries() == []
        (env.settle_gate_dir / cancel_gate.ENTERED).write_text("3 c\n")
        assert (env.order_entries(), env.settle_entries()) == (["1 a", "2 b"], ["3 c"])

    @pytest.mark.parametrize(
        "gates", [("cancel",), ("order",), ("settle",), GATES], ids="-".join
    )
    def test_cleanup_releases_every_gate_before_ending_the_processes(
        self,
        env: DaemonHarness,
        monkeypatch: pytest.MonkeyPatch,
        gates: tuple[str, ...],
    ) -> None:
        _turn_on(env, *gates)
        seen: list[dict[str, bool]] = []

        def _terminate(*_: object, **__: object) -> str:
            seen.append({g: getattr(env, f"{g}_released")() for g in GATES})
            return "gone"

        monkeypatch.setattr(harness, "terminate_process_group", _terminate)
        env._spawned = [
            SimpleNamespace(
                pid=PID,
                poll=lambda: 0,
                wait=lambda timeout: 0,
                stdin=None,
                stdout=None,
                stderr=None,
            )  # type: ignore[list-item]
        ]
        env.cleanup()
        assert seen == [{gate: gate in gates for gate in GATES}]


class TestStart:
    @staticmethod
    def _start(
        env: DaemonHarness, monkeypatch: pytest.MonkeyPatch, *marked: str
    ) -> None:
        """곧바로 준비되는 데몬의 대역. ``marked``의 끼움이 실렸다고 적는다."""
        env.token = "t"
        env.socket_path.parent.mkdir()
        monkeypatch.setattr(env, "cli", lambda *args, **kwargs: {})

        def _popen(argv: list[str], **kwargs: Any) -> SimpleNamespace:
            for gate in marked:
                getattr(env, f"{gate}_gate_marker_path").write_text(f"{PID}\n")
            env.pid_path.write_text(str(PID))
            env.socket_path.touch()
            return SimpleNamespace(poll=lambda: None)

        fake = SimpleNamespace(
            Popen=_popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT
        )
        monkeypatch.setattr(harness, "subprocess", fake)
        env.start()

    @pytest.mark.parametrize(
        "gates", [(), ("cancel",), ("order",), ("settle",), GATES], ids="-".join
    )
    def test_the_daemon_carries_what_is_on(
        self,
        env: DaemonHarness,
        monkeypatch: pytest.MonkeyPatch,
        gates: tuple[str, ...],
    ) -> None:
        _turn_on(env, *gates)
        self._start(env, monkeypatch, *gates)
        assert env.daemon_pid == PID

    @each_gate
    def test_a_daemon_without_the_gate_fails_the_start(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch, gate: str
    ) -> None:
        _turn_on(env, *GATES)
        others = [g for g in GATES if g != gate]
        with pytest.raises(HarnessError, match=f"{NAMES[gate]}이 데몬에 실리지 않았다"):
            self._start(env, monkeypatch, *others)

    @each_gate
    def test_a_gate_nobody_turned_on_fails_the_start(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch, gate: str
    ) -> None:
        with pytest.raises(HarnessError, match=f"켜지 않은 {NAMES[gate]}이"):
            self._start(env, monkeypatch, gate)
