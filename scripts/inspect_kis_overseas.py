#!/usr/bin/env python3
"""미국 통장의 실제 계좌의 점검의 읽는 명령 (#4031). 유지관리자만 실행한다.

``steps`` 는 절차와 메뉴를, ``watch`` 는 제품의 조회의 가린 기록을, ``judge`` 는 요지의
초안과 판정의 표를 낸다. 주문과 정정과 취소는 보내기 전에 끝낸다. 규칙의 정본은
``docs/specs/broker-adapter/09-kis-overseas-adapter.md`` 「실제 계좌의 점검」이다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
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
    "한 현지 날짜 안에서 체결되는 매수 1주는 프리장에, 체결되지 않을 1주는 정규장의 "
    "한국의 자정 앞에, 그 취소는 자정 뒤에, 매도는 애프터장에 둔다.",
    "프리장의 매수는 정규장의 바로 앞에, 나머지는 경계의 바로 뒤에 둔다.",
    "정규장의 한국의 자정 앞: 한국 시각 겨울 23:30부터 24:00, "
    "서머타임 22:30부터 24:00.",
    "애프터장의 매도: 한국 시각 겨울 06:00부터 07:00, 서머타임 05:00부터 07:00. "
    "서머타임이면 06:00 뒤가 더 세다.",
    "자정 뒤에 내면 정규장의 자정 앞의 구간이 비어 그 날만으로는 NUMBER_ONCE가 서지 "
    "않는다. 빈 경계는 B1(지난 내역, 그래도 비면 주문을 더)로 채운다.",
    "번호의 근거는 취소를 보내는 명령의 행이 있어야 선다. 그 명령이 생기기 전에는 "
    "서지 않는다.",
    "정규장이 일찍 끝나는 날에는 하지 않는다.",
    "체결되는 1주는 NYSE의 종목으로 권한다. 실전의 NASD의 범위가 함께 답이 나온다.",
    "주문은 증권사의 앱에서 낸다. watch는 주문의 앞에 켜 두고, 자정의 앞뒤와 체결의 "
    "앞뒤에 걸치게 한다. 앞의 읽기에 없던 행만 새 주문으로 본다.",
    "judge는 요지의 초안을 결과의 자리의 proofs에 둔다. 사람이 채우는 칸을 고친 뒤 "
    "다시 부른다. 있는 파일은 덮지 않는다. 지우면 다시 만든다.",
    "한국 07:00 뒤의 읽기가 있어야 그 날의 모든 행으로 적는다. 저장소로는 경계를 "
    "채우는 데 쓴 날의 요지만 옮긴다.",
)


def steps() -> dict[str, Any]:
    """절차, 항목마다 채우는 쪽, 메뉴. 메뉴는 판정의 파일의 값에서 읽는다."""
    menu, needed = [], {name: more for name, (more, _) in proofs.FEATURES.items()}
    for name, more in {proofs.LIVE: set(), **needed}.items():
        listed = sorted(p.name for p in proofs.LIVE_PROOFS | more)
        menu.append({"opens": name, "proofs": listed, "items": [*proofs.LIVE_ITEMS]})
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


class Reader(product_code.KISOverseasAdapter):
    """조회의 표의 GET만 보내고 응답의 원문을 가려 남기는 제품의 어댑터."""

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
        query = READS.get(url)
        if method != "GET" or query is None or headers.get("tr_id") != query.live_tr_id:
            raise probe.ProbeError("조회의 표에 없는 요청이라 보내지 않았습니다.")
        asked = {"name": query.name, "method": method, "path": query.path}
        shown = self._redactor.params(params)
        _ASKED.set({**asked, "tr_id": query.live_tr_id, "params": shown})
        return await super()._send_http(
            method, url, headers, params, json_data, timeout
        )

    async def _handle_response(self, response: Any) -> Row:
        asked, raw = _ASKED.get(), await response.read()
        payload = probe.parse_object(raw)
        self.said_no |= refused(response.status, payload)
        listed = next(q for q in probe.QUERIES if q.name == asked["name"])
        body: Row = {"body_omitted": probe.BODY_OMITTED, "body_bytes": len(raw)}
        if payload is not None:
            body = {"body": self._redactor.body(payload, listed)}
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


async def look(reader: Reader, days: int, keep: Callable[[Row], None]) -> bool:
    """한 번의 읽기. 내역은 한국의 오늘까지와 현지의 오늘까지다. 하나라도 되면 참."""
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
    worked = reader.said_no = False
    for name, ask in asks:
        error = ""
        try:
            await ask()
        except probe.ProbeError:
            raise
        except Exception as exc:
            error = type(exc).__name__
        worked = worked or not error
        keep({"name": name, "error": error, **probe._received_at(clock.now(UTC))})
    return worked


async def watch(
    args: argparse.Namespace, redactor: probe.Redactor, say: Callable[[str], None]
) -> None:
    """토큰을 받고 정한 동안 되풀이해 읽는다. 읽을 때마다 한 줄씩 남긴다."""
    out = probe.refuse_repository(args.out or probe.default_out())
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
        tick, failed = probe._monotonic(), 0
        for count in range(args.minutes * 60 // args.interval + 1):
            while (left := tick + count * args.interval - probe._monotonic()) > 0:
                await probe._sleep(left)
            worked = await look(reader, args.days, keep)
            failed = 0 if worked else failed + reader.said_no
            say(f"읽기 {count + 1}: {'받음' if worked else '실패'}")
            if failed >= probe.MAX_REPEATED_ERROR_ROUNDS:
                raise probe.ProbeError("모든 조회가 연달아 실패해 멈춥니다.")
    finally:
        await reader.disconnect()
        store.close()


def main(argv: list[str] | None = None) -> int:
    """명령의 진입점. 예상하지 못한 예외는 종류의 이름만 낸다."""
    parser = probe.QuietParser(
        description="미국 통장의 점검의 읽는 명령", allow_abbrev=False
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
            asyncio.run(watch(args, redactor, say))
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
