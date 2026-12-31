"""보낸 취소의 끝을 맡기고 내는 자리를 소스에서 잠근다 (#3965).

- ``CancelUnconfirmedError`` 를 받는 자리는 게이트웨이의 취소의 처리기 하나이고
  ``except Exception`` 의 앞이다. 그것을 올리는 제품의 자리는 해외 어댑터의 취소 하나다.
- 끝을 맡기는 자리는 ``_hand_over`` 하나다. 맡긴 뒤의 문장은 확인에 넘기는 것 하나이고
  그 앞뒤에 기다림이 없다. 부르는 것은 그 갈래와, 번호를 받은 취소가 있는 주문의 분명한
  거부의 갈래 둘이다. 거부인지는 어댑터에 묻고 그 자리도 하나다.
- 맡은 끝을 내는 자리는 ``_end`` 하나이고, 맡은 것에서 뺀 것을 확인한 뒤 낸다.
- 증권사에 묻는 자리는 ``_query`` 하나다. 한 회차에서만 띄우고, 그 회차는 나가 있는
  취소가 없는지 본 ``_calm`` 이 참일 때만 돌며 사이에 기다림이 없다.
- 취소로 끝난 것은 근거의 번호를 보낸 번호와 견준 뒤에만 답한다. 그 근거를 읽는 자리도
  그 하나다.
- 여는 조건의 목록(``history_proofs``)은 어댑터의 클래스가 정하고 읽는 것은 함수 하나다.
  제품의 해외의 값은 비어 있다. 그 함수를 부르는 자리는 확인이 묻기 앞의 하나와
  체결의 폴의 넷이다.
- 확인을 닫는 자리는 서버의 두 출구이고, 증권사의 연결과 DB를 닫기 앞이다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from ante.broker.base import BrokerAdapter, HistoryProof, history_proved
from ante.broker.registry import BROKER_REGISTRY
from ante.gateway.cancel_confirm import NEEDED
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
HANDED = [
    "ending.entrust()",
    "self._confirm.hand(record, partial(self._end_cancel, event, ending, exch))",
    "return True",
]
HAND = "self._hand_over(event, ending, exch, record)"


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
    found = []
    first = [ast.unparse(s).splitlines()[0] for s in tried.handlers[0].body[1:]]
    if first != [
        "self._confirm.took(event.order_id, sent.number)",
        f"if not {HAND}:",
    ]:
        found.append("모르는 답의 갈래")
    asks, choice = tried.handlers[1].body[:2]
    if ast.unparse(asks) != (
        "asks = self._confirm.numbered(event.order_id) and "
        "(await self._get_broker(event.account_id)).refuses_cancel(e)"
    ):
        found.append("거부를 맡기는 까닭")
    if (
        not isinstance(choice, ast.If)
        or ast.unparse(choice.test) != f"asks and {HAND}"
        or not isinstance(choice.body[-1], ast.Return)
        or _awaits(*choice.body)
    ):
        found.append("거부의 갈래")
    hand = _function(source, "APIGateway._hand_over")
    _, refuse, *rest = hand.body
    if isinstance(hand, ast.AsyncFunctionDef) or [ast.unparse(s) for s in rest] != (
        HANDED
    ):
        found.append("맡긴 뒤에 문장이 있다")
    refusals = ["record is None", "self._confirm.closed", "self._blind(record)"]
    test = getattr(refuse, "test", None)
    asked = [ast.unparse(v) for v in getattr(test, "values", [])]
    if not isinstance(getattr(test, "op", None), ast.Or) or asked != refusals:
        found.append("맡기지 않는 까닭")
    return found


def comparison_faults(source: str) -> list[str]:
    """``doubt`` 가 취소라 답하기 앞에 보낸 번호를 견주는 꼴 가운데 서지 않는 것."""
    body = _function(source, "<module>.doubt").body
    shown = [ast.unparse(s) for s in body]
    found = []
    if "ours = {order_number_key(number) for number in sent} - {'', key[0]}" not in (
        shown
    ):
        found.append("보낸 번호의 모음")
    ends = [
        n
        for n in ast.walk(_function(source, "<module>.doubt"))
        if isinstance(n, ast.Constant) and n.value == ""
    ]
    guard = [i for i, s in enumerate(shown) if s.startswith("if not ours:\n    return")]
    test = "if ours.isdisjoint(row['cancelled_by']):\n    return"
    compared = [i for i, s in enumerate(shown) if s.startswith(test)]
    if len(guard) != 1 or compared != [len(body) - 2] or len(ends) != 2:
        found.append("견주기 앞의 끝")
    if source.count("cancelled_by") != 1:
        found.append("근거를 읽는 다른 자리")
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


def proof_sites(sources: dict[str, str], name: str) -> list[tuple[str, str]]:
    """그 이름을 정하거나 읽거나 글자로 쓰는 (파일, 함수). 가져오기와 정의는 뺀다."""
    return sorted(
        {
            (path, owner)
            for path, source in sources.items()
            if name in source
            for node, owner in _walk(ast.parse(source))
            if (isinstance(node, ast.Attribute) and node.attr == name)
            or (isinstance(node, ast.Name) and node.id == name)
            or (isinstance(node, ast.Constant) and node.value == name)
        }
    )


BASE, OVERSEAS = "src/ante/broker/base.py", "src/ante/broker/kis_overseas.py"
PROOFS = [
    (BASE, "BrokerAdapter"),
    (BASE, "history_proved"),
    (OVERSEAS, "KISOverseasAdapter"),
]
POLLER = "src/ante/broker/fill_scheduler.py"
ASKERS = [
    (POLLER, "FillReconcileScheduler.__init__"),
    (POLLER, "FillReconcileScheduler._expire"),
    (POLLER, "FillReconcileScheduler._hold_unseen"),
    (POLLER, "FillReconcileScheduler._let_go"),
    (POLLER, "FillReconcileScheduler._saw"),
    (CONFIRM, "CancelConfirm._query"),
]
"묻는 자리: 모르는 주문의 끝, 만료, 행이 보였는가와 보류와 풀기(#3966), 확인."
ANSWERS = {"kis-domestic": None, "mock": None, "test": None, "kis-overseas": False}
"등록된 타입마다의 답. ``None`` 은 이 목록을 쓰지 않는다는 답이다."


def _answers(needed: frozenset[HistoryProof], paper: bool) -> dict[str, bool | None]:
    found = {}
    for name, kind in BROKER_REGISTRY.items():
        adapter: BrokerAdapter = object.__new__(kind)
        adapter.is_paper = paper  # type: ignore[attr-defined]
        found[name] = history_proved(adapter, needed)
    return found


def test_the_proofs_are_set_and_read_in_one_place_each() -> None:
    sources = _sources()
    assert proof_sites(sources, "history_proofs") == PROOFS
    assert proof_sites(sources, "history_proved") == ASKERS
    assert "    history_proofs = frozenset()\n" in sources[OVERSEAS]
    assert proof_sites(sources, "confirmable") == []
    asked = _function(sources[CONFIRM], "CancelConfirm._query").body[-1]
    assert isinstance(asked, ast.Try)
    assert [ast.unparse(s).splitlines()[0] for s in asked.body] == [
        "broker = await self._get_broker(account_id)",
        "if history_proved(broker, NEEDED) is not True:",
        "rows: Rows = await broker.cancel_ends(since)",
        "return rows",
    ]


@pytest.mark.parametrize("paper", [False, True], ids=["live", "paper"])
def test_every_registered_type_answers_as_written(paper: bool) -> None:
    assert NEEDED == {
        HistoryProof.LOCAL_DATE,
        HistoryProof.NUMBER_ONCE,
        HistoryProof.CANCEL_DONE,
        HistoryProof.FILLS_FINAL,
    }
    assert BROKER_REGISTRY["kis-overseas"].history_proofs == frozenset()
    for needed in (NEEDED, *(frozenset({one}) for one in HistoryProof)):
        assert _answers(needed, paper) == ANSWERS


def test_the_proofs_of_the_live_account_do_not_open_the_paper_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실전인지 모르는 어댑터도 닫혀 있다."""
    kind = BROKER_REGISTRY["kis-overseas"]
    monkeypatch.setattr(kind, "history_proofs", NEEDED)
    assert _answers(NEEDED, False)["kis-overseas"] is True
    assert _answers(NEEDED, True)["kis-overseas"] is False
    unread: BrokerAdapter = object.__new__(kind)
    assert not hasattr(unread, "is_paper")
    assert history_proved(unread, NEEDED) is False


