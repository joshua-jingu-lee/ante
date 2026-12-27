"""해외 조회의 고정 자료를 읽는 하나뿐인 자리 (#3932, #3937, #3942, #3943).

``tests/fixtures/kis_overseas`` 의 ``spec`` 은 개발자 포털의 명세의 예시이고
``synthetic`` 은 만든 자료, ``observed`` 는 실제 응답이다. ``observed`` 는 아직 없다.
한 파일은 조회 도구의 기록 하나와 같은 꼴(``request`` 의 ``name`` 과 ``params``,
``response`` 의 ``body``)이고, 파일을 넣으면 같은 테스트가 그것도 돌린다.
"""

from __future__ import annotations

import copy
import functools
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tests.unit.kis_overseas_wire import Reply

ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "kis_overseas"
NEW_YORK = ZoneInfo("America/New_York")
KOREA = ZoneInfo("Asia/Seoul")


def records(name: str) -> dict[str, dict[str, Any]]:
    """그 이름의 조회의 기록들. 열쇠는 폴더와 파일의 이름이다."""
    found = {}
    for folder in ("spec", "synthetic", "observed"):
        for path in sorted((ROOT / folder).glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["request"]["name"] == name:
                found[f"{folder}/{path.stem}"] = record
    return found


def price_body(**output: Any) -> dict[str, Any]:
    """명세의 예시의 현재가의 본문에서 ``output`` 의 칸을 바꾼 것."""
    body = copy.deepcopy(records("price")["spec/price"]["response"]["body"])
    body["output"].update(output)
    return dict(body)


def holding_row(symbol: str = "TSLA", **cells: Any) -> dict[str, Any]:
    """명세의 예시의 보유의 첫 행에서 종목과 칸을 바꾼 것."""
    body = records("balance")["spec/balance"]["response"]["body"]
    return {**body["output1"][0], "ovrs_pdno": symbol, **cells}


def empty_row(**cells: Any) -> dict[str, Any]:
    """명세의 예시의 수량이 0인 행."""
    body = records("balance")["spec/balance"]["response"]["body"]
    return {**body["output1"][1], **cells}


def buyable_output(**cells: Any) -> dict[str, Any]:
    """만든 자료의 매수 가능 금액의 ``output`` 에서 칸을 바꾼 것."""
    body = records("buyable")["synthetic/buyable"]["response"]["body"]
    return {**body["output"], **cells}


def open_order_row(**cells: Any) -> dict[str, Any]:
    """명세의 예시의 미체결의 첫 행에서 칸을 바꾼 것."""
    body = records("open-orders")["spec/open-orders"]["response"]["body"]
    return {**body["output"][0], **cells}


def blank_order_row(**cells: Any) -> dict[str, Any]:
    """명세의 예시의 체결 내역의 빈 틀에서 칸을 바꾼 것."""
    body = records("fills")["spec/fills-empty"]["response"]["body"]
    return {**body["output"], **cells}


def bars_body(name: str, rows: list[Any], **output1: Any) -> dict[str, Any]:
    """명세의 예시의 봉의 본문에서 행을 바꾼 것. ``rsym`` 은 비운다."""
    body = copy.deepcopy(records(name)[f"spec/{name}"]["response"]["body"])
    return {**body, "output1": {"rsym": "", **output1}, "output2": rows}


@functools.cache
def _first(name: str) -> dict[str, Any]:
    """명세의 예시의 봉의 첫 행. 받은 것을 고치지 않는다."""
    return dict(records(name)[f"spec/{name}"]["response"]["body"]["output2"][0])


def daily_row(day: date, **cells: Any) -> dict[str, Any]:
    """명세의 예시의 일봉의 첫 행을 그 날짜로 옮긴 것."""
    return {**_first("daily"), "xymd": day.strftime("%Y%m%d"), **cells}


def minute_row(local: datetime, **cells: Any) -> dict[str, Any]:
    """명세의 예시의 분봉의 첫 행을 그 현지 시각으로 옮긴 것."""
    korea = local.replace(tzinfo=NEW_YORK).astimezone(KOREA)
    return {
        **_first("minutes"),
        "xymd": local.strftime("%Y%m%d"),
        "xhms": local.strftime("%H%M%S"),
        "kymd": korea.strftime("%Y%m%d"),
        "khms": korea.strftime("%H%M%S"),
        **cells,
    }


class BarServer:
    """가진 행의 목록에서 기준으로 답을 셈하는 증권사. 최신이 앞이다.

    ``reads`` 는 기준을 읽는 법이다: ``local`` 은 현지의 그 시각을 포함하고,
    ``exclusive`` 는 제외하며, ``korea`` 와 ``utc`` 는 기준을 그 시각으로 읽는다.
    ``sizes`` 는 쪽마다 줄여서 내는 행의 수이고, 다 쓰면 한 번에 받는 수다.
    """

    def __init__(
        self,
        name: str,
        rows: list[dict[str, Any]],
        reads: str = "local",
        sizes: tuple[int, ...] = (),
    ) -> None:
        self.name = name
        self.rows = rows
        self.reads = reads
        self.sizes = sizes
        self.asked: list[dict[str, str]] = []

    def __call__(self, params: dict[str, str]) -> Reply:
        self.asked.append(dict(params))
        return Reply.of(bars_body(self.name, self.answer(params)))

    def answer(self, params: dict[str, str]) -> list[dict[str, Any]]:
        daily = self.name == "daily"
        base = params["BYMD" if daily else "KEYB"]
        size = 100 if daily else int(params["NREC"])
        if len(self.asked) <= len(self.sizes):
            size = self.sizes[len(self.asked) - 1]
        ahead = {"korea": 14, "utc": 5}.get(self.reads, 0)
        if ahead and base:
            local = datetime.strptime(base, "%Y%m%d%H%M%S") - timedelta(hours=ahead)
            base = local.strftime("%Y%m%d%H%M%S")
        kept = [
            row
            for row in self.rows
            if not base
            or self._at(row) < base
            or (self._at(row) == base and self.reads != "exclusive")
        ]
        return sorted(kept, key=self._at, reverse=True)[:size]

    def _at(self, row: dict[str, Any]) -> str:
        return str(row["xymd"]) + str(row.get("xhms", ""))
