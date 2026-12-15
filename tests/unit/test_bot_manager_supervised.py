"""관리자의 새 길(``BotManager(supervised=True)``)의 사례 (#3592).

운영은 이 길을 켜지 않는다(구조 테스트). 새 길의 관리자는 봇마다 감독자 하나와 실제
실행기 하나를 두고, 명령을 감독자의 의도로 넣는다. 시간은 주입한 가짜 시계뿐이다.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "ante"


def _manager_calls() -> list[tuple[str, int, ast.Call]]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else None
            if isinstance(func, ast.Attribute):
                name = func.attr
            if name == "BotManager":
                found.append((str(path.relative_to(SRC)), node.lineno, node))
    return found


def test_supervised_not_wired_in_production() -> None:
    calls = _manager_calls()
    assert calls, "운영의 BotManager 생성 자리를 찾지 못했다"
    wired = [
        (path, line)
        for path, line, call in calls
        if any(k.arg in ("supervised", None) for k in call.keywords)
    ]
    assert wired == []
