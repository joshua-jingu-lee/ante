"""외부 시그널이 채널을 지나 체결을 내고, 돌린 키의 옛 값은 거부된다 (#3800).

전략은 스스로 주문하지 않는다. 그래서 체결은 보낸 시그널이 닿았다는 뜻이다. 기대의
근거는 스펙 strategy 03-12와 bot 06, ipc의 ``signal.connect``다. 채널은 신호 없이
끝낸다: 키를 돌리거나 봇을 멈추면 데몬이 닫고 CLI가 0으로 끝난다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness, StreamCli
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "buy_on_signal.py"
BOT_ID = "e2e-signal"
SYMBOL = "000001"
PRICE = 10_000
BALANCE = 1_000_000
FIRST_QUANTITY = 3
SECOND_QUANTITY = 1
LINE_SECONDS = 20.0
END_SECONDS = 20.0
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _run_bot(daemon: DaemonHarness) -> None:
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    daemon.start()
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e signal",
        "--strategy",
        str(submitted["data"]["strategy_id"]),
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", str(BALANCE), "--account", "test")
    daemon.cli("treasury", "allocate", BOT_ID, str(BALANCE), "--account", "test")
    daemon.cli("bot", "start", BOT_ID)


def _key(daemon: DaemonHarness, *options: str) -> str:
    answer = daemon.cli("bot", "signal-key", BOT_ID, *options)
    return str(answer["data"]["signal_key"])


def _line(stream: StreamCli, kind: str) -> dict[str, Any]:
    return stream.wait_line(lambda line: line["type"] == kind, seconds=LINE_SECONDS)


def _buy(stream: StreamCli, quantity: int) -> tuple[Any, ...]:
    """매수 시그널 하나를 보내고, 받았다는 답과 체결을 기다려 그 체결을 준다."""
    stream.send(
        {"type": "signal", "symbol": SYMBOL, "side": "buy", "quantity": quantity}
    )
    _line(stream, "ack")
    fill = _line(stream, "fill")
    return fill["symbol"], fill["side"], fill["quantity"], fill["price"]


def _closed(stream: StreamCli) -> str:
    """데몬이 채널을 닫은 까닭. 그 뒤 CLI가 스스로 0으로 끝나야 한다."""
    reason = str(_line(stream, "closed")["reason"])
    stream.finish(timeout=END_SECONDS)
    return reason


def _trades(daemon: DaemonHarness) -> list[tuple[str, float]]:
    trades = daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"]
    return sorted((str(t["status"]), float(t["quantity"])) for t in trades)


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_a_signal_buys_and_a_rotated_key_is_refused(daemon: DaemonHarness) -> None:
    """키로 연 채널의 시그널이 체결을 낸다. 키를 돌리면 열린 채널이 닫히고 옛 키는
    거부되며, 새 키로 연 채널의 시그널은 다시 체결을 낸다.

    옛 키의 거부는 새 키의 체결을 닻으로 삼는다. 키의 값은 단언의 칸에 넣지 않는다.
    """
    daemon.init()
    _run_bot(daemon)
    seen: dict[str, Any] = {}

    old_key = _key(daemon)
    stream = daemon.open_stream("signal", "connect", "--key", old_key)
    seen["first key: fill"] = _buy(stream, FIRST_QUANTITY)

    new_key = _key(daemon, "--rotate")
    seen["rotated: channel closed"] = _closed(stream)
    seen["rotated: key changed"] = new_key != old_key
    seen["rotated: key shown"] = _key(daemon) == new_key
    seen["rotated: old key"] = daemon.outcome(
        "signal", "connect", "--key", old_key, expect_failure=True
    )
    stream = daemon.open_stream("signal", "connect", "--key", new_key)
    seen["rotated: fill"] = _buy(stream, SECOND_QUANTITY)

    seen["stop"] = daemon.outcome("bot", "stop", BOT_ID)
    seen["stopped: channel closed"] = _closed(stream)
    seen["trades"] = _trades(daemon)

    expected = {
        "first key: fill": (SYMBOL, "buy", FIRST_QUANTITY, PRICE),
        "rotated: channel closed": "rotated",
        "rotated: key changed": True,
        "rotated: key shown": True,
        "rotated: old key": "INVALID_SIGNAL_KEY",
        "rotated: fill": (SYMBOL, "buy", SECOND_QUANTITY, PRICE),
        "stop": "ok",
        "stopped: channel closed": "bot_stopped",
        "trades": [("filled", SECOND_QUANTITY), ("filled", FIRST_QUANTITY)],
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "first key: fill": (SYMBOL, "buy", SECOND_QUANTITY, PRICE),
            "rotated: channel closed": "bot_stopped",
            "rotated: key changed": False,
            "rotated: key shown": False,
            "rotated: old key": "ok",
            "rotated: fill": (SYMBOL, "buy", FIRST_QUANTITY, PRICE),
            "stop": "BOT_NOT_FOUND",
            "stopped: channel closed": "rotated",
            "trades": [("filled", FIRST_QUANTITY)],
        },
    )
    _finish(daemon)
