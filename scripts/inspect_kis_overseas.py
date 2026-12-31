#!/usr/bin/env python3
"""미국 통장의 실제 계좌의 점검의 명령 (#4031). 유지관리자만 실행한다.

``order`` 와 ``cancel`` 은 **실제 계좌에 실제 주문을 보낸다.** ``steps`` 는 절차를,
``watch`` 는 조회의 가린 기록을, ``judge`` 는 요지의 초안과 판정의 표를 낸다. 정본은
``docs/specs/broker-adapter/09-kis-overseas-adapter.md`` 「실제 계좌의 점검」이다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import termios
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import kis_overseas_drafts as drafts
import kis_overseas_proofs as proofs
import probe_kis_overseas as probe

from ante.broker import kis_overseas as product_code
from ante.core import clock

type Row = dict[str, Any]

LIVE_URL = probe.BASE_URLS["live"]
NEW_YORK, KOREA = probe.NEW_YORK, ZoneInfo("Asia/Seoul")
READS = {
    LIVE_URL + query.path: query
    for query in vars(product_code).values()
    if isinstance(query, product_code.OverseasQuery)
}
"관문이 지나게 하는 주소. 제품의 조회의 표에서 읽는다."

WHEN = (
    "정규장 가운데 한 자리에서 한 번 한다. 정규장이 일찍 끝나는 날과 휴장일은 피한다.",
    "한국의 자정 뒤를 권한다. 같은 주문으로 날짜의 기준(A1)도 답이 나온다. 겨울의 "
    "정규장은 한국 23:30부터 06:00까지라 대부분이 자정 뒤다.",
    "보내는 것은 주문 셋과 취소 하나이고 모두 1주다. 실제 계좌에 실제 주문이 나간다.",
    "보낸 것의 요지를 끌어내는 것은 뒤의 PR에서 생긴다. 그 앞에는 점검하지 않는다.",
    "키는 환경 변수로 넣는다. 같은 키의 서버를 멈추거나 다른 키를 쓴다. 명령 사이는 "
    "1분 이상 둔다. 결과의 자리(--out)는 다섯 명령에서 같아야 한다.",
    "1. 곧 체결될 지정가의 매수: order buy KO 70.5 --server-stopped-or-separate-key",
    "2. 그 1주의 곧 체결될 지정가의 매도: "
    "order sell KO 70.1 --server-stopped-or-separate-key",
    "3. 체결되지 않을 지정가의 매수: "
    "order buy KO 63.5 --server-stopped-or-separate-key",
    "4. 3의 주문의 취소: cancel 0000000000 --server-stopped-or-separate-key",
    "5. 판정: judge 결과의자리",
    "종목과 단가와 주문번호는 보기다. 단가는 지금의 현재가를 보고 정한다. 현재가에서 "
    "20퍼센트 넘게 벗어나면 보내지 않는다. 주문번호는 order가 화면에 낸 것이다.",
    "1과 2가 체결되지 않으면 cancel로 거두고 단가를 바꿔 다시 낸다. 산 것이 보유에 "
    "아직 보이지 않아 매도를 보내지 않았으면 1분 뒤에 다시 한다. 같은 날에 같은 "
    "단가의 주문은 다시 보내지 않는다.",
    "표지는 홈의 한 곳에 있어 --out을 바꿔도 막는다. 거부된 주문이 있으면 새 --out에서 "
    "단가를 바꿔 처음부터 한다.",
    "답을 받지 못했거나 번호를 읽지 못한 주문은 다시 보내지 말고 앱에서 거둔다.",
    "종목은 NYSE의 것으로 권한다. 실전의 NASD의 범위가 함께 답이 나온다.",
    "judge는 요지의 초안을 결과의 자리의 proofs에 둔다. 사람이 채우는 칸을 고친 뒤 "
    "다시 부른다. 있는 파일은 덮지 않는다. 지우면 다시 만든다.",
)


def steps() -> dict[str, Any]:
    """절차, 항목마다 채우는 쪽, 메뉴. 메뉴는 판정의 파일의 값에서 읽는다."""
    menu, needed = [], {name: more for name, (more, _) in proofs.FEATURES.items()}
    for name, more in {proofs.LIVE: set(), **needed}.items():
        listed = sorted(p.name for p in proofs.LIVE_PROOFS | more)
        items = [proofs.DAY, *proofs.LIVE_ITEMS]
        menu.append({"opens": name, "proofs": listed, "items": items})
    return {"when": [*WHEN], "items": drafts.who(), "menu": menu}


def steps_text() -> str:
    """``steps`` 의 글."""
    told = steps()
    lines = ["절차", *(f"- {line}" for line in told["when"])]
    lines += ["", "항목마다 채우는 쪽과 사람이 채우는 칸"]
    for item, how in told["items"].items():
        cells = (f" {k}({', '.join(v)})" for k, v in how["cells"].items())
        lines.append(f"- {item}: {how['by']}{''.join(cells)}")
    lines += ["", "메뉴 (여는 것: 근거와 전제가 모두 서야 한다)"]
    lines += [
        f"- {m['opens']}: {', '.join(m['proofs'] + m['items'])}" for m in told["menu"]
    ]
    return "\n".join(lines)


# ── watch: 제품의 어댑터의 조회 ──────────────────────────────────────────────

_ASKED: ContextVar[Row] = ContextVar("asked")
SENT_FIELDS = frozenset({"rt_cd", "msg_cd", "msg1", "output", "odno", "ord_tmd"})
"주문과 취소의 답에서 남기는 칸."


class Straight:
    """세션을 감싸 리다이렉트를 따라가지 않게 한다. 키가 표 밖의 주소로 가지 않는다."""

    def __init__(self, session: Any) -> None:
        self._plain = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._plain, name)

    def get(self, url: str, **options: Any) -> Any:
        return self._plain.get(url, **{**options, "allow_redirects": False})

    def post(self, url: str, **options: Any) -> Any:
        return self._plain.post(url, **{**options, "allow_redirects": False})


@dataclass(frozen=True)
class Ticket:
    """사람이 확인한 보내기 하나. ``mark`` 는 보내기 앞에 남기는 표지의 자리다."""

    name: str
    order: product_code.OverseasOrder
    body: Mapping[str, str]
    mark: Path


class Reader(product_code.KISOverseasAdapter):
    """조회의 표의 GET과 확인받은 POST 하나만 보내고, 원문을 가려 남기는 어댑터."""

    ticket: Ticket | None = None
    went = False
    "표지를 남기고 관문을 지난 요청이 있는가."

    def __init__(
        self, config: Row, redactor: probe.Redactor, keep: Callable[[Row], None]
    ) -> None:
        super().__init__(config)
        if self.is_paper:
            raise probe.ProbeError("모의투자는 점검하지 않습니다.", 2)
        self._redactor, self._keep, self.said_no = redactor, keep, False

    @property
    def _session(self) -> Any:
        return self._straight

    @_session.setter
    def _session(self, session: Any) -> None:
        self._straight = Straight(session) if session is not None else None

    async def _send_http(
        self,
        method: str,
        url: str,
        headers: Any,
        params: Any,
        json_data: Any,
        timeout: float,
    ) -> tuple[Row, str]:
        if method == "POST" and (ticket := self.ticket) is not None:
            self.ticket = None
            self._pass(ticket, url, headers, json_data)
            return await super()._send_http(
                method, url, headers, params, json_data, timeout
            )
        query = READS.get(url)
        if method != "GET" or query is None or headers.get("tr_id") != query.live_tr_id:
            raise probe.ProbeError("조회의 표에 없는 요청이라 보내지 않았습니다.")
        asked = {"name": query.name, "method": method, "path": query.path}
        shown = self._redactor.params(params)
        _ASKED.set({**asked, "tr_id": query.live_tr_id, "params": shown})
        return await super()._send_http(
            method, url, headers, params, json_data, timeout
        )

    def _pass(self, ticket: Ticket, url: str, headers: Any, body: Any) -> None:
        """확인받은 요청인지 보고 표지와 가린 요청을 남긴다. 아니면 보내지 않는다."""
        order, sent = ticket.order, body or {}
        same = all(sent.get(key) == value for key, value in ticket.body.items())
        if (url, headers.get("tr_id")) != (LIVE_URL + order.path, order.live_tr_id):
            raise probe.ProbeError("확인받은 주소나 거래 코드가 아니라 멈춥니다.")
        if not same or sent.get("ORD_QTY") != "1":
            raise probe.ProbeError("확인받은 주문과 다른 요청이라 멈춥니다.")
        try:
            os.close(os.open(ticket.mark, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            raise probe.ProbeError("이미 보낸 요청이라 다시 보내지 않습니다.") from None
        asked = {"name": ticket.name, "method": "POST", "path": order.path}
        shown = self._redactor.params(sent)
        _ASKED.set({**asked, "tr_id": order.live_tr_id, "params": shown})
        now = probe._received_at(clock.now(UTC))
        try:
            self._keep({"request": _ASKED.get(), **now, "response": {}})
        except BaseException:
            ticket.mark.unlink()
            raise
        self.went = True

    async def _handle_response(self, response: Any) -> Row:
        asked, raw = _ASKED.get(), await response.read()
        payload = probe.parse_object(raw)
        self.said_no |= refused(response.status, payload)
        listed = next((q for q in probe.QUERIES if q.name == asked["name"]), None)
        body: Row = {"body_omitted": probe.BODY_OMITTED, "body_bytes": len(raw)}
        if payload is not None:
            body = {
                "body": self._redactor.body(payload, listed)
                if listed
                else self._redactor._node(payload, SENT_FIELDS, hidden=False)
            }
        got = {"status": response.status, **body}
        self._keep(
            {"request": asked, **probe._received_at(clock.now(UTC)), "response": got}
        )
        return await super()._handle_response(response)


def refused(status: int, payload: Row | None) -> bool:
    """연달은 실패로 셀 답인가. 성공, 잠깐의 오류의 코드, 코드 없는 5xx는 아니다.

    답이 없는 것(연결, 시간 초과, 차단기)은 여기에 오지 않아 세지 않는다.
    """
    ok = status == 200 and (payload or {}).get("rt_cd") == "0"
    code = probe.response_code(payload)
    answered = bool(code) or status < 500
    return answered and not ok and code not in probe.ANTE_TRANSIENT_CODES


async def ask(
    name: str, call: Callable[[], Awaitable[Any]], keep: Callable[[Row], None]
) -> Any:
    """조회 하나와 그 끝의 표지. 실패면 ``None`` 이다."""
    got, error = None, ""
    try:
        got = await call()
    except probe.ProbeError:
        raise
    except Exception as exc:
        error = type(exc).__name__
    keep({"name": name, "error": error, **probe._received_at(clock.now(UTC))})
    return got


async def look(reader: Reader, days: int, keep: Callable[[Row], None]) -> list[Any]:
    """한 번의 읽기. 내역은 한국의 오늘까지와 현지의 오늘까지다. 실패는 ``None``."""
    now = clock.now(UTC)
    local, korean = now.astimezone(NEW_YORK), now.astimezone(KOREA)
    start = f"{local - timedelta(days=days):%Y%m%d}"
    ends = sorted({f"{local:%Y%m%d}", f"{korean:%Y%m%d}"}, reverse=True)
    asks: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
        *(
            ("fills", lambda end=end: reader.get_order_history(start, end))
            for end in ends
        ),
        ("open-orders", reader.get_pending_orders),
        ("balance", reader.get_account_balance),
    ]
    reader.said_no = False
    return [await ask(name, call, keep) for name, call in asks]


@asynccontextmanager
async def opened(
    args: argparse.Namespace, redactor: probe.Redactor, say: Callable[[str], None]
) -> AsyncIterator[tuple[Reader, Callable[[Row], None]]]:
    """키를 읽고 토큰을 받은 어댑터와, 가린 기록을 한 줄씩 남기는 함수."""
    out = args.out = probe.refuse_repository(args.out or probe.default_out())
    keys = probe.read_credentials(True, redactor)
    probe.refuse_secret_place(out, redactor)
    queries = tuple(
        q for q in probe.QUERIES if q.name in {r.name for r in READS.values()}
    )
    options = probe.Options(
        "live", queries, "NAS", "AAPL", args.minutes, args.interval, out
    )
    probe.refuse_colliding_values(options, redactor)
    store = probe.Store(out, "live", redactor)
    say(f"결과의 자리: {store.directory}")
    say("보유와 금액이 남으므로 공개 글에 붙이지 않습니다. 이 키의 서버를 켜지 마세요.")
    if not probe._env(probe.ENV_HOLDER_NAME):
        say(f"{probe.ENV_HOLDER_NAME}가 비어 있어 이름은 가리지 못합니다.")

    def keep(record: Row) -> None:
        store.append("reads", record)

    config = {
        "app_key": keys.app_key,
        "app_secret": keys.app_secret,
        "account_no": keys.cano + keys.product,
        "is_paper": False,
        **dict.fromkeys(("buy_commission_rate", "sell_commission_rate"), 0.0),
        "day_zone": NEW_YORK,
    }
    reader = Reader(config, redactor, keep)
    try:
        try:
            await reader.connect()
        except Exception as exc:
            raise probe.ProbeError(
                f"토큰을 받지 못했습니다: {type(exc).__name__}"
            ) from None
        redactor.add_secret(str(reader.access_token), "토큰")
        yield reader, keep
    finally:
        await reader.disconnect()
        store.close()


async def watch(
    args: argparse.Namespace, redactor: probe.Redactor, say: Callable[[str], None]
) -> None:
    """정한 동안 되풀이해 읽는다. 읽을 때마다 한 줄씩 남긴다."""
    async with opened(args, redactor, say) as (reader, keep):
        tick, failed = probe._monotonic(), 0
        for count in range(args.minutes * 60 // args.interval + 1):
            while (left := tick + count * args.interval - probe._monotonic()) > 0:
                await probe._sleep(left)
            got = await look(reader, args.days, keep)
            worked = any(one is not None for one in got)
            failed = 0 if worked else failed + reader.said_no
            say(f"읽기 {count + 1}: {'받음' if worked else '실패'}")
            if failed >= probe.MAX_REPEATED_ERROR_ROUNDS:
                raise probe.ProbeError("모든 조회가 연달아 실패해 멈춥니다.")


# ── order와 cancel: 실제 계좌에 보내는 하나 ──────────────────────────────────

WIDTH = 0.2
"단가가 현재가에서 벗어나도 되는 폭. 오타를 막으려고 도구가 정했다."
WAITS = {"order": (0, 60, 120), "cancel": (0, 1, 9, 50)}
"보낸 뒤의 읽기마다의 앞의 읽기에서의 초."
GONE = "요청은 이미 나갔습니다. 다시 보내지 말고 앱에서 주문이 있는지 확인하세요."
TAKEN = {
    "order": "증권사가 받았습니다.",
    "cancel": "취소 요청이 받아졌습니다. 취소됐는지는 아직 모릅니다. "
    "앱에서 확인하세요.",
}
SIDES = {"buy": ("매수", product_code.BUY), "sell": ("매도", product_code.SELL)}


def _price(value: str) -> float:
    if not probe._PRICE.fullmatch(value) or float(value) <= 0:
        raise ValueError
    return float(value)


def refuse_no_terminal() -> None:
    """사람의 터미널이 아니면 끝낸다."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise probe.ProbeError("터미널에서 사람이 실행해야 합니다.", 2)


