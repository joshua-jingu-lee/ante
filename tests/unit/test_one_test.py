"""칸을 모아 도는 도우미가 칸을 빠뜨리거나 실패를 삼키지 않음을 잠근다 (#4031)."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from tests.unit._one_test import in_one_test


def test_every_cell_runs_and_every_failure_is_told(tmp_path: Path) -> None:
    ran: list[tuple[int, str]] = []

    @in_one_test("name", ["a", "b"])
    @in_one_test(("number", "word"), [(1, "x"), (2, "y"), (3, "z")], ids=list("pqr"))
    def check(number: int, word: str, name: str, tmp_path: Path) -> None:
        assert not [*tmp_path.iterdir()]
        (tmp_path / word).touch()
        ran.append((number, name))
        if number == 2:
            with pytest.raises(ValueError):
                pass
        assert number != 3 or name != "b", "셋째"

    assert list(inspect.signature(check).parameters) == ["tmp_path"]
    with pytest.raises(AssertionError) as told:
        check(tmp_path=tmp_path)
    assert ran == [(n, name) for name in "ab" for n in (1, 2, 3)]
    said = str(told.value)
    assert said.count("[q] Failed") == 2 and said.count("셋째") == 1
    assert "[p]" not in said and "['a'] " in said and "['b'] " in said
    with pytest.raises(AssertionError, match="칸이 없다"):
        in_one_test("name", [])


def test_a_skipped_cell_is_a_failure_and_the_rest_still_run() -> None:
    ran = []

    @in_one_test("number", [1, 2, 3])
    def check(number: int) -> None:
        ran.append(number)
        if number == 2:
            pytest.skip("둘째")

    with pytest.raises(AssertionError, match=r"\[2\] Skipped: 둘째"):
        check()
    assert ran == [1, 2, 3]