def test_control_another_place_of_the_proofs_is_caught() -> None:
    line = '        logger.info("APIGateway 중지")\n'
    for way in (
        "self._broker.history_proofs = NEEDED",
        "setattr(self._broker, 'history_proofs', NEEDED)",
        "getattr(self._broker, 'history_proofs')",
    ):
        changed = _changed(_GATEWAY, line, f"{line}        {way}\n")
        found = proof_sites(changed, "history_proofs")
        assert (_GATEWAY, "APIGateway.stop") in found


def test_the_end_compares_the_numbers_first() -> None:
    assert comparison_faults(_sources()[CONFIRM]) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (' - {"", key[0]}', ' - {""}'),
        ('ours.isdisjoint(row["cancelled_by"])', 'not row["cancelled_by"]'),
        (
            "    [row] = mine\n",
            '    [row] = mine\n    if row["cancelled"]:\n        return ""\n',
        ),
    ],
    ids=["same_number", "uncompared", "early"],
)
def test_control_an_end_without_the_comparison_is_caught(old: str, new: str) -> None:
    assert comparison_faults(_changed(CONFIRM, old, new)[CONFIRM]) != []


def test_the_error_is_caught_in_one_place_and_raised_in_one() -> None:
    assert catchers(_sources()) == [(_GATEWAY, HANDLER)]
    # 만드는 부름과 ``raise`` 의 두 마디가 한 문장이다
    [first, second] = raisers(_sources())
    assert first == second and first.endswith("broker/kis_overseas.py")


def test_only_the_cancel_handler_asks_whether_it_was_refused() -> None:
    """정의는 어댑터의 것이고, 게이트웨이는 묻기만 한다."""
    assert proof_sites(_sources(), "refuses_cancel") == [(_GATEWAY, HANDLER)]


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
            "exch))\n        return True\n",
            "exch))\n        logger.info('맡김')\n        return True\n",
        ),
        (
            "    def _hand_over(\n",
            "    async def _hand_over(\n",
        ),
        (" or self._blind(record)", ""),
        (").refuses_cancel(e)", ") is not None"),
        (
            "            self._confirm.took(event.order_id, sent.number)\n",
            "",
        ),
        (
            "        except CancelUnconfirmedError as sent:",
            "        except ValueError as sent:",
        ),
    ],
    ids=["after", "wait", "blind", "unclear", "forgotten", "swallowed"],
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