def drop_typed() -> None:
    """물음의 앞에 친 글을 터미널에서 버린다. 버리지 못하면 멈춘다."""
    try:
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (termios.error, OSError, ValueError):
        raise probe.ProbeError(
            "미리 친 글을 비우지 못해 보내지 않았습니다.", 2
        ) from None


def confirm(
    reader: Reader, ticket: Ticket, told: str, phrase: str, say: Callable[[str], None]
) -> None:
    """사람이 되적은 글이 같을 때만 관문을 한 번 연다. 여는 자리는 여기뿐이다."""
    refuse_no_terminal()
    if ticket.mark.exists():
        raise probe.ProbeError("이미 보낸 요청이라 다시 보내지 않습니다.", 2)
    say("!" * 60)
    say("실전입니다. 실제 계좌에 실제 주문을 보냅니다. 되돌릴 수 없습니다.")
    say("!" * 60)
    say(told)
    say("보내려면 그대로 입력하세요. 이 앞에 친 글은 버립니다.")
    drop_typed()
    try:
        typed = input("입력: ")
    except EOFError:
        typed = ""
    stopped = (task := asyncio.current_task()) is not None and task.cancelling()
    if stopped or typed.strip() != phrase:
        raise probe.ProbeError("입력이 달라 보내지 않았습니다.", 2)
    reader.ticket = ticket


