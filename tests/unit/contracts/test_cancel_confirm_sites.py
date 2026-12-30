"""보낸 취소의 끝을 맡기고 내는 자리를 소스에서 잠근다 (#3965).

- ``CancelUnconfirmedError`` 를 받는 자리는 게이트웨이의 취소의 처리기 하나이고
  ``except Exception`` 의 앞이다. 그것을 올리는 제품의 자리는 아직 없다.
- 끝을 맡기는 자리는 그 갈래 하나다. 맡긴 뒤의 문장은 확인에 넘기는 것 하나이고 그
  앞뒤에 기다림이 없다.
- 맡은 끝을 내는 자리는 ``_end`` 하나이고, 맡은 것에서 뺀 것을 확인한 뒤 낸다.
- 증권사에 묻는 자리는 ``_query`` 하나다. 한 회차에서만 띄우고, 그 회차는 나가 있는
  취소가 없는지 본 ``_calm`` 이 참일 때만 돌며 사이에 기다림이 없다.
- 확인을 여는(``confirmable`` 에 계좌를 넣는) 자리는 아직 없다. 읽는 자리는 묻기 앞의
  하나다. 넣는 자리는 그 독스트링의 조건 셋을 근거와 함께 채울 때 이 목록에 더한다.
- 확인을 닫는 자리는 서버의 두 출구이고, 증권사의 연결과 DB를 닫기 앞이다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from ante.gateway.cancel_confirm import CancelConfirm
from tests.unit.contracts.test_broker_departures import (
    _GATEWAY,
    _awaits,
    _called,
    _changed,
    _function,
    _sources,
    _walk,
)

CONFIRM = "src/ante/gateway/cancel_confirm.py"
MAIN = "src/ante/main.py"
HANDLER = "APIGateway._on_order_cancel"
ERROR = "CancelUnconfirmedError"
HANDED = ["ending.entrust()", "self._confirm.hand(record, end)"]


def catchers(sources: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (path, owner)
        for path, source in sources.items()
        if ERROR in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.ExceptHandler)
        and node.type is not None
        and ERROR in ast.unparse(node.type)
    ]


def raisers(sources: dict[str, str]) -> list[str]:
    return [
        path
        for path, source in sources.items()
        if ERROR in source
        for node, _ in _walk(ast.parse(source))
        if _called(node) == ERROR
        or (isinstance(node, ast.Raise) and ERROR in ast.unparse(node))
    ]


def handover_faults(source: str) -> list[str]:
    """받는 갈래의 꼴 가운데 서지 않는 것."""
    [tried] = [n for n in _function(source, HANDLER).body if isinstance(n, ast.Try)]
    kinds = [ast.unparse(h.type) for h in tried.handlers if h.type is not None]
    if kinds != [ERROR, "Exception"]:
        return [f"받는 차례: {kinds}"]
    [_, choice] = tried.handlers[0].body
    if not isinstance(choice, ast.If):
        return ["갈래가 아니다"]
    found = []
    if [ast.unparse(s) for s in choice.orelse[-2:]] != HANDED:
        found.append("맡긴 뒤에 문장이 있다")
    if _awaits(*choice.orelse):
        found.append("맡기는 갈래에 기다림이 있다")
    refusals = ["record is None", "self._confirm.closed", "self._blind(record)"]
    test = choice.test
    asked = [ast.unparse(v) for v in getattr(test, "values", [])]
    if not isinstance(getattr(test, "op", None), ast.Or) or asked != refusals:
        found.append("맡기지 않는 까닭")
    return found


def confirm_faults(source: str) -> list[str]:
    """확인이 기대는 꼴 가운데 서지 않는 것."""
    found = []
    tree = ast.parse(source)
    calls: dict[str, list[str]] = {}
    for node, owner in _walk(tree):
        if isinstance(node, ast.Call):
            calls.setdefault(_called(node), []).append(owner.split(".")[-1])
    wanted = {
        "end": ["_end"],
        "remove": ["_end"],
        "cancel_ends": ["_query"],
        "_query": ["_round"],
        "_round": ["_run"],
        "_calm": ["_run"],
    }
    found += [name for name, at in wanted.items() if calls.get(name) != at]
    ended = _function(source, "CancelConfirm._end").body
    shown = [ast.unparse(s) for s in ended]
    if not shown[1].startswith("if one not in line.waiting:") or (
        shown[2] != "line.waiting.remove(one)"
    ):
        found.append("한 번을 지키는 차례")
    asks = [
        n
        for n in ast.walk(_function(source, "CancelConfirm._run"))
        if isinstance(n, ast.If) and ast.unparse(n.test) == "await self._calm(line)"
    ]
    if [[ast.unparse(s) for s in a.body] for a in asks] != [
        ["await self._round(account_id, line)"]
    ]:
        found.append("조용함을 묻지 않고 묻는다")
    first = _awaits(_function(source, "CancelConfirm._round"))[0]
    if "asyncio.wait({line.asking}" not in ast.unparse(first):
        found.append("띄우기 앞에 기다림이 있다")
    if "inf if line.underway else" not in ast.unparse(
        _function(source, "CancelConfirm._calm")
    ):
        found.append("나가 있는 취소를 보지 않는다")
    return found


def closers(source: str) -> list[str]:
    """확인을 닫는 함수. 뒤에 닫을 것보다 늦으면 이름에 표를 단다."""
    found = []
    for exit_ in ast.parse(source).body:
        if not isinstance(exit_, ast.AsyncFunctionDef):
            continue
        name = exit_.name
        text = [ast.unparse(w.value) for w in _awaits(*exit_.body)]
        at = [i for i, t in enumerate(text) if t == "s.api_gateway.close()"]
        after = [
            i
            for i, t in enumerate(text)
            if t in ("s.db.close()", "broker.disconnect()")
        ]
        if len(at) == 1:
            found.append(name if at[0] < min(after) else f"{name}: 늦다")
    return found


def opening_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    """확인을 연 계좌의 모음에 닿는 (파일, 함수). 만드는 줄도 든다."""
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if "confirmable" in source
        for node, owner in _walk(ast.parse(source))
        if (isinstance(node, ast.Attribute) and node.attr == "confirmable")
        or (isinstance(node, ast.Constant) and node.value == "confirmable")
    )


OPENING = [
    (CONFIRM, "CancelConfirm.__init__"),
    (CONFIRM, "CancelConfirm._round"),
]


def test_nothing_opens_the_confirmation_yet() -> None:
    source = _sources()[CONFIRM]
    assert opening_sites(_sources()) == OPENING
    for condition in ("날짜의 기준이 현지다", "번호가 다시", "부분 취소인지"):
        assert condition in (CancelConfirm.__doc__ or "")
    assert "self.confirmable: set[str] = set()" in source
    assert "opened = account_id in self.confirmable\n        if opened and (" in source


def test_control_a_place_that_opens_it_is_caught() -> None:
    line = '        logger.info("APIGateway 중지")\n'
    for way in (
        "self._confirm.confirmable.add('a')",
        "getattr(self._confirm, 'confirmable').add('a')",
    ):
        changed = _changed(_GATEWAY, line, f"{line}        {way}\n")
        assert (_GATEWAY, "APIGateway.stop") in opening_sites(changed)


def test_the_error_is_caught_in_one_place_and_raised_nowhere_yet() -> None:
    assert catchers(_sources()) == [(_GATEWAY, HANDLER)]
    assert raisers(_sources()) == []


def test_the_handler_only_hands_it_over() -> None:
    assert handover_faults(_sources()[_GATEWAY]) == []


def test_the_confirm_ends_and_asks_in_one_place() -> None:
    assert confirm_faults(_sources()[CONFIRM]) == []


def test_both_exits_of_the_server_close_it_first() -> None:
    assert closers(_sources()[MAIN]) == ["_shutdown", "_close_db_on_exit"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "                self._confirm.hand(record, end)\n",
            "                self._confirm.hand(record, end)\n"
            "                logger.info('맡김')\n",
        ),
        (
            "                ending.entrust()\n",
            "                await self._ask()\n                ending.entrust()\n",
        ),
        (" or self._blind(record)", ""),
        (
            "        except CancelUnconfirmedError as sent:",
            "        except ValueError as sent:",
        ),
    ],
    ids=["after", "wait", "blind", "swallowed"],
)
def test_control_a_changed_handover_is_caught(old: str, new: str) -> None:
    assert len(handover_faults(_changed(_GATEWAY, old, new)[_GATEWAY])) == 1


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("                if await self._calm(line):\n", "                if True:\n"),
        ("inf if line.underway else ", ""),
        (
            "        batch, rows = list(line.waiting), None\n",
            "        batch, rows = list(line.waiting), None\n"
            "        await asyncio.sleep(0)\n",
        ),
        (
            "        if one not in line.waiting:\n            return\n",
            "",
        ),
        (
            "        await self._give_up(*lines)\n",
            "        await self._give_up(*lines)\n"
            "        await lines[0].waiting[0].end('')\n",
        ),
    ],
    ids=["unasked", "underway", "late", "twice", "another_end"],
)
def test_control_a_changed_confirm_is_caught(old: str, new: str) -> None:
    assert confirm_faults(_changed(CONFIRM, old, new)[CONFIRM]) != []


def test_control_a_late_close_and_another_catcher_are_caught() -> None:
    line = (
        "        await s.api_gateway.close()\n    await _stop_retention_cleanups(s)\n"
    )
    source = _changed(
        MAIN, line, "        pass\n    await _stop_retention_cleanups(s)\n"
    )
    assert closers(source[MAIN]) == ["_shutdown"]
    kis = "src/ante/broker/kis_overseas.py"
    more = {**_sources()}
    more[kis] += f"\n\ndef f() -> None:\n    raise {ERROR}('x')\n"
    assert raisers(more) != []
    more[kis] += (
        "\n\ndef g() -> None:\n    try:\n        f()\n"
        f"    except {ERROR}:\n        pass\n"
    )
    assert (kis, "g") in catchers(more)
