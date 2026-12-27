"""``broker balance`` 의 금액의 글 (#3943, 스펙 core/core.md 「금액의 표시」).

응답에 통화가 없거나 ``KRW`` 이면 고치기 전의 형식 문자열과 글이 같다. 그 문자열은
여기에 글자로 옮겨 둔다. 달러면 단위와 센트가 붙는다.
서버를 지나는 길과 직접 연결을 모두 태운다.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from tests.unit.test_broker_cli_output_bytes import _MASTER

WAYS = ("server", "direct")


def shown(way: str, answer: dict[str, Any], *options: str) -> str:
    """``broker balance`` 의 출력 전체."""
    from ante.cli.main import cli

    adapter = AsyncMock()
    adapter.get_account_balance = AsyncMock(return_value=dict(answer))
    down = IPCServerNotRunningError("server down")
    sent = (
        AsyncMock(return_value=dict(answer))
        if way == "server"
        else AsyncMock(side_effect=down)
    )
    with ExitStack() as stack:
        for target, value in (
            ("ante.cli.commands.ipc_helpers.ipc_send", sent),
            (
                "ante.cli.commands.broker._get_broker",
                AsyncMock(return_value=(adapter, AsyncMock())),
            ),
            (
                "ante.cli.main.authenticate_member",
                lambda ctx: ctx.obj.update({"member": _MASTER}),
            ),
        ):
            stack.enter_context(patch(target, new=value))
        result = CliRunner().invoke(
            cli,
            [*options, "broker", "balance", "--account", "acc-1"],
            env={"ANTE_MEMBER_TOKEN": ""},
            catch_exceptions=False,
        )
    assert result.exit_code == 0
    return result.output


AMOUNTS: list[Any] = [
    0.0,
    -0.0,
    0.4,
    0.5,
    1.5,
    2.5,
    -0.4,
    -1234.5,
    1_500_000.0,
    12_345_678.9,
    1e15,
    1e22,
    float("inf"),
    float("-inf"),
    float("nan"),
    7,
    "글",
]


def _before(answer: dict[str, Any]) -> str:
    """고치기 전의 명령이 만들던 글."""
    lines = [
        f"  {key:20s}: {value:>15,.0f}"
        if isinstance(value, float)
        else f"  {key:20s}: {value}"
        for key, value in answer.items()
    ]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("way", WAYS)
def test_won_and_no_currency_read_as_before(way: str) -> None:
    amounts = {f"amount_{at}": value for at, value in enumerate(AMOUNTS)}
    for answer in (amounts, {**amounts, "currency": "KRW"}):
        assert shown(way, answer) == _before(answer)
    assert "      12,345,679\n" in _before(amounts)


@pytest.mark.parametrize("way", WAYS)
def test_dollars_have_a_unit_and_cents(way: str) -> None:
    answer = {
        "cash": 12.34,
        "loss": -1234.5,
        "nothing": 0.0,
        "total_assets": 1234567.891,
        "currency": "USD",
    }
    assert shown(way, answer) == (
        "  cash                :          $12.34\n"
        "  loss                :      -$1,234.50\n"
        "  nothing             :           $0.00\n"
        "  total_assets        :   $1,234,567.89\n"
        "  currency            : USD\n"
    )


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("currency", [None, "KRW", "USD"])
def test_the_json_is_what_was_received(way: str, currency: str | None) -> None:
    answer: dict[str, Any] = {"cash": 12.34, "eval_amount": 1234567.891, "count": 2}
    if currency:
        answer["currency"] = currency
    wrapped = {"status": "ok", "message": "", "data": answer}
    expected = json.dumps(wrapped, ensure_ascii=False, indent=2) + "\n"
    assert shown(way, answer, "--format", "json") == expected
