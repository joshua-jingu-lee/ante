"""한국투자증권 해외 종목 마스터의 가짜 파일을 만드는 하나뿐인 자리 (#3923).

실제 파일의 줄이 아니라 공개된 열의 이름으로 만든 자료다. 실시간 종목의 열의 꼴만
개발자 포털의 명세의 예(``DNASAAPL``)를 따른다. 실제 줄을 받으면 여기만 바꾼다.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable, Mapping

CODES = ("NAS", "NYS", "AMS")
COLUMNS = 24
HEADER = [f"제목{number}" for number in range(1, COLUMNS + 1)]
DEFAULTS = {"NAS": "AAPL", "NYS": "KO", "AMS": "SPY"}


def row(
    code: str,
    symbol: str,
    *,
    kind: str = "2",
    currency: str = "USD",
    division: str = "",
) -> list[str]:
    """한 종목의 24칸."""
    cells = [""] * COLUMNS
    cells[0] = "US"
    cells[1] = "10"
    cells[2] = code
    cells[3] = "거래소"
    cells[4] = symbol
    cells[5] = f"D{code}{symbol}"
    cells[6] = f"한글 {symbol}"
    cells[7] = f"ENGLISH {symbol}"
    cells[8] = kind
    cells[9] = currency
    cells[22] = division
    return cells


def text(rows: Iterable[list[str]], *, newline: str = "\n", tail: str = "\n") -> str:
    return newline.join("\t".join(cells) for cells in rows) + tail


def archive(content: str | bytes, *names: str) -> bytes:
    """이름마다 같은 내용을 담은 압축."""
    data = content if isinstance(content, bytes) else content.encode("cp949")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as packed:
        for name in names:
            packed.writestr(name, data)
    return buffer.getvalue()


def member(code: str) -> str:
    return f"{code.lower()}mst.cod"


def master(code: str, rows: Iterable[list[str]]) -> bytes:
    return archive(text(rows), member(code))


def masters(rows: Mapping[str, list[list[str]]] | None = None) -> dict[str, bytes]:
    """세 파일. 주지 않은 거래소에는 기본 종목 하나를 둔다."""
    given = rows or {}
    return {
        code: master(code, given.get(code, [row(code, DEFAULTS[code])]))
        for code in CODES
    }


class FakeServer:
    """주소를 받아 바이트를 답하는 가짜 받기. 부른 주소를 적는다."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        for code, data in self.files.items():
            if url.endswith(f"/{member(code)}.zip"):
                return data
        raise AssertionError(url)
