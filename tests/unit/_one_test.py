"""매개변수의 칸을 테스트 하나 안에서 모두 돌고 실패한 칸을 모아 단언한다 (#4031).

CI에서는 테스트마다 정리의 시간이 따로 든다. 가벼운 칸 수십 개를 저마다의 테스트로
펼치면 칸의 셈보다 정리가 오래 걸린다. 받는 인자는 ``pytest.mark.parametrize`` 와 같다.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest

CAUGHT = (Exception, pytest.fail.Exception, pytest.skip.Exception)
"건너뛴 칸도 실패로 센다. 그러지 않으면 남은 칸을 돌지 않고 전체를 건너뛴다."


def in_one_test(
    names: str | tuple[str, ...], values: Iterable[Any], ids: Any = None
) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """칸마다 부른다. ``tmp_path`` 를 받는 함수에는 칸마다 빈 하위 디렉터리를 준다."""
    keys = tuple(names.split(",")) if isinstance(names, str) else names
    cells = [value if len(keys) > 1 else (value,) for value in values]
    assert cells, "칸이 없다"
    named = ids is not None and not callable(ids)
    shown = list(ids) if named else [", ".join(map(repr, one)) for one in cells]

    def wrap(check: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(check)
        def run_all(**fixtures: Any) -> None:
            failed = {}
            for count, (name, cell) in enumerate(zip(shown, cells, strict=True)):
                given = {**fixtures, **dict(zip(keys, cell, strict=True))}
                if "tmp_path" in fixtures:
                    given["tmp_path"] = Path(fixtures["tmp_path"]) / f"cell{count}"
                    given["tmp_path"].mkdir()
                try:
                    check(**given)
                except CAUGHT as error:
                    failed[name] = f"{type(error).__name__}: {error}"[:2000]
            if failed:
                told = "\n".join(f"[{name}] {why}" for name, why in failed.items())
                raise AssertionError(told)

        plain = inspect.signature(check)
        left = [one for key, one in plain.parameters.items() if key not in keys]
        run_all.__signature__ = plain.replace(parameters=left)  # type: ignore[attr-defined]
        return run_all

    return wrap