async def send(
    args: argparse.Namespace, redactor: probe.Redactor, say: Callable[[str], None]
) -> None:
    """앞을 읽고, 사람의 확인을 받고, 하나를 한 번 보내고, 뒤를 읽는다."""
    refuse_no_terminal()
    async with opened(args, redactor, say) as (reader, keep):
        if None in (before := await look(reader, args.days, keep)):
            raise probe.ProbeError("앞의 읽기가 실패해 보내지 않았습니다.")
        day = f"{clock.now(NEW_YORK):%Y%m%d}"
        marks = probe.refuse_repository(probe.default_out() / "sent")
        marks.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.command == "order":
            call = await ready_order(reader, args, marks / day, keep, say)
        else:
            call = ready_cancel(reader, args, marks / day, keep, say)
        done = False
        try:
            await sent(reader, args, call, before[0], keep, say)
            done = True
        finally:
            if reader.went and not done:
                say(GONE)


async def sent(
    reader: Reader,
    args: argparse.Namespace,
    call: Callable[[], Awaitable[Any]],
    before: list[Row],
    keep: Callable[[Row], None],
    say: Callable[[str], None],
) -> None:
    """하나를 한 번 보내고, 끝의 표지를 남기고, 뒤를 읽는다."""
    error = ""
    try:
        await call()
    except probe.ProbeError:
        raise
    except product_code.CancelUnconfirmedError:
        pass
    except Exception as exc:
        error = f"{type(exc).__name__} {getattr(exc, 'error_code', '')}".strip()
    reader.ticket, now = None, probe._received_at(clock.now(UTC))
    keep({"name": args.command, "error": error, **now})
    if not reader.went:
        raise probe.ProbeError(
            f"관문의 앞에서 끝나 보내지 않았습니다: {error.split()[0]}"
        )
    say(f"보냈습니다. {f'오류: {error}' if error else TAKEN[args.command]}")
    seen, filled, read = {str(row) for row in before}, False, False
    for wait in WAITS[args.command]:
        await probe._sleep(wait)
        got = await look(reader, args.days, keep)
        fills, read = got[0] or [], read or any(one is not None for one in got)
        if filled and args.command == "order":
            break
        for row in (row for row in fills if str(row) not in seen):
            seen.add(str(row))
            filled = filled or row["filled_quantity"] > 0
            say(
                f"내역: {row['order_id']} {row['symbol']} {row['side']} "
                f"체결 {row['filled_quantity']:g}"
            )
    if not read:
        say("뒤의 읽기가 실패했습니다. 앱에서 확인하세요.")
    if error:
        say(GONE)


