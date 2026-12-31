"""공개 자료의 기록과, 저장소에서 도는 테스트의 이름을 읽는다 (#4031).

``scripts/kis_overseas_proofs.py`` 의 ``sources_lack`` 에 넣는 두 값이다.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Collection
from pathlib import Path
from typing import Any

from tests.unit.kis_overseas_replies import ROOT as REPLIES

ROOT = Path(__file__).resolve().parents[2]
FOLDER = REPLIES / "sources"
SKIPS = re.compile("skip|xfail")
Test = ast.FunctionDef | ast.AsyncFunctionDef


def read_sources(folder: Path, proofs: Any) -> dict[str, Any]:
    """그 자리의 기록 전부. 모르는 이름의 파일과 겹친 열쇠는 ``ValueError`` 다."""
    found = {}
    for path in sorted(folder.iterdir()):
        if path.name not in proofs.SOURCED:
            raise ValueError("공개 자료의 자리에 정한 이름이 아닌 것이 있다")
        found[path.name] = json.loads(
            path.read_text("utf-8"), object_pairs_hook=proofs._once
        )
    return found


def _asserts(body: list[ast.stmt]) -> bool:
    """돌아가기 앞에 늘 참이 아닌 단언이 있는가. 안에서 만든 함수의 것은 세지 않는다."""
    for node in body:
        if isinstance(node, ast.Return | ast.Raise):
            return False
        if isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant):
            return True
        if not isinstance(node, Test | ast.ClassDef):
            if _asserts(
                [n for n in ast.iter_child_nodes(node) if isinstance(n, ast.stmt)]
            ):
                return True
    return False


def _empty(mark: ast.expr) -> bool:
    """빈 목록을 글자로 준 매개변수의 표지인가. 둘째 인자나 이름으로 준 것이다."""
    if not isinstance(mark, ast.Call):
        return False
    named = [k.value for k in mark.keywords if k.arg in ("argvalues", "values")]
    return any(
        isinstance(given, ast.List | ast.Tuple) and not given.elts
        for given in [*mark.args[1:2], *named]
    )


def living(source: str) -> set[str]:
    """그 글에서 도는 테스트의 이름. 건너뛰거나 실패를 받는 표지, 단언이 없는 몸,
    빈 매개변수면 뺀다.

    모듈의 표지는 그 파일의 전부를 뺀다. 이름만 보므로 몸에서 건너뛰는 것도 뺀다.
    안쪽 함수나 도우미의 단언은 세지 않는다. 이름이 적힌 테스트는 몸에 바로 단언을
    둔다."""
    found: dict[str, bool] = {}
    for node in ast.parse(source).body:
        if isinstance(node, Test):
            found[node.name] = (
                SKIPS.search(ast.unparse(node)) is None
                and _asserts(node.body)
                and not any(map(_empty, node.decorator_list))
            )
        elif isinstance(node, ast.ClassDef):
            continue
        elif SKIPS.search(ast.unparse(node)):
            return set()
    return {name for name, runs in found.items() if runs}


def living_tests(root: Path, names: Collection[str]) -> set[str]:
    """``tests/unit`` 에서 도는 그 이름의 테스트의 ``파일::이름``."""
    found = set()
    for path in sorted((root / "tests" / "unit").rglob("test_*.py")):
        source = path.read_text("utf-8")
        if any(f"def {name}(" in source for name in names):
            file = path.relative_to(root).as_posix()
            found |= {f"{file}::{name}" for name in living(source) & {*names}}
    return found


def lacking(proofs: Any, today: str) -> list[str]:
    """저장소의 지금의 기록과 테스트로 본 ``sources_lack`` 의 답."""
    sources = read_sources(FOLDER, proofs)
    named = {t.split("::")[-1] for one in sources.values() for t in one["reveals"]}
    tests = living_tests(ROOT, {*proofs.REVEALS, *named})
    return list(proofs.sources_lack(sources, tests, today))
