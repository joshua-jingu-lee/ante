"""점검의 읽는 명령이 제품의 조회만 보내고 받은 것을 가려 남김을 잠근다 (#4031).

- 관문(T4): 감싼 어댑터에 바로 불러도 조회의 표의 GET 말고는 하나도 나가지 않고,
  나가는 조회는 관문이 없는 제품의 어댑터의 요청과 글자까지 같다. 다른 것은
  리다이렉트를 따라가지 않는 것 하나다.
- 확인(T5): 키나 확인의 인자가 없으면 토큰의 요청도 없다.
- 가림(T6): 응답의 칸마다 심은 계좌번호, 이름, 키, 토큰이 화면과 파일에 없다.

세션만 가짜이고 어댑터의 요청과 이어 받기와 해석은 실제다. 키와 계좌번호와 이름과
주문은 모두 지어낸 것이다.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import io
import itertools
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ante.broker import kis, kis_overseas
from ante.broker.base import BrokerAdapter, HistoryProof
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.kis_response import KISOverseasPlace
from ante.core import clock
from tests.unit._one_test import in_one_test
from tests.unit.contracts.test_broker_departures import _walk
from tests.unit.kis_overseas_adapter_kit import (
    BALANCE_PATH,
    BUYABLE_PATH,
    CONFIG,
    DAILY_PATH,
    FILLS_PATH,
    LIVE,
    MINUTES_PATH,
    OPEN_ORDERS_PATH,
    ORDER_PATH,
    PAPER,
    PRICE_PATH,
    master_replies,
    overseas,
    quick_window,
)
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.kis_overseas_replies import (
    bars_body,
    buyable_output,
    daily_row,
    holding_row,
    minute_row,
    open_order_row,
    price_body,
)
from tests.unit.kis_overseas_wallet import FILES
from tests.unit.kis_overseas_wire import Answer, FakeWire, Reply

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "docs/specs/broker-adapter/09-kis-overseas-adapter.md"
TOKEN_URL = f"{LIVE}/oauth2/tokenP"


def _load(name: str) -> Any:
    """도구가 가져오는 두 스크립트도 같은 이름으로 미리 올린다."""
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


proofs, probe = map(_load, ("kis_overseas_proofs", "probe_kis_overseas"))
drafts, tool = map(_load, ("kis_overseas_drafts", "inspect_kis_overseas"))

CANO, PRODUCT, HOLDER = "71839264", "57", "표길순"
APP_KEY = "PSfakeAPPKEYcanary0001aaaaBBBBcccc"
APP_SECRET = "SECRETcanary0002" + "xYz9" * 20
TOKEN = "eyJ0TOKENcanary0003." + "qWe7" * 20
STRANGER = "명세밖사람"
SECRETS = (CANO, f"{CANO}{PRODUCT}", f"{CANO}-{PRODUCT}", HOLDER, APP_KEY)
SECRETS += (APP_SECRET, TOKEN)
KEYS = {
    "KIS_PROBE_APP_KEY": APP_KEY,
    "KIS_PROBE_APP_SECRET": APP_SECRET,
    "KIS_PROBE_ACCOUNT_NO": f"{CANO}-{PRODUCT}",
    "KIS_PROBE_HOLDER_NAME": HOLDER,
}
WATCH = ("watch", "--server-stopped-or-separate-key")


def _rows(rows: list[dict[str, Any]], key: str = "output") -> Reply:
    return Reply.of({"rt_cd": "0", "msg1": "", key: rows}, tr_cont="D")


def broker(**changed: Answer) -> dict[str, Answer]:
    """통장 하나의 조회마다의 답. 이름으로 바꾼다."""
    token = {"access_token": TOKEN, "token_type": "Bearer", "expires_in": 86400}
    answers: dict[str, Answer] = {
        "token": Reply.of(token),
        "fills": _rows([fill_row("0000000001", ord_gno_brno="01790")]),
        "opens": _rows([open_order_row(odno="0000000001", pdno="AAPL")]),
        "balance": _rows([holding_row("KO", ovrs_excg_cd="NYSE")], "output1"),
        "price": Reply.of(price_body(rsym="", last="250.0000")),
        "buyable": Reply.of({"rt_cd": "0", "output": buyable_output()}),
        "daily": Reply.of(bars_body("daily", [daily_row(datetime(2026, 12, 23))])),
        "minutes": Reply.of(
            bars_body("minutes", [minute_row(datetime(2026, 12, 23, 10))])
        ),
        **changed,
    }
    paths = {
        "fills": FILLS_PATH,
        "opens": OPEN_ORDERS_PATH,
        "balance": BALANCE_PATH,
        "price": PRICE_PATH,
        "buyable": BUYABLE_PATH,
        "daily": DAILY_PATH,
        "minutes": MINUTES_PATH,
    }
    urls = {name: f"{LIVE}{path}" for name, path in paths.items()}
    urls["token"] = TOKEN_URL
    return {**master_replies(FILES), **{urls[k]: v for k, v in answers.items()}}


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    kis._reset_token_cache()
    yield
    kis._reset_token_cache()


Run = Callable[..., tuple[int, FakeWire, str]]


@pytest.fixture
def run(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> Iterator[Run]:
    """명령을 가짜 세션과 손으로 옮기는 시계로 돌린다. 화면의 글을 함께 준다."""
    with quick_window() as manual:

        async def sleep(seconds: float) -> None:
            manual.advance(seconds)

        start = manual.now(UTC)
        monkeypatch.setattr(probe, "_sleep", sleep)
        monkeypatch.setattr(probe, "_utcnow", lambda: manual.now(UTC))
        monkeypatch.setattr(
            probe, "_monotonic", lambda: (manual.now(UTC) - start).total_seconds()
        )

        def go(
            *argv: str,
            replies: dict[str, Answer] | None = None,
            keys: dict[str, str] = KEYS,
            at: datetime | None = None,
            place: Path = tmp_path,
        ) -> tuple[int, FakeWire, str]:
            wire = FakeWire(broker() if replies is None else replies)
            monkeypatch.setattr(aiohttp, "ClientSession", lambda **_: wire)
            kis._reset_token_cache()
            for name in KEYS:
                monkeypatch.delenv(name, raising=False)
            for name, value in keys.items():
                monkeypatch.setenv(name, value)
            if at is not None:
                manual.advance((at - manual.now(UTC)).total_seconds())
            out = ("--out", str(place / "out")) if argv[0] == "watch" else ()
            code = tool.main([*argv, *out])
            manual.advance(5)
            told = capfd.readouterr()
            return code, wire, told.out + told.err

        yield go


def _kept(tmp_path: Path) -> list[dict[str, Any]]:
    paths = sorted((tmp_path / "out").glob("*-live/reads.jsonl"))
    return [json.loads(line) for p in paths for line in p.read_text().splitlines()]


# ── T4 관문 ─────────────────────────────────────────────────────────────────


def wrapped(replies: dict[str, Answer]) -> tuple[Any, FakeWire, list[dict[str, Any]]]:
    """제품의 어댑터의 도우미와 같은 상태의 감싼 어댑터와 세션과 남긴 기록."""
    plain, _ = overseas()
    kept: list[dict[str, Any]] = []
    made = tool.Reader({**CONFIG, "is_paper": False}, probe.Redactor(), kept.append)
    wire = FakeWire(replies)
    made._session, made.is_connected = wire, True
    made.access_token = plain.access_token
    made.token_expires_at = plain.token_expires_at
    return made, wire, kept


READS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "history": lambda a: a.get_order_history("20261223", "20261224"),
    "default history": lambda a: a.get_order_history(),
    "pending": lambda a: a.get_pending_orders(),
    "status": lambda a: a.get_order_status("0000000001"),
    "balance": lambda a: a.get_account_balance(),
    "positions": lambda a: a.get_positions(),
    "price": lambda a: a.get_current_price("AAPL"),
    "buyable": lambda a: a.get_buyable("AAPL", 10.5),
    "daily": lambda a: a.get_ohlcv("AAPL", "1d", 1),
    "minutes": lambda a: a.get_ohlcv("AAPL", "5m", 1),
    "instruments": lambda a: a.get_instruments(),
}


def _straight(calls: list[tuple[str, str, dict[str, Any]]]) -> list[Any]:
    """리다이렉트를 따라가는지를 뺀 요청."""
    return [
        (method, url, {k: v for k, v in options.items() if k != "allow_redirects"})
        for method, url, options in calls
    ]


@in_one_test("name", list(READS))
def test_every_read_is_sent_as_the_product_sends_it(name: str) -> None:
    async def scenario() -> None:
        with quick_window():
            plain, bare = overseas(broker())
            made, wire, kept = wrapped(broker())
            want, got = await READS[name](plain), await READS[name](made)
        assert got == want
        assert _straight(wire.calls) == _straight(bare.calls)
        assert {o.get("allow_redirects") for _, _, o in wire.calls} == {False}
        assert wire.calls and {method for method, _, _ in wire.calls} == {"GET"}
        asked = [url for _, url, _ in wire.calls if url.startswith(LIVE)]
        assert [LIVE + one["request"]["path"] for one in kept] == asked

    asyncio.run(scenario())


def _order(side: str) -> Callable[[Any], Awaitable[Any]]:
    async def place(adapter: Any) -> Any:
        adapter._ready["AAPL", side] = KISOverseasPlace("NASD", "AAPL")
        return await adapter.place_order("AAPL", side, 1, "limit", 10.0)

    return place


def _raw(method: str, url: str, tr_id: str) -> Callable[[Any], Awaitable[Any]]:
    return lambda a: a._request(method, url, tr_id, params={}, json_data={})


CANCEL = f"{LIVE}/uapi/overseas-stock/v1/trading/order-rvsecncl"
REFUSED: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "buy": _order("buy"),
    "sell": _order("sell"),
    "cancel": lambda a: a.cancel_order("0000000001"),
    "modify": lambda a: a.modify_order("0000000001", price=1.0),
    "raw cancel": _raw("POST", CANCEL, "TTTT1004U"),
    "raw order": _raw("POST", f"{LIVE}{ORDER_PATH}", "TTTT1002U"),
    "post to a read": _raw("POST", f"{LIVE}{FILLS_PATH}", "TTTS3035R"),
    "other method": _raw("PUT", f"{LIVE}{FILLS_PATH}", "TTTS3035R"),
    "paper read": _raw("GET", f"{PAPER}{FILLS_PATH}", "TTTS3035R"),
    "paper code": _raw("GET", f"{LIVE}{FILLS_PATH}", "VTTS3035R"),
    "order by get": _raw("GET", f"{LIVE}{ORDER_PATH}", "TTTT1002U"),
    "unlisted read": _raw("GET", f"{LIVE}/uapi/other", "TTTS3035R"),
    "longer path": _raw("GET", f"{LIVE}{FILLS_PATH}?a=b", "TTTS3035R"),
}


@in_one_test("name", list(REFUSED))
def test_nothing_but_the_listed_reads_leaves(name: str) -> None:
    async def scenario() -> None:
        ok = Reply.of({"rt_cd": "0", "output": {"ODNO": "0000000009"}})
        urls = [CANCEL, LIVE + ORDER_PATH, PAPER + FILLS_PATH, f"{LIVE}/uapi/other"]
        with quick_window():
            made, wire, kept = wrapped({**broker(), **dict.fromkeys(urls, ok)})
            with pytest.raises(Exception):  # noqa: B017, PT011
                await REFUSED[name](made)
        assert (wire.calls, kept) == ([], [])

    asyncio.run(scenario())


def test_control_the_product_sends_the_orders_the_gate_stops() -> None:
    async def scenario() -> None:
        ok = Reply.of({"rt_cd": "0", "output": {"ODNO": "0000000009"}})
        with quick_window():
            plain, wire = overseas({LIVE + ORDER_PATH: ok})
            assert await REFUSED["buy"](plain) == "0000000009"
        assert [method for method, _, _ in wire.calls] == ["POST"]

    asyncio.run(scenario())


@in_one_test("config", [{"is_paper": True}, {}], ids=["paper", "missing"])
def test_a_paper_account_is_not_built(config: dict[str, Any]) -> None:
    with pytest.raises(probe.ProbeError):
        tool.Reader({**CONFIG, **config}, probe.Redactor(), print)


@in_one_test("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_to_another_host(status: int) -> None:
    """실제 세션으로 두 가짜 서버에 묻는다. 대조: 감싸지 않은 세션은 키를 들고 간다."""

    async def scenario() -> None:
        hits: list[str] = []

        async def other(request: web.Request) -> web.Response:
            hits.append(f"{request.method} {request.headers.get('appKey')}")
            return web.json_response({"rt_cd": "0"})

        elsewhere = web.Application()
        elsewhere.router.add_route("*", "/read", other)
        async with TestServer(elsewhere) as far:

            async def moved(_: web.Request) -> web.Response:
                return web.Response(status=status, headers={"Location": target})

            target = str(far.make_url("/read"))
            app = web.Application()
            app.router.add_route("*", "/read", moved)
            async with TestServer(app) as near, aiohttp.ClientSession() as plain:
                url, keys = str(near.make_url("/read")), {"appKey": "fake-key"}
                made, _, _ = wrapped({})
                made._session = plain
                for send in (made._session.get, made._session.post):
                    async with send(url, headers=keys) as response:
                        assert response.status == status
                assert hits == []
                async with plain.get(url, headers=keys) as response:
                    assert response.status == 200
                assert hits == ["GET fake-key"]

    asyncio.run(scenario())


def test_a_redirected_answer_is_kept_as_a_failed_read(run: Run, tmp_path: Path) -> None:
    """토큰의 요청까지 모든 요청이 따라가지 않는다. 옮겨 간 주소의 답은 읽지 않는다."""
    moved = Reply(status=302, location="https://example.invalid/other")
    code, wire, _ = run(*WATCH, "--minutes", "0", replies=broker(fills=moved))
    assert code == 0
    assert {o.get("allow_redirects") for _, _, o in wire.calls} == {False}
    kept = _kept(tmp_path)
    assert kept[0]["response"]["status"] == 302
    assert [k["error"] for k in kept if k.get("name") == "fills"] == ["APIError"] * 2
    token = broker(token=Reply(status=307, location="https://example.invalid/other"))
    code, wire, _ = run(*WATCH, "--minutes", "0", replies=token)
    assert (code, len(wire.calls)) == (1, 1)


def test_the_gate_reads_the_table_of_the_product() -> None:
    table = [
        value
        for value in vars(kis_overseas).values()
        if isinstance(value, kis_overseas.OverseasQuery)
    ]
    assert len(table) == 7
    assert tool.READS == {LIVE + query.path: query for query in table}
    assert {q.name for q in table} <= {q.name for q in probe.QUERIES}


def session_sites(sources: dict[str, str]) -> dict[str, set[str]]:
    """세션의 요청의 방법마다 그것을 부르는 함수. 세션을 넘겨주는 함수도 센다."""
    found: dict[str, set[str]] = {}
    verbs = {"post", "put", "patch", "delete", "request", "ws_connect", "get"}
    for source in sources.values():
        for node, owner in _walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func)
            if called.endswith("_session." + (verb := called.rsplit(".", 1)[-1])):
                if verb in verbs:
                    found.setdefault(verb, set()).add(owner)
            if any(ast.unparse(arg) == "self._session" for arg in node.args):
                found.setdefault("passed", set()).add(owner)
    return found


def test_the_product_posts_from_two_places() -> None:
    """관문 밖에서 세션을 쓰는 것은 토큰의 발급과 종목 파일의 받기 둘이다."""
    names = [one.__name__ for one in KISOverseasAdapter.__mro__]
    assert names[:3] == ["KISOverseasAdapter", "KISBaseAdapter", "BrokerAdapter"]
    base = Path(kis.__file__).read_text("utf-8")
    parents = base.split("class KISDomesticAdapter")[0]
    sources = {
        "kis.py": parents,
        "base.py": Path(sys.modules[BrokerAdapter.__module__].__file__ or "").read_text(
            "utf-8"
        ),
        "kis_overseas.py": Path(kis_overseas.__file__).read_text("utf-8"),
    }
    assert session_sites(sources) == {
        "post": {"KISBaseAdapter._issue_token", "KISBaseAdapter._send_http"},
        "get": {"KISBaseAdapter._send_http"},
        "passed": {"KISOverseasAdapter._fetch"},
    }
    more = "class A:\n    async def b(self):\n        await self._session.post('x')\n"
    assert session_sites({"a": more}) == {"post": {"A.b"}}


# ── T5 키와 확인 ────────────────────────────────────────────────────────────


@in_one_test("missing", ["confirm", *list(KEYS)[:3], "every key"])
def test_without_a_key_or_the_confirmation_nothing_is_asked(
    missing: str, run: Run, tmp_path: Path
) -> None:
    argv = WATCH[:1] if missing == "confirm" else WATCH
    keys = {k: v for k, v in KEYS.items() if missing not in (k, "every key")}
    code, wire, said = run(*argv, "--minutes", "0", keys=keys, place=tmp_path)
    assert (code, wire.calls) == (2, [])
    assert not (tmp_path / "out").exists()
    assert not any(secret in said for secret in SECRETS)


def _shortened(option: str) -> list[str]:
    """그 인자를 뒤에서부터 줄인 모든 꼴."""
    return [option[:length] for length in range(3, len(option))]


def test_a_shortened_confirmation_is_no_confirmation(run: Run, tmp_path: Path) -> None:
    """앞머리 전부에서 끝의 값이 2이고 나간 요청이 없다. 온전한 꼴만 묻는다."""
    passed = []
    for short in _shortened(WATCH[1]):
        with pytest.raises(SystemExit) as ended:
            passed.append((short, run("watch", short, "--minutes", "0")))
        assert ended.value.code == 2, short
    assert (passed, (tmp_path / "out").exists()) == ([], False)
    assert run(*WATCH, "--minutes", "0")[0] == 0


@in_one_test(
    ("option", "value"),
    [("--minutes", "0"), ("--interval", "60"), ("--days", "1"), ("--json", "")],
)
def test_no_other_option_is_shortened(option: str, value: str, run: Run) -> None:
    head = ("steps",) if option == "--json" else WATCH
    for short in _shortened(option):
        with pytest.raises(SystemExit) as ended:
            run(*head, short, *filter(None, [value]))
        assert ended.value.code == 2, short


def test_a_shortened_place_is_refused(tmp_path: Path) -> None:
    for short in _shortened("--out"):
        with pytest.raises(SystemExit) as ended:
            tool.main([*WATCH, short, str(tmp_path)])
        assert ended.value.code == 2, short


def test_a_place_inside_a_repository_is_refused(run: Run, tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    code, wire, _ = run(*WATCH, "--minutes", "0")
    assert (code, wire.calls) == (2, [])


# ── watch ───────────────────────────────────────────────────────────────────


@in_one_test(
    ("at", "ends"),
    [
        (datetime(2026, 12, 28, 14, 59, tzinfo=UTC), ["20261228"]),
        (datetime(2026, 12, 28, 15, 0, tzinfo=UTC), ["20261229", "20261228"]),
        (datetime(2026, 12, 29, 4, 59, tzinfo=UTC), ["20261229", "20261228"]),
        (datetime(2026, 12, 29, 5, 0, tzinfo=UTC), ["20261229"]),
    ],
    ids=["before", "korean_midnight", "late", "local_midnight"],
)
def test_the_history_is_asked_to_the_two_todays(
    at: datetime, ends: list[str], run: Run, tmp_path: Path
) -> None:
    """한국의 오늘까지 먼저 묻는다. 그 뒤에 현지의 오늘까지 물어 없어야 잘린 것이다."""
    code, wire, _ = run(*WATCH, "--minutes", "0", "--days", "3", at=at, place=tmp_path)
    assert code == 0
    asked = [o["params"] for _, url, o in wire.calls if url.endswith(FILLS_PATH)]
    assert [one["ORD_END_DT"] for one in asked] == ends
    assert {one["ORD_STRT_DT"] for one in asked} == {f"202612{25 + (at.hour == 5)}"}
    kept = [one["request"] for one in _kept(tmp_path) if "request" in one]
    assert [
        one["params"]["ORD_END_DT"] for one in kept if one["name"] == "fills"
    ] == ends


def test_every_round_reads_the_whole_account(run: Run, tmp_path: Path) -> None:
    code, wire, said = run(*WATCH, "--minutes", "2")
    assert code == 0 and said.count("받음") == 3
    posts = [url for method, url, _ in wire.calls if method == "POST"]
    assert posts == [TOKEN_URL] and wire.closed
    marks = [(one["name"], one["error"]) for one in _kept(tmp_path) if "name" in one]
    once = ["fills", "fills", "open-orders", "balance"]
    assert marks == [(name, "") for name in once] * 3
    asked = {one["request"]["name"] for one in _kept(tmp_path) if "request" in one}
    assert asked == {"fills", "open-orders", "balance", "price", "buyable"}


def test_a_failed_read_is_marked_with_its_answer(run: Run, tmp_path: Path) -> None:
    """오류가 되는 응답의 원문도 남고, 끝까지 되지 않은 조회는 그렇게 적는다."""
    refused = Reply.of({"rt_cd": "1", "msg_cd": "APBK0001", "msg1": "거부"})
    code, _, _ = run(*WATCH, "--minutes", "0", replies=broker(fills=refused))
    assert code == 0
    kept = _kept(tmp_path)
    assert kept[0]["response"]["body"]["msg_cd"] == "APBK0001"
    assert [one["error"] for one in kept if one.get("name") == "fills"] == [
        "APIError",
        "APIError",
    ]


NOT_JSON = b"<html></html>"
COUNTED: dict[str, Reply] = {
    "code": Reply.of({"rt_cd": "1", "msg_cd": "APBK0001", "msg1": "거부"}),
    "code in a 500": Reply.of({"rt_cd": "1", "msg_cd": "EGW00121"}, 500),
    "error_code": Reply.of({"error_code": "EGW00103"}),
    "error_code in a 500": Reply.of({"error_code": "EGW00103"}, 500),
    "no code": Reply.of({"rt_cd": "1"}),
    "bare 302": Reply(status=302, location="https://example.invalid/other"),
    "bare 401": Reply(status=401, chunks=(b"",)),
    "bare 403": Reply(status=403, chunks=(NOT_JSON,)),
    "not json": Reply(chunks=(NOT_JSON,)),
    "not an object": Reply(chunks=(b"[]",)),
    "empty": Reply(chunks=(b"",)),
}
"""연달은 실패로 세는 답. 나머지의 표는 ``OUTAGES`` 다."""


def test_the_answers_that_are_counted() -> None:
    """상태와 본문의 모든 짝. 성공, 잠깐의 오류의 코드, 코드 없는 5xx만 세지 않는다."""
    bodies: dict[str, tuple[dict[str, Any] | None, set[int]]] = {
        "ok": ({"rt_cd": "0", "msg_cd": "KIOK0510"}, {302, 401, 500, 503}),
        "ok without a code": ({"rt_cd": "0"}, {302, 401}),
        "refused": ({"rt_cd": "1", "msg_cd": "APBK0001"}, {200, 302, 401, 500, 503}),
        "error_code": ({"error_code": "EGW00103"}, {200, 302, 401, 500, 503}),
        "transient": ({"rt_cd": "1", "msg_cd": "EGW00201"}, set()),
        "no code": ({"rt_cd": "1"}, {200, 302, 401}),
        "not an object": (None, {200, 302, 401}),
    }
    for name, (payload, counted) in bodies.items():
        for status in (200, 302, 401, 500, 503):
            assert tool.refused(status, payload) is (status in counted), (name, status)


@in_one_test("name", list(COUNTED))
def test_rounds_that_all_fail_stop(name: str, run: Run) -> None:
    """세는 답 다섯에서 끝난다. 다시 묻는 답은 사이의 차단기의 거부만큼 더 돈다."""
    refused = COUNTED[name]
    answers = broker(fills=refused, opens=refused, balance=refused)
    code, _, said = run(*WATCH, "--minutes", "30", replies=answers)
    limit = probe.MAX_REPEATED_ERROR_ROUNDS
    assert code == 1 and limit <= said.count("실패\n") < 2 * limit


OUTAGES: dict[str, Reply] = {
    "connection": Reply(error=ConnectionResetError("끊겼다")),
    "timeout": Reply(error=TimeoutError()),
    "server error": Reply(status=503, chunks=(b"",)),
    "server page": Reply(status=502, chunks=(NOT_JSON,)),
    "cut body": Reply(body_error=aiohttp.ClientPayloadError("잘렸다")),
    "too many": Reply.of({"rt_cd": "1", "msg_cd": "EGW00201"}, 500),
}


@in_one_test("name", list(OUTAGES))
@in_one_test("seconds", [30, 250])
def test_an_outage_does_not_end_the_watch(name: str, seconds: int, run: Run) -> None:
    """간격 10초에서 장애 뒤에도 읽는다. 차단기의 거부도 세지 않는다."""
    seen: list[datetime] = []

    def answer(good: Answer) -> Callable[[dict[str, str]], Reply]:
        def reply(params: dict[str, str]) -> Reply:
            seen.append(clock.now(UTC))
            if (seen[-1] - seen[0]).total_seconds() < seconds:
                return OUTAGES[name]
            return good if isinstance(good, Reply) else good(params)

        return reply

    urls = [LIVE + p for p in (FILLS_PATH, OPEN_ORDERS_PATH, BALANCE_PATH)]
    good = broker()
    answers = {**good, **{url: answer(good[url]) for url in urls}}
    argv = (*WATCH, "--minutes", "8", "--interval", "10")
    code, _, said = run(*argv, replies=answers)
    assert code == 0
    assert said.count("읽기 ") == 49 and said.count("실패\n") > 0
    assert said.rstrip().endswith("받음")


def test_answers_that_refuse_are_counted_across_an_outage(
    run: Run, tmp_path: Path
) -> None:
    """코드가 있는 거부만 센다. 사이의 장애는 세지도 지우지도 않는다."""
    no = Reply.of({"rt_cd": "1", "msg_cd": "APBK0001", "msg1": "거부"})
    began: list[datetime] = []

    def answer(_: dict[str, str]) -> Reply:
        began.append(clock.now(UTC))
        minute = int((began[-1] - began[0]).total_seconds() // 60)
        return OUTAGES["server error"] if minute % 3 == 1 else no

    answers = broker(fills=answer, opens=answer, balance=answer)
    code, _, said = run(*WATCH, "--minutes", "60", replies=answers)
    marks = [one["error"] for one in _kept(tmp_path) if "name" in one]
    assert code == 1 and "받음" not in said
    assert said.count("실패\n") > probe.MAX_REPEATED_ERROR_ROUNDS
    assert len(marks) == 4 * said.count("실패\n")


def test_a_refused_token_ends_without_a_read(run: Run, tmp_path: Path) -> None:
    refused = Reply.of({"error_code": "EGW00103", "error_description": APP_KEY}, 403)
    code, wire, said = run(*WATCH, "--minutes", "0", replies=broker(token=refused))
    assert code == 1 and APP_KEY not in said
    assert [url for _, url, _ in wire.calls] == [TOKEN_URL]
    assert _kept(tmp_path) == []


def test_the_settings_and_the_database_are_not_read(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers = broker()
    opened: list[str] = []
    plain_io, plain_os = io.open, os.open

    def io_open(path: Any, *args: Any, **options: Any) -> Any:
        opened.append(str(path))
        return plain_io(path, *args, **options)

    def os_open(path: Any, *args: Any, **options: Any) -> int:
        opened.append(str(path))
        return plain_os(path, *args, **options)

    def connect(*_: Any, **__: Any) -> None:
        raise AssertionError("DB를 열었다")

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path / "settings"))
    monkeypatch.setattr(io, "open", io_open)
    monkeypatch.setattr("builtins.open", io_open)
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(sqlite3, "connect", connect)
    code, _, _ = run(*WATCH, "--minutes", "0", replies=answers)
    ours = [path for path in opened if "/dev/" not in path and "zoneinfo" not in path]
    assert code == 0 and len(ours) == 1
    assert ours[0].endswith("-live/reads.jsonl")


# ── T6 가림 ─────────────────────────────────────────────────────────────────


def _planted(name: str, value: str) -> dict[str, Answer]:
    """그 조회의 행과 본문의 모든 칸에 값을 심은 답. 없는 칸에는 남의 이름이다."""
    names = {"opens": "open-orders"}
    cells = dict.fromkeys(probe.RESPONSE_FIELDS[names.get(name, name)], value)
    body = {**cells, "rt_cd": "0", "unlisted_cell": STRANGER}
    key = "output1" if name == "balance" else "output"
    row = {**cells, "unlisted_cell": f"{STRANGER} {value}"}
    body[key] = row if name == "buyable" else [row]
    return broker(**{name: Reply.of(body, tr_cont="D")})


@in_one_test("name", ["fills", "opens", "balance", "buyable"])
def test_no_planted_value_is_shown_or_kept(name: str, run: Run, tmp_path: Path) -> None:
    for secret in SECRETS:
        _, _, said = run(
            *WATCH, "--minutes", "0", replies=_planted(name, secret), place=tmp_path
        )
        assert "읽기 1" in said
    paths = [path for path in (tmp_path / "out").rglob("*") if path.is_file()]
    text = "".join(path.read_text("utf-8") for path in paths)
    assert len(paths) >= 1 and "[가림:" in text
    plain = json.dumps(_kept(tmp_path), ensure_ascii=False)
    for secret in (*SECRETS, STRANGER):
        assert secret not in text + plain, secret


def test_the_product_logs_nothing_to_the_screen(
    run: Run, caplog: pytest.LogCaptureFixture
) -> None:
    """제품의 경고에는 보유의 종목과 주문번호가 든다. 끝나면 로그를 되돌린다."""
    broken = _rows([fill_row("0000000077", 1, 2)])
    unlisted = _rows([holding_row("ZZZZ")], "output1")
    answers = broker(fills=broken, balance=unlisted)
    _, _, said = run(*WATCH, "--minutes", "0", replies=answers)
    assert "0000000077" not in said and "ZZZZ" not in said
    assert caplog.records == []
    assert logging.root.manager.disable == logging.NOTSET


def test_a_value_the_last_gate_finds_stops_the_run(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """가림이 놓친 값은 저장의 관문이 멈춘다. 다시 묻지 않는다."""
    monkeypatch.setattr(probe.Redactor, "body", lambda _, payload, __: payload)
    code, wire, said = run(*WATCH, "--minutes", "0", replies=_planted("fills", CANO))
    assert code == 1 and CANO not in said
    assert len([url for _, url, _ in wire.calls if url.endswith(FILLS_PATH)]) == 1


# ── steps ───────────────────────────────────────────────────────────────────


def _answers(stood: set[str]) -> dict[str, Any]:
    verdicts = proofs.Verdict
    every = {*proofs.JUDGED, *proofs.LIVE_ITEMS}
    return dict.fromkeys(every, verdicts.VAGUE) | dict.fromkeys(stood, verdicts.STOOD)


def test_the_menu_is_read_from_the_judgement(monkeypatch: pytest.MonkeyPatch) -> None:
    menu = tool.steps()["menu"]
    assert [one["opens"] for one in menu] == [proofs.LIVE, *proofs.FEATURES]
    for one in menu:
        listed = {HistoryProof[name] for name in one["proofs"]}
        day, *items = one["items"]
        assert day == proofs.DAY
        assert one["opens"] in proofs.opened(listed, _answers({*items}), [])
        for less in listed:
            fewer = proofs.opened(listed - {less}, _answers({*items}), [])
            assert one["opens"] not in fewer
        for less in items:
            left = _answers({*items} - {less})
            assert proofs.opened(listed, left, []) == set()
    added = {"새 기능": ({HistoryProof.FILLS_FINAL}, ("a", "b"))}
    monkeypatch.setattr(tool.proofs, "FEATURES", {**proofs.FEATURES, **added})
    assert tool.steps()["menu"][-1]["opens"] == "새 기능"


def test_steps_says_the_short_inspection_and_asks_nobody(run: Run) -> None:
    code, wire, text = run("steps", keys={})
    assert (code, wire.calls) == (0, [])
    code, wire, told = run("steps", "--json", keys={})
    assert (code, wire.calls, json.loads(told)) == (0, [], tool.steps())
    assert "점검은 정규장에서만 한다" in SPEC.read_text("utf-8")
    assert "정규장 가운데 한 자리에서 한 번 한다" in text
    assert "주문 셋과 취소 하나이고 모두 1주다" in text
    assert "한국의 자정 뒤를 권한다. 같은 주문으로 날짜의 기준(A1)도" in text
    assert "자정 뒤에 하면 같은 주문으로 A1도 답이 나오므로" in SPEC.read_text("utf-8")
    for gone in ("프리장", "애프터장", "채번", "NUMBER_ONCE가"):
        assert gone not in text
    for one in tool.steps()["menu"]:
        assert f"- {one['opens']}: {', '.join(one['proofs'] + one['items'])}" in text


def test_steps_leaves_nothing_of_the_orders_to_a_person(run: Run) -> None:
    """보낸 것에서 채우는 다섯 항목은 도구가 채운다."""
    items = tool.steps()["items"]
    for item in ("A2", "A3", "A4", "A6", "A10"):
        assert items[item] == {"by": "도구", "cells": {}}
    text = run("steps", keys={})[2]
    assert "뒤의 PR" not in text and "아직 없다" not in text
    assert "아직 없다(#4031)" in SPEC.read_text("utf-8")


def test_the_tool_imports_the_adapter_and_the_clock_only() -> None:
    tree = ast.parse((ROOT / "scripts/inspect_kis_overseas.py").read_text("utf-8"))
    found = {
        f"{node.module}.{name.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and str(node.module).startswith("ante")
        for name in node.names
    }
    plain = [n for n in ast.walk(tree) if isinstance(n, ast.Import)]
    names = set(itertools.chain(*([a.name for a in n.names] for n in plain)))
    assert found == {"ante.broker.kis_overseas", "ante.core.clock"}
    assert not {name for name in names if name.startswith("ante")}