async def ready_order(
    reader: Reader,
    args: argparse.Namespace,
    mark: Path,
    keep: Callable[[Row], None],
    say: Callable[[str], None],
) -> Callable[[], Awaitable[Any]]:
    """현재가와 보유를 보고 확인을 받은 지정가 1주의 주문."""
    symbol, side, unit = args.symbol, args.side, product_code.price_text(args.price)
    word, order = SIDES[side]
    last = await ask("price", lambda: reader.get_current_price(symbol), keep)
    if not last or abs(args.price - last) > last * WIDTH:
        raise probe.ProbeError(f"현재가 {last}와 멀거나 읽지 못해 보내지 않았습니다.")
    held = await ask("balance", reader.get_positions, keep)
    if held is None:
        raise probe.ProbeError("보유를 읽지 못해 보내지 않았습니다.")
    owned = sum(row["quantity"] for row in held if row["symbol"] == symbol)
    if side == "sell" and owned < 1:
        raise probe.ProbeError("매도할 보유가 보이지 않아 보내지 않았습니다.")
    if await ask("prepare", lambda: reader.prepare_order(symbol, side), keep) is None:
        raise probe.ProbeError("거래소를 찾지 못해 보내지 않았습니다.")
    place = reader._ready[symbol, side]
    body = {
        "PDNO": place.broker_symbol,
        "OVRS_EXCG_CD": place.exchange,
        "OVRS_ORD_UNPR": unit,
        "SLL_TYPE": order.sell_type,
        "ORD_DVSN": "00",
    }
    name = f"{mark.name}-{side}-{symbol.replace('/', '.')}-{unit}"
    told = f"{word} {symbol} 1주, 지정가 {unit}달러 (현재가 {last}, 보유 {owned:g}주)\n"
    told += "입력할 것: 방향 종목 수량 단가 (빈칸 하나로 띄어서)"
    ticket = Ticket("order", order, body, mark.with_name(name))
    confirm(reader, ticket, told, f"{word} {symbol} 1 {unit}", say)

    async def place_it() -> None:
        now = await ask("price", lambda: reader.get_current_price(symbol), keep)
        if not now or abs(args.price - now) > now * WIDTH:
            raise probe.ProbeError(
                f"현재가 {now}와 멀거나 읽지 못해 보내지 않았습니다."
            )
        number = await reader.place_order(symbol, side, 1, "limit", args.price)
        say(f"주문번호: {number}")
        ticket.mark.write_text(number, "utf-8")

    return place_it


