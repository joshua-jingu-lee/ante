"""보는 실행의 결과를 표로 낸다 (#3800 — 버리는 브랜치에만 둔다). 판정은 하지 않는다."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from xml.etree import ElementTree

MARK = "PROBE-3800-2"
CELLS = "가 어긋난 칸: "


def cells(message: str) -> str:
    """끝의 단언이 적은 어긋난 칸의 이름. 그 단언의 실패가 아니면 「칸이 아니다」."""
    _, found, text = message.partition(CELLS)
    if not found:
        return "칸이 아니다"
    try:
        return ", ".join(ast.literal_eval(text))
    except (SyntaxError, ValueError):
        return "칸을 읽지 못했다"


def rows(directory: Path, fault: str) -> list[str]:
    exit_file = directory / f"probe-{fault}.exit"
    code = exit_file.read_text().strip() if exit_file.exists() else "없음"
    xml = directory / f"probe-{fault}.xml"
    if not xml.exists():
        return [f"{MARK} | {fault} | exit {code} | - | 결과 파일이 없다 | - | -"]
    found = []
    for case in ElementTree.parse(xml).iter("testcase"):
        name, seconds = case.get("name", "?"), float(case.get("time", "0"))
        bad = [child for child in case if child.tag in {"failure", "error"}]
        for child in bad:
            message = (child.get("message") or "").splitlines() or [""]
            found.append((name, seconds, child.tag, cells(message[0]), message[0]))
        if not bad:
            found.append((name, seconds, "passed", "-", "-"))
    return [
        f"{MARK} | {fault} | exit {code} | {name} | {kind} {seconds:.1f}s"
        f" | {wrong} | {first}"
        for name, seconds, kind, wrong, first in found
    ]


if __name__ == "__main__":
    print(f"{MARK} TABLE BEGIN")
    for wanted in sys.argv[2:]:
        print("\n".join(rows(Path(sys.argv[1]), wanted)))
    print(f"{MARK} TABLE END")
