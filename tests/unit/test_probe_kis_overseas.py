"""해외 주식의 읽기 전용 조회 스크립트가 조회만 부르고 값을 가린다 (#3850).

모든 요청은 127.0.0.1의 가짜 서버로만 간다. loopback 밖의 연결은 가드가 막고
기록하며, 기록이 남으면 테스트가 실패한다. 키와 계좌번호와 이름은 전부 가짜다.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import importlib.util
import ipaddress
import json
import logging
import re
import socket
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "probe_kis_overseas.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("probe_kis_overseas", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load()

# ── 심는 값 (서로 다른 표지) ────────────────────────────────────────────────

CANO = "71839264"
PRODUCT = "57"
HOLDER = "표길순"
APP_KEY = "PSfakeAPPKEYcanary+/0001aaaaBBBBcccc"
APP_SECRET = "SECRETcanary/fake+0002==" + "xYz9" * 20 + "=="
TOKEN = "eyJ0TOKENcanary.fake-0003." + "qWe7" * 30
APPROVAL_KEY = "approval-canary-fake-0004-zzzz"
STRANGER = "명세밖사람"
CONFIRM = "--server-stopped-or-separate-key"

_SECRETS = (HOLDER, APP_KEY, APP_SECRET, TOKEN, APPROVAL_KEY, STRANGER)
_ACCOUNT_FORMS = (
    CANO,
    CANO + PRODUCT,
    f"{CANO}-{PRODUCT}",
    f"{CANO}^{PRODUCT}^^20261226",
    "7183-9264-57",
    "718 392 64 57",
)


def _forms(value: str) -> set[str]:
    escaped = json.dumps(value)[1:-1]
    return {
        value,
        escaped,
        escaped.replace("\\", "\\\\"),
        value.replace("/", "\\/"),
        quote(value),
        quote(value, safe=""),
    }


def assert_clean(text: str, where: str) -> None:
    for secret in _SECRETS:
        for form in _forms(secret):
            assert form not in text, f"{where}에 가릴 값이 있다"
    assert CANO not in re.sub(r"[^0-9A-Za-z]", "", text), f"{where}에 계좌번호가 있다"
    for chunk in ("canary", "CANARY", "표길", "길순"):
        assert chunk not in text, f"{where}에 가릴 값의 조각이 있다"


# ── loopback 가드 ───────────────────────────────────────────────────────────


def _is_loopback(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode()
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def blocked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """loopback 밖의 연결과 이름 풀이를 막고 기록한다."""
    seen: list[str] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def check(kind: str, host: Any) -> None:
        if not _is_loopback(host):
            seen.append(f"{kind} {host!r}")
            raise OSError("loopback 밖의 연결을 막았다")

    def connect(self: socket.socket, address: Any) -> None:
        if self.family != socket.AF_UNIX:
            check("connect", address[0])
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        if self.family != socket.AF_UNIX:
            check("connect_ex", address[0])
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        check("getaddrinfo", host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield seen
    assert seen == [], "loopback 밖으로 나가려 했다"


def test_guard_blocks_everything_outside_loopback(blocked: list[str]) -> None:
    with socket.socket() as sock:
        with pytest.raises(OSError, match="막았다"):
            sock.connect(("192.0.2.1", 443))
        with pytest.raises(OSError, match="막았다"):
            sock.connect_ex(("192.0.2.1", 443))
    with pytest.raises(OSError, match="막았다"):
        socket.getaddrinfo("example.invalid", 443)

    async def through_aiohttp() -> None:
        async with aiohttp.ClientSession() as session:
            await session.get("http://example.invalid/")

    with pytest.raises((aiohttp.ClientError, OSError)):
        asyncio.run(through_aiohttp())
    assert len(blocked) == 4
    blocked.clear()


# ── 가짜 서버와 가짜 시계 ────────────────────────────────────────────────────


class Clock:
    """기다림이 시각만 앞으로 돌리는 시계."""

    def __init__(self) -> None:
        self.elapsed = 1000.0
        self.start = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return self.elapsed

    def utcnow(self) -> datetime:
        return self.start + timedelta(seconds=self.elapsed - 1000.0)

    async def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.elapsed += seconds


class Seen:
    def __init__(self, request: web.Request, at: float) -> None:
        self.method = request.method
        self.path = request.path
        self.tr_id = request.headers.get("tr_id", "")
        self.tr_cont = request.headers.get("tr_cont", "")
        self.query = dict(request.query)
        self.raw = request.raw_path
        self.at = at


Handler = Callable[[web.Request], Any]


class FakeBroker:
    """별도 스레드의 가짜 증권사. 경로의 끝마다 응답을 바꿔 끼운다."""

    def __init__(self) -> None:
        self.port = 0
        self.clock = Clock()
        self.seen: list[Seen] = []
        self.handlers: dict[str, Handler] = {}
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._runner: web.AppRunner | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start())
        self._ready.set()
        self._loop.run_forever()

    async def _start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.seen.append(Seen(request, self.clock.monotonic()))
        name = request.path.rsplit("/", 1)[-1]
        result = self.handlers.get(name, _default)(request)
        if asyncio.iscoroutine(result):
            result = await result
        assert isinstance(result, web.StreamResponse)
        return result

    def start(self) -> None:
        self._thread.start()
        assert self._ready.wait(10)

    def stop(self) -> None:
        assert self._runner is not None
        done = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop)
        done.result(20)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()

    def queries(self) -> list[Seen]:
        return [seen for seen in self.seen if seen.path != "/oauth2/tokenP"]


def _default(request: web.Request) -> web.Response:
    if request.path == "/oauth2/tokenP":
        return web.json_response({"access_token": TOKEN, "token_type": "Bearer"})
    body: dict[str, Any] = {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "정상"}
    if request.path.endswith("/price"):
        body["output"] = {"last": "201.5000", "tvol": "10"}
    return web.json_response(body)


def raw_json(text: str, **headers: str) -> Handler:
    return lambda _: web.Response(
        text=text, content_type="application/json", headers=headers
    )


@pytest.fixture(scope="module")
def _server() -> Iterator[FakeBroker]:
    server = FakeBroker()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def broker(
    _server: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> FakeBroker:
    _server.seen = []
    _server.handlers = {}
    clock = _server.clock = Clock()
    for env in probe.BASE_URLS:
        monkeypatch.setitem(probe.BASE_URLS, env, f"http://127.0.0.1:{_server.port}")
    monkeypatch.setattr(probe, "_monotonic", clock.monotonic)
    monkeypatch.setattr(probe, "_sleep", clock.sleep)
    monkeypatch.setattr(probe, "_utcnow", clock.utcnow)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONASYNCIODEBUG", "1")
    monkeypatch.setenv("KIS_PROBE_APP_KEY", APP_KEY)
    monkeypatch.setenv("KIS_PROBE_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("KIS_PROBE_ACCOUNT_NO", f"{CANO}-{PRODUCT}")
    monkeypatch.setenv("KIS_PROBE_HOLDER_NAME", HOLDER)
    return _server


class Result:
    def __init__(self, code: int, out: str, err: str, logs: str, base: Path) -> None:
        self.code = code
        self.out = out
        self.err = err
        self.logs = logs
        self.files = {p.name: p for p in sorted(base.rglob("*")) if p.is_file()}
        self.dirs = [p for p in sorted(base.rglob("*")) if p.is_dir()]

    def text(self, name: str) -> str:
        return self.files[name].read_text(encoding="utf-8")

    def json(self, name: str) -> Any:
        return json.loads(self.text(name))

    def body(self, name: str, page: int = 0) -> Any:
        return self.json(name)[page]["response"]["body"]

    def assert_clean(self) -> None:
        assert_clean(self.out, "표준 출력")
        assert_clean(self.err, "표준 오류")
        assert_clean(self.logs, "로그")
        for path in [*self.files.values(), *self.dirs]:
            assert_clean(path.name, "파일의 이름")
        for name in self.files:
            assert_clean(self.text(name), name)


Go = Callable[..., Result]


@pytest.fixture
def go(
    broker: FakeBroker,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> Go:
    """명령을 한 번 돌리고 남은 것 전부를 모은다."""

    def run(*args: str, env: str = "live", confirm: bool = True) -> Result:
        base = tmp_path / "out"
        argv = ["--env", env, "--out", str(base), *args]
        with caplog.at_level(logging.DEBUG):
            code = probe.main([*argv, CONFIRM] if confirm else argv)
        out, err = capfd.readouterr()
        logs = "\n".join(
            f"{logging.Formatter().format(record)} {record.args!r}"
            for record in caplog.records
        )
        return Result(code, out, err, logs, base)

    return run


# ── T1 표 ───────────────────────────────────────────────────────────────────

_PRICE_ROOT = "/uapi/overseas-price/v1/quotations/"
_TRADING_ROOT = "/uapi/overseas-stock/v1/trading/"
_EXPECTED_ROWS = {
    "price": (_PRICE_ROOT + "price", "HHDFS00000300", "HHDFS00000300"),
    "asking": (_PRICE_ROOT + "inquire-asking-price", "HHDFS76200100", None),
    "daily": (_PRICE_ROOT + "dailyprice", "HHDFS76240000", "HHDFS76240000"),
    "minutes": (_PRICE_ROOT + "inquire-time-itemchartprice", "HHDFS76950200", None),
    "balance": (_TRADING_ROOT + "inquire-balance", "TTTS3012R", "VTTS3012R"),
    "present-balance": (
        _TRADING_ROOT + "inquire-present-balance",
        "CTRP6504R",
        "VTRP6504R",
    ),
    "buyable": (_TRADING_ROOT + "inquire-psamount", "TTTS3007R", "VTTS3007R"),
    "fills": (_TRADING_ROOT + "inquire-ccnl", "TTTS3035R", "VTTS3035R"),
    "open-orders": (_TRADING_ROOT + "inquire-nccs", "TTTS3018R", None),
}
_ACCOUNT_PARAMS = {"CANO": CANO, "ACNT_PRDT_CD": PRODUCT}
_CTX = {"CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}
_QUOTE_PARAMS = {"AUTH": "", "EXCD": "NYS", "SYMB": "BRK/B"}
_FILLS_PARAMS = {
    **_ACCOUNT_PARAMS,
    "PDNO": "%",
    "ORD_STRT_DT": "20261126",
    "ORD_END_DT": "20261226",
    "SLL_BUY_DVSN": "00",
    "CCLD_NCCS_DVSN": "00",
    "OVRS_EXCG_CD": "NASD",
    "SORT_SQN": "DS",
    "ORD_DT": "",
    "ORD_GNO_BRNO": "",
    "ODNO": "",
    **_CTX,
}
_EXPECTED_PARAMS: dict[str, dict[str, str]] = {
    "price": _QUOTE_PARAMS,
    "asking": _QUOTE_PARAMS,
    "daily": {**_QUOTE_PARAMS, "GUBN": "0", "BYMD": "", "MODP": "0"},
    "minutes": {
        **_QUOTE_PARAMS,
        "NMIN": "5",
        "PINC": "1",
        "NEXT": "",
        "NREC": "120",
        "FILL": "",
        "KEYB": "",
    },
    "balance": {
        **_ACCOUNT_PARAMS,
        "OVRS_EXCG_CD": "NASD",
        "TR_CRCY_CD": "USD",
        **_CTX,
    },
    "present-balance": {
        **_ACCOUNT_PARAMS,
        "WCRC_FRCR_DVSN_CD": "02",
        "NATN_CD": "840",
        "TR_MKET_CD": "00",
        "INQR_DVSN_CD": "00",
    },
    "buyable": {
        **_ACCOUNT_PARAMS,
        "OVRS_EXCG_CD": "NYSE",
        "OVRS_ORD_UNPR": "201.5000",
        "ITEM_CD": "BRK/B",
    },
    "fills": _FILLS_PARAMS,
    "open-orders": {
        **_ACCOUNT_PARAMS,
        "OVRS_EXCG_CD": "NASD",
        "SORT_SQN": "DS",
        **_CTX,
    },
}
_FORBIDDEN_PATH = re.compile(r"order|rvsecncl|resv|daytime")
_READ_ONLY_TR = re.compile(r"HHDFS\d{8}|[A-Z]{4}\d{4}R")


def table_problems(rows: Any) -> list[str]:
    """표에서 조회가 아닌 것으로 읽히는 줄."""
    problems = []
    for row in rows:
        if _FORBIDDEN_PATH.search(row.path):
            problems.append(f"경로 {row.path}")
        for tr_id in (row.live_tr_id, row.paper_tr_id):
            if tr_id is not None and not _READ_ONLY_TR.fullmatch(tr_id):
                problems.append(f"거래 코드 {tr_id}")
    return problems


class TestTable:
    def test_rows_are_exactly_the_nine_queries(self) -> None:
        rows = {q.name: (q.path, q.live_tr_id, q.paper_tr_id) for q in probe.QUERIES}
        assert rows == _EXPECTED_ROWS
        assert len(probe.QUERIES) == 9
        assert table_problems(probe.QUERIES) == []

    def test_flags_and_addresses(self) -> None:
        account = {q.name for q in probe.QUERIES if q.account}
        paged = {q.name for q in probe.QUERIES if q.paged}
        assert account == set(_EXPECTED_ROWS) - {"price", "asking", "daily", "minutes"}
        assert paged == {"balance", "fills", "open-orders"}
        assert set(probe.RESPONSE_FIELDS) == account
        assert probe.BASE_URLS == {
            "live": "https://openapi.koreainvestment.com:9443",
            "paper": "https://openapivts.koreainvestment.com:29443",
        }

    @pytest.mark.parametrize(
        ("path", "tr_id"),
        [
            ("order", "TTTT1002U"),
            ("order-rvsecncl", "TTTT1004U"),
            ("order-resv", "TTTT3014U"),
            ("daytime-order", "TTTS6036U"),
            ("inquire-balance", "TTTT1002U"),
        ],
    )
    def test_check_catches_an_order_row(self, path: str, tr_id: str) -> None:
        bad = probe.Query("bad", "", _TRADING_ROOT + path, tr_id, None, {})
        assert table_problems([*probe.QUERIES, bad]) != []


# ── T2 소스의 구조 ──────────────────────────────────────────────────────────

_ALLOWED_IMPORTS = {
    "__future__",
    "aiohttp",
    "argparse",
    "asyncio",
    "collections",
    "dataclasses",
    "datetime",
    "json",
    "os",
    "pathlib",
    "re",
    "sys",
    "time",
    "typing",
    "unicodedata",
    "zoneinfo",
}
_AIOHTTP_NAMES = {"ClientError", "ClientSession", "ClientTimeout"}
_FORBIDDEN_CALLS = {
    "__import__",
    "create_connection",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "delete",
    "eval",
    "exec",
    "getattr",
    "globals",
    "head",
    "import_module",
    "input",
    "open_connection",
    "open_unix_connection",
    "options",
    "patch",
    "popen",
    "put",
    "read_bytes",
    "read_text",
    "request",
    "setattr",
    "system",
    "vars",
    "ws_connect",
}
_OS_NAMES = {
    "environ",
    "open",
    "fdopen",
    "write",
    "close",
    "O_WRONLY",
    "O_CREAT",
    "O_EXCL",
}
_API_TEXT = re.compile(r"/uapi|\bHHDFS\d{8}\b|\b[A-Z]{4}\d{4}[A-Z]\b|\bwss?://")
_ENV_NAMES = [
    "KIS_PROBE_APP_KEY",
    "KIS_PROBE_APP_SECRET",
    "KIS_PROBE_ACCOUNT_NO",
    "KIS_PROBE_HOLDER_NAME",
]


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    return node.func.attr if isinstance(node.func, ast.Attribute) else "?"


def _import_problems(tree: ast.Module) -> list[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
            if any(alias.asname for alias in node.names):
                names.add("별명")
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "상대").split(".")[0])
            if (node.module or "").split(".")[0] in ("aiohttp", "os", "asyncio"):
                names.add("이름만 가져옴")
    return [f"import {name}" for name in sorted(names - _ALLOWED_IMPORTS)]


def _transport_problems(tree: ast.Module) -> list[str]:
    sent: list[tuple[str, list[str], list[str]]] = []
    built: list[str] = []
    session_uses = 0
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            owner = ast.unparse(node.value)
            if node.attr == "_session":
                session_uses += 1
            if owner == "session" and node.attr != "_retry_connection":
                problems.append(f"세션을 직접 쓴다: {node.attr}")
            if owner == "aiohttp" and node.attr not in _AIOHTTP_NAMES:
                problems.append(f"aiohttp.{node.attr}")
            if owner == "os" and node.attr not in _OS_NAMES:
                problems.append(f"os.{node.attr}")
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name in _FORBIDDEN_CALLS or (
            name in ("open", "compile") and isinstance(node.func, ast.Name)
        ):
            problems.append(f"호출 {name}")
        if ast.unparse(node.func).startswith("self._session."):
            keywords = [
                f"{k.arg}={ast.unparse(k.value)}"
                if k.arg == "allow_redirects"
                else str(k.arg)
                for k in node.keywords
            ]
            sent.append((name, [ast.unparse(a) for a in node.args], sorted(keywords)))
        if ast.unparse(node.func).startswith("aiohttp."):
            built.append(ast.unparse(node))
    expected = [
        (
            "get",
            ["BASE_URLS[self._env] + query.path"],
            ["allow_redirects=False", "headers", "params"],
        ),
        (
            "post",
            ["BASE_URLS[self._env] + TOKEN_PATH"],
            ["allow_redirects=False", "json"],
        ),
    ]
    if sorted(sent) != expected:
        problems.append(f"전송 {sorted(sent)}")
    if session_uses != 3:
        problems.append(f"세션의 자리 {session_uses}")
    if sorted(built) != [
        "aiohttp.ClientSession(timeout=timeout)",
        "aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)",
    ]:
        problems.append(f"세션을 만드는 꼴 {built}")
    return problems


def _constant_problems(tree: ast.Module) -> list[str]:
    in_table: set[int] = set()
    assigned: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "QUERIES":
            in_table = {id(child) for child in ast.walk(node)}
        if isinstance(node, ast.Assign):
            assigned[ast.unparse(node.targets[0])] = ast.unparse(node.value)
    problems = []
    urls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) not in in_table and _API_TEXT.search(node.value):
            problems.append(f"표 밖의 문자열 {node.value[:40]}")
        if "://" in node.value:
            urls.append(node.value)
    if sorted(urls) != [
        "https://openapi.koreainvestment.com:9443",
        "https://openapivts.koreainvestment.com:29443",
    ]:
        problems.append(f"주소 {urls}")
    if assigned.get("TOKEN_PATH") != "'/oauth2/tokenP'":
        problems.append("토큰의 경로")
    environment = [
        value.strip("'") for name, value in assigned.items() if name.startswith("ENV_")
    ]
    if environment != _ENV_NAMES:
        problems.append(f"환경 변수 {environment}")
    text = ast.unparse(tree)
    if text.count("os.environ") != 1 or "os.environ.get(name, '')" not in text:
        problems.append("환경 변수를 읽는 자리")
    arguments = {
        ast.unparse(node.args[0])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == "_env"
    }
    if arguments != {"name", "ENV_HOLDER_NAME"}:
        problems.append(f"환경 변수의 이름 {arguments}")
    return problems


def structure_problems(source: str) -> list[str]:
    tree = ast.parse(source)
    return [
        *_import_problems(tree),
        *_transport_problems(tree),
        *_constant_problems(tree),
    ]


_STRUCTURE_MUTATIONS = {
    "ante를 import한다": ("import aiohttp\n", "import aiohttp\nimport ante\n"),
    "다른 HTTP 모듈": ("import aiohttp\n", "import aiohttp\nimport urllib.request\n"),
    "함수 안의 subprocess": (
        "    redactor = Redactor()\n",
        "    redactor = Redactor()\n    import subprocess\n",
    ),
    "aiohttp의 다른 문": (
        "    redactor = Redactor()\n",
        "    redactor = Redactor()\n    aiohttp.request('GET', '')\n",
    ),
    "두 번째 post": (
        "            await client.issue_token()\n",
        "            await client.issue_token()\n            await session.post('x')\n",
    ),
    "전송 함수 안의 두 번째 get": (
        "        payload = parse_object(raw)\n",
        "        payload = parse_object(raw)\n        self._session.get('x')\n",
    ),
    "웹소켓": (
        "        payload = parse_object(raw)\n",
        "        payload = parse_object(raw)\n        self._session.ws_connect('x')\n",
    ),
    "조회를 post로": ("self._session.get(", "self._session.post("),
    "리다이렉트를 따라간다": (
        "                headers=headers,\n                allow_redirects=False,\n",
        "                headers=headers,\n",
    ),
    "TLS 검증을 끈 세션": (
        "aiohttp.ClientSession(timeout=timeout)",
        "aiohttp.ClientSession(timeout=timeout, connector=None)",
    ),
    "TLS 검증을 끈 전송": (
        "                headers=headers,\n",
        "                headers=headers,\n                ssl=False,\n",
    ),
    "프록시의 환경 변수를 따른다": (
        "aiohttp.ClientSession(timeout=timeout)",
        "aiohttp.ClientSession(timeout=timeout, trust_env=True)",
    ),
    "전송에 프록시를 준다": (
        "                headers=headers,\n",
        "                headers=headers,\n                proxy='http://127.0.0.1',\n",
    ),
    "인자를 풀어서 넘긴다": (
        "                headers=headers,\n",
        "                headers=headers,\n                **{},\n",
    ),
    "표 밖의 경로": (
        'TOKEN_PATH = "/oauth2/tokenP"\n',
        'TOKEN_PATH = "/oauth2/tokenP"\nX = "/uapi/overseas-stock/v1/trading/order"\n',
    ),
    "표 밖의 거래 코드": (
        'TOKEN_PATH = "/oauth2/tokenP"\n',
        'TOKEN_PATH = "/oauth2/tokenP"\nX = "TTTT1002U"\n',
    ),
    "평문 주소": ('"https://openapi.', '"http://openapi.'),
    "다른 환경 변수": ('"KIS_PROBE_APP_KEY"', '"KIS_APP_KEY"'),
    "환경 변수를 더 읽는다": ("_env(ENV_HOLDER_NAME)", "_env('HOME')"),
    "파일을 읽는다": (
        "    redactor = Redactor()\n",
        "    redactor = Redactor()\n    open('x')\n",
    ),
}


class TestStructure:
    def test_script_has_no_problem(self) -> None:
        assert structure_problems(SCRIPT.read_text(encoding="utf-8")) == []

    @pytest.mark.parametrize("name", _STRUCTURE_MUTATIONS)
    def test_check_catches_a_mutation(self, name: str) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        old, new = _STRUCTURE_MUTATIONS[name]
        assert source.count(old) == 1
        assert structure_problems(source.replace(old, new)) != []


# ── 명령줄 인자의 집합 ──────────────────────────────────────────────────────


class TestArguments:
    def test_the_set_is_closed(self) -> None:
        actions = {
            tuple(action.option_strings): action.choices and tuple(action.choices)
            for action in probe.build_parser()._actions
        }
        assert actions == {
            ("-h", "--help"): None,
            ("--env",): ("paper", "live"),
            (CONFIRM,): None,
            ("--query",): tuple(_EXPECTED_ROWS),
            ("--exchange",): ("NAS", "NYS", "AMS"),
            ("--symbol",): None,
            ("--watch-minutes",): None,
            ("--interval",): None,
            ("--out",): None,
        }

    @pytest.mark.parametrize("symbol", ["AAPL", "BRK/B", "BF.B", "T"])
    def test_symbol_accepts(self, symbol: str) -> None:
        args = probe.build_parser().parse_args(["--env", "live", "--symbol", symbol])
        assert args.symbol == symbol

    @pytest.mark.parametrize(
        "args",
        [
            ["--symbol", CANO],
            ["--symbol", "AAPL&TR=1"],
            ["--symbol", "../order"],
            ["--symbol", "AAPL\n"],
            ["--exchange", "BAQ"],
            ["--query", "order"],
            ["--interval", "9"],
            ["--watch-minutes", "841"],
            ["--watch-minutes", "0"],
            ["--app-key", APP_KEY],
            [APP_SECRET],
            ["--quer", "price"],
        ],
    )
    def test_refuses_without_echo_or_request(
        self, args: list[str], go: Go, broker: FakeBroker, capfd: Any
    ) -> None:
        with pytest.raises(SystemExit) as caught:
            go(*args)
        assert caught.value.code == 2
        out, err = capfd.readouterr()
        assert "인자가 맞지 않습니다" in err
        assert_clean(out + err, "출력")
        assert broker.seen == []

    def test_env_has_no_default(self, capfd: Any) -> None:
        with pytest.raises(SystemExit):
            probe.main([CONFIRM])
        assert "--env" in capfd.readouterr().err

    @pytest.mark.parametrize("extra", [[], ["--watch-minutes", "5"]])
    def test_without_confirmation_nothing_is_sent(
        self, extra: list[str], go: Go, broker: FakeBroker
    ) -> None:
        refused = go(*extra, confirm=False)
        assert refused.code == 2
        assert CONFIRM in refused.err
        assert "토큰" in refused.err
        assert broker.seen == []
        assert refused.dirs == []
        assert go("--query", "price").code == 0
        assert len(broker.seen) == 2

    def test_watch_takes_quotes_only(self, go: Go, broker: FakeBroker) -> None:
        assert go("--watch-minutes", "5", "--query", "balance").code == 2
        assert broker.seen == []

    def test_only_unsupported_query_sends_nothing(
        self, go: Go, broker: FakeBroker
    ) -> None:
        assert go("--query", "asking", env="paper").code == 2
        assert broker.seen == []


# ── T3 실제로 나간 요청 ─────────────────────────────────────────────────────


class TestSentRequests:
    @pytest.mark.parametrize("env", ["live", "paper"])
    def test_one_run_sends_the_table_and_one_token(
        self, env: str, go: Go, broker: FakeBroker
    ) -> None:
        result = go("--exchange", "NYS", "--symbol", "BRK/B", env=env)
        assert result.code == 0
        index = 1 if env == "live" else 2
        expected = {
            name: row for name, row in _EXPECTED_ROWS.items() if row[index] is not None
        }
        assert [(s.method, s.path, s.tr_id) for s in broker.seen] == [
            ("POST", "/oauth2/tokenP", ""),
            *[("GET", row[0], row[index]) for row in expected.values()],
        ]
        params = dict(zip(expected, (s.query for s in broker.queries()), strict=True))
        wanted = {name: _EXPECTED_PARAMS[name] for name in expected}
        if env == "paper":
            wanted["fills"] = {
                **_FILLS_PARAMS,
                "PDNO": "",
                "OVRS_EXCG_CD": "",
                "SORT_SQN": "",
            }
        assert params == wanted
        assert set(result.files) == {f"{name}.json" for name in _EXPECTED_ROWS}
        for name in set(_EXPECTED_ROWS) - set(expected):
            assert "미지원" in result.json(f"{name}.json")["skipped"]
        result.assert_clean()

    @pytest.mark.parametrize("env", ["live", "paper"])
    def test_watch_sends_quotes_without_the_account(
        self, env: str, go: Go, broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = go("--watch-minutes", "2", "--interval", "30", env=env)
        assert result.code == 0
        names = ["price", "asking"] if env == "live" else ["price"]
        assert [s.path for s in broker.queries()] == [
            _EXPECTED_ROWS[name][0] for name in names
        ] * 4
        for seen in broker.seen:
            assert CANO not in seen.raw
        monkeypatch.delenv("KIS_PROBE_ACCOUNT_NO")
        assert go("--watch-minutes", "1").code == 0

    def test_buyable_needs_the_price_of_the_same_run(
        self, go: Go, broker: FakeBroker
    ) -> None:
        result = go("--query", "buyable")
        assert broker.queries() == []
        assert "last" in result.json("buyable.json")["skipped"]

    @pytest.mark.parametrize("last", ['"0.0000"', '""', '"매도불가"', "null", "{}"])
    def test_buyable_refuses_an_unusable_price(
        self, last: str, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["price"] = raw_json(f'{{"output": {{"last": {last}}}}}')
        go("--query", "buyable", "--query", "price")
        assert [s.path for s in broker.queries()] == [_EXPECTED_ROWS["price"][0]]

    def test_expired_token_stops_without_another_token(
        self, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["price"] = raw_json('{"rt_cd":"1","msg_cd":"EGW00123"}')
        result = go()
        assert result.code == 1
        assert len(broker.seen) == 2
        assert set(result.files) == {"price.json"}
        assert "EGW00123" in result.err


# ── T4 가림 ─────────────────────────────────────────────────────────────────


def _loaded_text() -> str:
    double_escaped = json.dumps(HOLDER)[1:-1]
    return " / ".join(
        [
            *_ACCOUNT_FORMS,
            HOLDER,
            "표 길순",
            double_escaped,
            quote(HOLDER),
            quote(quote(HOLDER)),
            APP_KEY,
            quote(APP_KEY, safe=""),
            APP_SECRET,
            APP_SECRET[:40],
            TOKEN,
            TOKEN[:60],
        ]
    )


_ACCOUNT_BODY = {
    "rt_cd": "0",
    "msg_cd": "MCA00000",
    "msg1": _loaded_text(),
    "ctx_area_fk200": f"{CANO}^{PRODUCT}^^20261126^20261226^00^00^NASD^^   ",
    "ctx_area_nk200": f"{CANO}^{PRODUCT}^",
    "output1": [
        {
            "cano": CANO,
            "ACNT_PRDT_CD": PRODUCT,
            "ovrs_pdno": "AAPL",
            "ovrs_item_name": f"애플 {CANO + PRODUCT}",
            "ovrs_excg_cd": {"ovrs_pdno": "MSFT", "acnt_nm": STRANGER},
            "tr_crcy_cd": [STRANGER, {"cust_nm": STRANGER}],
            "acnt_nm": STRANGER,
            "blank_new": "    ",
            "flag_new": True,
            "null_new": None,
            f"k_{CANO}": "1",
            f"{HOLDER}": "1",
            STRANGER: "1",
            "nested_new": {"deep": [{"approval_key": APPROVAL_KEY, "pdno": STRANGER}]},
        }
    ],
    "output2": {"approval_key": APPROVAL_KEY},
    "output": STRANGER,
}


class TestRedaction:
    def test_account_queries_leak_nothing(self, go: Go, broker: FakeBroker) -> None:
        text = json.dumps(_ACCOUNT_BODY)
        assert "\\u" in text
        names = ("balance", "present-balance", "psamount", "ccnl", "nccs")
        for name in names:
            broker.handlers[f"inquire-{name}"] = raw_json(
                text,
                tr_id=f"X {CANO}",
                tr_cont="D",
                Date=f"{CANO}-{PRODUCT} {APP_KEY}",
                custinfo=APP_SECRET,
            )
        result = go()
        assert result.code == 0
        assert len(result.files) == 9
        assert result.logs != "", "디버그 로그가 잡히지 않으면 아래의 단언이 비어 있다"
        result.assert_clean()
        for name in ("balance", "fills"):
            assert STRANGER not in result.text(f"{name}.json")

    def test_what_must_stay_stays(self, go: Go, broker: FakeBroker) -> None:
        broker.handlers["inquire-balance"] = raw_json(
            json.dumps(_ACCOUNT_BODY, ensure_ascii=False), tr_cont="D"
        )
        result = go("--query", "balance")
        result.assert_clean()
        page = result.json("balance.json")[0]
        assert set(page["response"]["headers"]) == {
            "tr_cont",
            "content-type",
            "date",
        }
        assert page["request"]["params"] == {
            "CANO": "[가림:문자열 8자]",
            "ACNT_PRDT_CD": "[가림:문자열 2자]",
            "OVRS_EXCG_CD": "NASD",
            "TR_CRCY_CD": "USD",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        assert "headers" not in page["request"]
        body = page["response"]["body"]
        assert body["output"] == f"[가림:문자열 {len(STRANGER)}자]"
        assert body["ctx_area_nk200"] == "[가림:문자열 12자]"
        row = body["output1"][0]
        assert row["cano"] == "[가림:문자열 8자]"
        assert row["ACNT_PRDT_CD"] == "[가림:문자열 2자]"
        assert row["ovrs_pdno"] == "AAPL"
        assert row["ovrs_item_name"] == "애플 [가림:계좌번호]"
        assert row["ovrs_excg_cd"] == {
            "ovrs_pdno": "MSFT",
            "acnt_nm": "[가림:문자열 5자]",
        }
        assert row["tr_crcy_cd"] == [
            "[가림:문자열 5자]",
            {"cust_nm": "[가림:문자열 5자]"},
        ]
        assert row["acnt_nm"] == "[가림:문자열 5자]"
        assert (row["blank_new"], row["flag_new"], row["null_new"]) == (
            "    ",
            True,
            None,
        )
        assert row["[가림:칸의 이름 5자]"] == "[가림:문자열 1자]"
        assert row["nested_new"] == {
            "deep": [
                {"approval_key": "[가림:문자열 30자]", "pdno": "[가림:문자열 5자]"}
            ]
        }

    def test_quote_answers_leak_nothing(self, go: Go, broker: FakeBroker) -> None:
        body = {
            "msg1": _loaded_text(),
            "output": {"last": "1.0", "new": _loaded_text(), _loaded_text(): "1"},
            "approval_key": APPROVAL_KEY,
        }
        names = {
            "price": "price",
            "asking": "inquire-asking-price",
            "daily": "dailyprice",
            "minutes": "inquire-time-itemchartprice",
        }
        for name in names.values():
            broker.handlers[name] = raw_json(json.dumps(body), tr_id=TOKEN)
        result = go(*[part for query in names for part in ("--query", query)])
        assert result.code == 0
        result.assert_clean()
        assert result.body("price.json")["output"]["last"] == "1.0"
        watched = go("--watch-minutes", "1")
        assert watched.code == 0
        watched.assert_clean()
        assert len(watched.files) == 6

    @pytest.mark.parametrize(
        "number", [CANO, CANO + PRODUCT, f"{CANO}.0", "7.1839264E7"]
    )
    @pytest.mark.parametrize("query", ["price", "balance"])
    def test_account_as_a_bare_number(
        self, number: str, query: str, go: Go, broker: FakeBroker
    ) -> None:
        text = '{"output1": {"ovrs_pdno": %s, "tot_pftrt": [%s]}, "msg1": %s}'
        suffix = "price" if query == "price" else "inquire-balance"
        broker.handlers[suffix] = raw_json(text % (number, number, number))
        result = go("--query", query)
        assert result.code == 0
        result.assert_clean()
        saved = result.body(f"{query}.json")["output1"]["ovrs_pdno"]
        assert saved.startswith("[가림:계좌번호]")

    def test_leading_zero_account_as_a_bare_number(self) -> None:
        redactor = probe.Redactor()
        redactor.add_account("01839264", PRODUCT)
        for text in ("1839264", f"1839264{PRODUCT}", "01839264"):
            assert redactor.scrub(text) == "[가림:계좌번호]"
            assert redactor.leaks(text)
        assert redactor.scrub("918392640") == "918392640"

    def test_digits_of_numbers_survive(self, go: Go, broker: FakeBroker) -> None:
        numbers = ("0.10", "1.000000000000000000001", "1E-5", "-0", "100000000000001")
        text = (
            '{"output2": {"ovrs_pdno": [], "tot_pftrt": %s, "evlu_pfls_rt": "0.5000"}}'
        )
        for number in numbers:
            broker.handlers["inquire-balance"] = raw_json(text % number)
            broker.handlers["price"] = raw_json(text % number)
            result = go("--query", "balance", "--query", "price")
            for name in ("balance.json", "price.json"):
                newest = max(result.files[name].parent.parent.iterdir())
                saved = (newest / name).read_text(encoding="utf-8")
                assert f'"tot_pftrt": {number},' in saved
                assert '"evlu_pfls_rt": "0.5000"' in saved
            broker.clock.elapsed += 5

    def test_unknown_field_number_keeps_only_its_shape(
        self, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["inquire-balance"] = raw_json('{"new_no": 12.50}')
        result = go("--query", "balance")
        assert result.body("balance.json") == {"new_no": "[가림:숫자 5자]"}

    def test_names_that_become_equal_are_both_kept(self) -> None:
        redactor = probe.Redactor()
        redactor.add_account(CANO, PRODUCT)
        price = probe.QUERIES[0]
        body = redactor.body({CANO: "a", f"{CANO}{PRODUCT}": "b"}, price)
        assert body == {"[가림:계좌번호]": "a", "[가림:계좌번호]#2": "b"}


# ── T5 실패의 길 ────────────────────────────────────────────────────────────


def _echo(status: int, content_type: str = "application/json") -> Handler:
    body = {"rt_cd": "1", "msg_cd": "EGW00999", "msg1": _loaded_text()}
    text = json.dumps(body) if "json" in content_type else f"<p>{_loaded_text()}</p>"
    return lambda _: web.Response(status=status, text=text, content_type=content_type)


def _drop(request: web.Request) -> web.Response:
    assert request.transport is not None
    request.transport.close()
    return web.Response()


async def _slow(_: web.Request) -> web.Response:
    await asyncio.sleep(1.0)
    return web.Response()


def _redirect(_: web.Request) -> web.Response:
    location = f"/elsewhere?k={quote(APP_KEY, safe='')}"
    return web.Response(status=302, headers={"Location": location})


class TestFailures:
    @pytest.mark.parametrize(
        ("handler", "status"),
        [
            (_echo(500), 500),
            (_echo(200, "text/html"), 200),
            (raw_json(json.dumps([_loaded_text()])), 200),
            (raw_json(json.dumps(_loaded_text())), 200),
            (raw_json('{"a": NaN}'), 200),
            (raw_json("[" * 100_000), 200),
            (_redirect, 302),
            (_drop, "ServerDisconnectedError"),
            (_slow, "TimeoutError"),
        ],
        ids=[
            "500과 JSON",
            "HTML",
            "배열",
            "문자열",
            "비표준 숫자",
            "깊은 배열",
            "302",
            "끊김",
            "시간 초과",
        ],
    )
    def test_query_failure_is_recorded_and_the_run_goes_on(
        self,
        handler: Handler,
        status: int | str,
        go: Go,
        broker: FakeBroker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if status == "TimeoutError":
            monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 0.3)
        broker.handlers["inquire-balance"] = handler
        broker.handlers["price"] = handler
        result = go("--query", "price", "--query", "balance", "--query", "daily")
        assert result.code == 0
        result.assert_clean()
        for name in ("price.json", "balance.json"):
            [page] = result.json(name)
            if isinstance(status, str):
                assert page["error"] == status
            else:
                assert page["response"]["status"] == status
                kept = {"body"} if status == 500 else {"body_omitted", "body_bytes"}
                assert set(page["response"]) == {"status", "headers"} | kept
        assert result.json("daily.json")[0]["response"]["status"] == 200
        assert len(broker.queries()) == 3

    @pytest.mark.parametrize(
        ("handler", "says"),
        [
            (_echo(403), "EGW00999"),
            (raw_json(json.dumps({"error_code": "EGW00133"})), "1분 뒤"),
            (raw_json(json.dumps({"msg_cd": APP_KEY})), "코드 없음"),
            (raw_json(json.dumps({"msg_cd": CANO})), "[가림:계좌번호]"),
            (raw_json(json.dumps({"access_token": f"{TOKEN}\n"})), "코드 없음"),
            (_echo(200, "text/html"), "코드 없음"),
            (_redirect, "HTTP 302"),
            (_drop, "ServerDisconnectedError"),
        ],
    )
    def test_token_failure_leaves_nothing(
        self, handler: Handler, says: str, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["tokenP"] = handler
        result = go()
        assert result.code == 1
        assert says in result.err
        assert len(broker.seen) == 1
        assert result.dirs == []
        result.assert_clean()

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("KIS_PROBE_ACCOUNT_NO", f"{CANO}/{PRODUCT}"),
            ("KIS_PROBE_ACCOUNT_NO", CANO),
            ("KIS_PROBE_ACCOUNT_NO", ""),
            ("KIS_PROBE_APP_KEY", ""),
            ("KIS_PROBE_APP_KEY", "canary"),
            ("KIS_PROBE_APP_SECRET", f"{APP_SECRET} x"),
            ("KIS_PROBE_HOLDER_NAME", "표"),
            ("KIS_PROBE_HOLDER_NAME", "Kim"),
        ],
    )
    def test_malformed_variable_names_only_the_variable(
        self,
        name: str,
        value: str,
        go: Go,
        broker: FakeBroker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(name, value)
        result = go()
        assert result.code == 2
        assert name in result.err
        assert broker.seen == []
        result.assert_clean()

    @pytest.mark.parametrize("error", [ValueError, aiohttp.ClientError, KeyError])
    @pytest.mark.parametrize("where", ["_get", "fetch", "issue_token"])
    def test_exception_text_is_never_printed(
        self,
        error: type[Exception],
        where: str,
        go: Go,
        broker: FakeBroker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def fail(*_: Any, **__: Any) -> Any:
            raise error(_loaded_text())

        if where == "_get":
            monkeypatch.setattr(aiohttp.ClientSession, "get", fail)
        else:
            monkeypatch.setattr(probe.Client, where, fail)
        result = go()
        result.assert_clean()
        assert "Traceback" not in result.err
        if where == "_get" and error is aiohttp.ClientError:
            assert result.json("price.json")[0]["error"] == "ClientError"
        else:
            assert result.code == 1
            assert error.__name__ in result.err

    @pytest.mark.parametrize("watch", [False, True])
    def test_last_gate_writes_nothing(
        self,
        watch: bool,
        go: Go,
        broker: FakeBroker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for text in (CANO, f"{CANO}^{PRODUCT}", HOLDER, APP_KEY, APP_SECRET, TOKEN):
            for raw in (text, json.dumps(text)[1:-1]):
                body = {"msg1": raw}
                broker.handlers["price"] = raw_json(json.dumps(body))
                with monkeypatch.context() as patch:
                    patch.setattr(
                        probe.Redactor, "body", lambda self, payload, query: payload
                    )
                    args = ["--watch-minutes", "1"] if watch else []
                    result = go("--query", "price", *args)
                assert result.code == 1
                assert "마지막 관문" in result.err
                assert result.files == {}
                assert result.dirs == []
                result.assert_clean()

    def test_gate_in_a_watch_keeps_earlier_lines_and_stops(
        self, go: Go, broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bodies = ["{}", "{}", json.dumps({"msg1": CANO}), "{}"]
        broker.handlers["price"] = lambda _: web.Response(
            text=bodies[len(broker.queries()) - 1], content_type="application/json"
        )
        monkeypatch.setattr(
            probe.Redactor, "body", lambda self, payload, query: payload
        )
        result = go("--query", "price", "--watch-minutes", "10")
        assert result.code == 1
        assert len(result.text("price.jsonl").splitlines()) == 2
        assert len(broker.queries()) == 3
        result.assert_clean()

    def test_session_that_cannot_stop_resending_is_refused(
        self,
        go: Go,
        broker: FakeBroker,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real_init = aiohttp.ClientSession.__init__

        def without_switch(self: Any, *args: Any, **kwargs: Any) -> None:
            real_init(self, *args, **kwargs)
            del self._retry_connection

        monkeypatch.setattr(aiohttp.ClientSession, "__init__", without_switch)
        result = go()
        assert result.code == 1
        assert "재전송을 끌 수 없습니다" in result.err
        assert broker.seen == []
        assert not (tmp_path / "out").exists()

    def test_interrupt_has_no_traceback(
        self, go: Go, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def interrupt(*_: Any, **__: Any) -> None:
            raise KeyboardInterrupt(_loaded_text())

        monkeypatch.setattr(probe, "read_credentials", interrupt)
        result = go()
        assert result.code == 130
        result.assert_clean()


# ── T6 이어 받기와 간격 ─────────────────────────────────────────────────────


class TestPaging:
    @pytest.mark.parametrize("mark", ["F", "M"])
    @pytest.mark.parametrize("name", ["balance", "ccnl", "nccs"])
    def test_keys_go_back_as_received(
        self, mark: str, name: str, go: Go, broker: FakeBroker
    ) -> None:
        keys = {"ctx_area_fk200": f"{CANO}^{PRODUCT}^%+  ", "ctx_area_nk200": "n^1 "}

        def pages(request: web.Request) -> web.Response:
            first = request.headers.get("tr_cont") is None
            return web.json_response(
                keys if first else {}, headers={"tr_cont": mark if first else "E"}
            )

        broker.handlers[f"inquire-{name}"] = pages
        query = {"balance": "balance", "ccnl": "fills", "nccs": "open-orders"}[name]
        result = go("--query", query)
        first, second = broker.queries()
        assert (first.tr_cont, second.tr_cont) == ("", "N")
        assert second.query["CTX_AREA_FK200"] == keys["ctx_area_fk200"]
        assert second.query["CTX_AREA_NK200"] == keys["ctx_area_nk200"]
        saved = result.json(f"{query}.json")
        assert [p["response"]["headers"]["tr_cont"] for p in saved] == [mark, "E"]
        assert saved[1]["request"]["params"]["CTX_AREA_NK200"] == "[가림:문자열 4자]"
        result.assert_clean()

    def test_stops_at_five_pages_and_keeps_the_gap(
        self, go: Go, broker: FakeBroker
    ) -> None:
        keys = {"ctx_area_fk200": "f", "ctx_area_nk200": "n"}
        for name in ("balance", "ccnl", "nccs", "present-balance"):
            broker.handlers[f"inquire-{name}"] = lambda _: web.json_response(
                keys, headers={"tr_cont": "M"}
            )
        result = go()
        assert len(result.json("balance.json")) == 5
        assert len(result.json("present-balance.json")) == 1
        assert len(broker.queries()) == 6 + 15
        starts = [seen.at for seen in broker.seen]
        gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
        assert min(gaps) >= 1.15 - 1e-9
        assert [s.path for s in broker.seen].count("/oauth2/tokenP") == 1

    @pytest.mark.parametrize(
        ("mark", "key"), [("D", "n"), ("E", "n"), ("", "n"), ("M", "   "), ("M", None)]
    )
    def test_no_next_page(
        self, mark: str, key: str | None, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["inquire-balance"] = lambda _: web.json_response(
            {"ctx_area_fk200": "f", "ctx_area_nk200": key}, headers={"tr_cont": mark}
        )
        go("--query", "balance")
        assert len(broker.queries()) == 1

    def test_watch_keeps_the_interval_and_the_gap(
        self, go: Go, broker: FakeBroker
    ) -> None:
        go("--watch-minutes", "1", "--interval", "10")
        price = [s.at for s in broker.queries() if s.path.endswith("/price")]
        assert len(price) == 6
        assert price[2] - price[1] == pytest.approx(10)
        starts = [seen.at for seen in broker.seen]
        gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
        assert min(gaps) >= 1.15 - 1e-9


# ── T7 파일 ─────────────────────────────────────────────────────────────────


class TestFiles:
    def test_default_place_is_in_the_home_directory(
        self, broker: FakeBroker, tmp_path: Path, capfd: Any
    ) -> None:
        assert probe.main(["--env", "live", "--query", "price", CONFIRM]) == 0
        [run_dir] = (tmp_path / "home" / "kis-overseas-probe").iterdir()
        assert run_dir.name == "20261226T090000Z-live"
        out = capfd.readouterr().out
        assert str(run_dir) in out
        assert "공개 이슈나 PR에 붙이지" in out

    @pytest.mark.parametrize("kind", ["디렉터리", "파일"])
    def test_refuses_a_repository_before_the_token(
        self, kind: str, broker: FakeBroker, tmp_path: Path, go: Go
    ) -> None:
        repo = tmp_path / "repo"
        (repo / "deep").mkdir(parents=True)
        if kind == "파일":
            (repo / ".git").write_text("gitdir: x")
        else:
            (repo / ".git").mkdir()
        for out in (repo, repo / "deep" / "new"):
            assert go("--out", str(out)).code == 2
        link = tmp_path / "link"
        link.symlink_to(repo / "deep")
        assert go("--out", str(link)).code == 2
        assert broker.seen == []
        assert sorted(p.name for p in repo.iterdir()) == [".git", "deep"]

    def test_refuses_a_place_named_after_a_secret(
        self, broker: FakeBroker, tmp_path: Path, go: Go
    ) -> None:
        for place in (tmp_path, tmp_path / "home"):
            result = go("--out", str(place / f"acct-{CANO}"))
            assert result.code == 2
            assert "KIS_PROBE_ACCOUNT_NO" in result.err
            assert "--out" in result.err
            result.assert_clean()
        assert broker.seen == []

    def test_a_home_named_after_the_holder_is_fine(
        self,
        broker: FakeBroker,
        tmp_path: Path,
        go: Go,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "gildong"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("KIS_PROBE_HOLDER_NAME", "Gildong")
        argv = ["--env", "live", "--query", "price", CONFIRM]
        assert probe.main(argv) == 0
        broker.clock.elapsed += 60
        assert go("--query", "price", "--out", str(home / "x")).code == 0
        broker.clock.elapsed += 60
        refused = go("--query", "price", "--out", str(home / "gildong"))
        assert refused.code == 2
        assert "KIS_PROBE_HOLDER_NAME" in refused.err
        assert "gildong" not in refused.err.lower()

    def test_modes_times_and_no_overwrite(self, go: Go, broker: FakeBroker) -> None:
        result = go("--query", "price")
        [run_dir] = result.dirs
        assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(run_dir.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(result.files["price.json"].stat().st_mode) == 0o600
        page = result.json("price.json")[0]
        assert page["received_at_utc"] == "2026-12-26T09:00:01.150+00:00"
        assert page["received_at_new_york"] == "2026-12-26T04:00:01.150-05:00"
        before = result.text("price.json")
        broker.clock.elapsed = 1000.0
        again = go("--query", "price")
        assert again.code == 1
        assert again.text("price.json") == before
        with pytest.raises(FileExistsError):
            store = object.__new__(probe.Store)
            store.directory = run_dir
            store._create("price.json")

    def test_watch_writes_each_line_as_it_arrives(
        self, go: Go, broker: FakeBroker, tmp_path: Path
    ) -> None:
        lines: list[int] = []

        def count(_: web.Request) -> web.Response:
            files = list((tmp_path / "out").rglob("price.jsonl"))
            lines.append(len(files[0].read_text().splitlines()) if files else 0)
            return web.json_response({"output": {"last": "1"}})

        broker.handlers["price"] = count
        result = go("--query", "price", "--watch-minutes", "3")
        assert lines == [0, 1, 2]
        saved = [json.loads(x) for x in result.text("price.jsonl").splitlines()]
        assert len(saved) == 3
        assert all("received_at_new_york" in line for line in saved)
        mode = result.files["price.jsonl"].stat().st_mode
        assert stat.S_IMODE(mode) == 0o600


# ── 토큰을 받기 전의 겹침 검사와 되풀이의 멈춤 ──────────────────────────────


def _keys(node: Any) -> set[str]:
    if isinstance(node, dict):
        inner = [_keys(v) for k, v in node.items() if k not in ("body", "params")]
        return set(node).union(*inner)
    return set().union(*map(_keys, node)) if isinstance(node, list) else set()


class TestCollision:
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("KIS_PROBE_HOLDER_NAME", "Name"),
            ("KIS_PROBE_HOLDER_NAME", "request"),
            ("KIS_PROBE_HOLDER_NAME", "모의"),
            ("KIS_PROBE_HOLDER_NAME", "문자"),
            ("KIS_PROBE_HOLDER_NAME", "객체"),
            ("KIS_PROBE_ACCOUNT_NO", "2026122657"),
            ("KIS_PROBE_ACCOUNT_NO", "2026122757"),
        ],
    )
    def test_refused_before_any_request(
        self,
        name: str,
        value: str,
        go: Go,
        broker: FakeBroker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        args = ["--watch-minutes", "840"]
        broker.clock.start = datetime(2026, 12, 26, 14, 0, tzinfo=UTC)
        monkeypatch.setenv(name, value)
        result = go(*args)
        assert result.code == 2
        assert name in result.err
        assert value not in result.err.replace(name, "")
        assert broker.seen == []
        assert result.dirs == []

    def test_blank_records_cover_every_written_word(
        self, go: Go, broker: FakeBroker, tmp_path: Path
    ) -> None:
        broker.handlers["dailyprice"] = _echo(200, "text/html")
        broker.handlers["inquire-asking-price"] = _drop
        argv = ["--env", "paper", "--out", str(tmp_path / "x"), CONFIRM]
        blank = _keys(probe.blank_records(probe.parse_options(argv)))
        written: set[str] = set()
        for env in ("live", "paper"):
            result = go(env=env)
            assert result.code == 0
            for path in result.files.values():
                written |= _keys(json.loads(path.read_text(encoding="utf-8")))
            broker.clock.elapsed += 60
        assert {"error", "skipped", "body", "body_omitted"} <= written
        assert written - blank == set()


def _failing(code: str, status: int = 200) -> Handler:
    body = {"rt_cd": "1", "msg_cd": code, "msg1": "x"}
    return lambda _: web.json_response(body, status=status)


class TestRepeatedErrors:
    def _watch(self, go: Go, *args: str) -> Result:
        return go("--watch-minutes", "10", "--interval", "60", *args)

    @pytest.mark.parametrize(
        ("handler", "says"),
        [
            (_failing("EGW00121"), "EGW00121"),
            (_failing("EGW00121", 500), "EGW00121"),
            (_failing(CANO), "[가림:계좌번호]"),
            (lambda _: web.Response(status=401), "HTTP 401"),
        ],
    )
    def test_same_error_five_rounds_stops(
        self, handler: Handler, says: str, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["price"] = broker.handlers["inquire-asking-price"] = handler
        result = self._watch(go)
        assert result.code == 1
        assert says in result.err
        result.assert_clean()
        assert len(broker.queries()) == 10
        assert len(result.text("price.jsonl").splitlines()) == 5
        assert [s.path for s in broker.seen].count("/oauth2/tokenP") == 1

    @pytest.mark.parametrize(
        "handler",
        [
            _failing("EGW00201"),
            lambda _: web.Response(status=502),
            _drop,
            lambda _: web.json_response({"rt_cd": "0", "msg_cd": "MCA00000"}),
        ],
        ids=["초당 건수", "502", "끊김", "성공"],
    )
    def test_passing_trouble_does_not_stop(
        self, handler: Handler, go: Go, broker: FakeBroker
    ) -> None:
        broker.handlers["price"] = handler
        assert self._watch(go, "--query", "price").code == 0
        assert len(broker.queries()) == 10

    def test_one_healthy_query_keeps_going(self, go: Go, broker: FakeBroker) -> None:
        broker.handlers["inquire-asking-price"] = _failing("EGW00121")
        assert self._watch(go).code == 0
        assert len(broker.queries()) == 20

    def test_count_starts_over_after_a_success(
        self, go: Go, broker: FakeBroker
    ) -> None:
        def mostly(request: web.Request) -> web.Response:
            healthy = len(broker.queries()) % 5 == 0
            return (_default if healthy else _failing("EGW00121"))(request)

        broker.handlers["price"] = mostly
        assert self._watch(go, "--query", "price").code == 0
        assert len(broker.queries()) == 10


# ── T8 도움말과 알림 ────────────────────────────────────────────────────────


class TestHelp:
    def test_help_without_keys(
        self, monkeypatch: pytest.MonkeyPatch, capfd: Any
    ) -> None:
        for name in _ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(SystemExit) as caught:
            probe.main(["--help"])
        assert caught.value.code == 0
        text = capfd.readouterr().out
        for name, (path, live, paper) in _EXPECTED_ROWS.items():
            assert f"  {name}: " in text
            assert f"{path}\n" in text
            assert f"실전 {live}, 모의투자 {paper or '미지원'}" in text
        assert text.count("모의투자 미지원") == 3
        for name in _ENV_NAMES:
            assert name in text
        for words in (
            CONFIRM,
            "서버를 멈춘 동안",
            "되풀이하는 동안에도 서버를 켜지 않는다",
            "서버를 다시 시작한다",
            "확인하지 못했다",
            "18:00 (서머타임 17:00)",
            "23:30 (서머타임 22:30)",
            "모의투자의 키로 된다",
            "공개 이슈나 PR에 붙이지 않는다",
            "구두점이 낀 이름",
            "차례가 바뀐 이름",
            "base64, 16진수, HTML 엔티티, 전각 숫자",
            "사람이 한 번 훑어본다",
            "버전이라는 오류를 만나도 그 가상 환경에서",
            "5번 연달아 돌려주면 멈춘다",
            "NASD는 실전에서는 미국 전체, 모의투자에서는 나스닥만이다",
        ):
            assert words in text

    def test_start_notices(
        self, go: Go, broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        named = go("--query", "price")
        assert "서버를 켜지 마세요" in named.out
        assert "KIS_PROBE_HOLDER_NAME" not in named.out
        broker.clock.elapsed += 60
        monkeypatch.delenv("KIS_PROBE_HOLDER_NAME")
        assert "KIS_PROBE_HOLDER_NAME" in go("--query", "price").out


def test_parser_is_argparse() -> None:
    assert isinstance(probe.build_parser(), argparse.ArgumentParser)