def living(reader: Reader, number: str, code: int) -> product_code.KnownOrder:
    """읽은 목록에 남은 수량이 있는 그 주문. 끝났으면 멈춘다."""
    try:
        return reader._known_order(number)
    except product_code.OrderNotFoundError:
        raise probe.ProbeError("이미 끝난 주문이라 보내지 않았습니다.", code) from None


def ready_cancel(
    reader: Reader,
    args: argparse.Namespace,
    mark: Path,
    keep: Callable[[Row], None],
    say: Callable[[str], None],
) -> Callable[[], Awaitable[Any]]:
    """이 도구가 낸 주문인지 보고 확인을 받은 취소. 한 번만 보낸다."""
    number = args.number
    ours = {path.read_text("utf-8") for path in mark.parent.glob(f"{mark.name}-*")}
    if not number or number not in ours:
        raise probe.ProbeError("이 도구가 오늘 낸 주문이 아니라 멈춥니다.", 2)
    known = living(reader, number, 2)
    told = f"취소 {known.place.broker_symbol} {number}, 남은 수량 {known.left:g}주\n"
    told += "입력할 것: 주문번호의 끝 네 자리"
    body = {"ORGN_ODNO": number, "RVSE_CNCL_DVSN_CD": "02"}
    body["PDNO"] = known.place.broker_symbol
    name = f"{mark.name}-cancel-{number}"
    ticket = Ticket("cancel", product_code.CANCEL, body, mark.with_name(name))
    confirm(reader, ticket, told, number[-4:], say)

    async def cancel_it() -> None:
        if await ask("open-orders", reader.get_pending_orders, keep) is None:
            raise probe.ProbeError("미체결을 읽지 못해 보내지 않았습니다.")
        if (
            await ask("fills", lambda: reader.get_order_history(mark.name), keep)
            is None
        ):
            raise probe.ProbeError("내역을 읽지 못해 보내지 않았습니다.")
        living(reader, number, 1)
        await reader.cancel_order(number, once=True)

    return cancel_it


def main(argv: list[str] | None = None) -> int:
    """명령의 진입점. 예상하지 못한 예외는 종류의 이름만 낸다."""
    parser = probe.QuietParser(
        description="미국 통장의 점검의 명령", allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("steps", help="절차와 메뉴", allow_abbrev=False).add_argument(
        "--json", action="store_true"
    )
    judging = commands.add_parser(
        "judge", help="요지의 초안과 판정의 표", allow_abbrev=False
    )
    judging.add_argument("place", type=Path, help="watch의 결과의 자리")
    reading = commands.add_parser(
        "watch", help="조회를 되풀이해 가린 기록을 남긴다", allow_abbrev=False
    )
    reading.add_argument(probe.CONFIRM_FLAG, dest="confirmed", action="store_true")
    reading.add_argument(
        "--minutes", type=probe._bounded(0, probe.MAX_WATCH_MINUTES), default=5
    )
    reading.add_argument(
        "--interval", type=probe._bounded(probe.MIN_INTERVAL_SECONDS, 3600), default=60
    )
    reading.add_argument("--days", type=probe._bounded(1, probe.FILLS_DAYS), default=1)
    reading.add_argument("--out", type=Path)
    ordering = commands.add_parser(
        "order", help="실제 계좌에 1주를 주문한다", allow_abbrev=False
    )
    ordering.add_argument("side", choices=list(SIDES))
    ordering.add_argument("symbol", type=probe._symbol)
    ordering.add_argument("price", type=_price)
    cancelling = commands.add_parser(
        "cancel", help="order로 낸 주문을 거둔다", allow_abbrev=False
    )
    cancelling.add_argument("number")
    for sending in (ordering, cancelling):
        sending.add_argument(probe.CONFIRM_FLAG, dest="confirmed", action="store_true")
        sending.add_argument("--out", type=Path)
        sending.set_defaults(minutes=0, interval=60, days=1)
    args = parser.parse_args(argv)
    redactor, level = probe.Redactor(), logging.root.manager.disable

    def say(text: str) -> None:
        print(redactor.scrub(text), flush=True)

    logging.disable(logging.CRITICAL)
    try:
        if args.command == "steps":
            say(json.dumps(steps(), ensure_ascii=False) if args.json else steps_text())
        elif args.command == "judge":
            drafts.judge(args.place, say)
        elif not args.confirmed:
            raise probe.ProbeError(
                f"{probe.CONFIRM_FLAG} 없이는 토큰도 받지 않습니다.", 2
            )
        else:
            going = watch if args.command == "watch" else send
            asyncio.run(going(args, redactor, say))
    except probe.ProbeError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("중단했습니다.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"예상하지 못한 오류: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        logging.disable(level)
    return 0


if __name__ == "__main__":
    sys.exit(main())
