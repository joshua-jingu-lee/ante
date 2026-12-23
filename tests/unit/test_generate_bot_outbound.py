"""``scripts/generate_bot_outbound.py``의 머리, 표의 값, 실패, ``--check`` 테스트."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ante.bot import outbound

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _ROOT / "scripts" / "generate_bot_outbound.py"
_COMMAND = "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_outbound.py"


@pytest.fixture(scope="module")
def gen() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_bot_outbound", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_committed_document_is_current(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert gen.render_bot_outbound() == committed


def test_header_follows_other_generated_documents(gen: ModuleType) -> None:
    head = gen.render(outbound).splitlines()[:8]
    assert head[0] == "# Ante Bot Outbound"
    assert head[4] == (
        "> 이 문서는 `scripts/generate_bot_outbound.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 판정의 표를 수정한 뒤 재생성하세요."
    )
    assert head[6:8] == [
        f"> 생성 명령: `{_COMMAND}`",
        f"> Check 명령: `{_COMMAND} --check`",
    ]


def test_answer_cells_read_the_judgement(gen: ModuleType) -> None:
    text = gen.render(outbound)
    label = gen.KIND_LABELS["MODIFY"]
    row = next(line for line in text.splitlines() if line.startswith(f"| {label} |"))
    assert row.split(" | ")[1:] == ["버린다", "버린다", "버린다", "둔다 |"]


def test_gateway_cells_read_the_departure_table(gen: ModuleType) -> None:
    text = gen.render(outbound)
    for departure in outbound.Departure:
        label = gen.DEPARTURE_LABELS[departure.name]
        row = next(x for x in text.splitlines() if x.startswith(f"| {label} |"))
        want = [
            gen.ANSWER_LABELS[outbound.DEPARTURES[(departure, s)].name]
            for s in outbound.Standing
        ]
        assert row.strip("| ").split(" | ")[1:] == want


def test_a_missing_departure_pair_fails_the_generation(gen: ModuleType) -> None:
    table = dict(outbound.DEPARTURES)
    del table[(outbound.Departure.MODIFY, outbound.Standing.ABSENT)]
    broken = SimpleNamespace(**{**vars(outbound), "DEPARTURES": table})
    with pytest.raises(gen.GenerationError, match="관문의 표에 빠진 짝"):
        gen.render(broken)


def test_a_missing_pair_or_label_fails_the_generation(gen: ModuleType) -> None:
    table = dict(outbound.OUTBOUND)
    del table[(outbound.Kind.CANCEL, outbound.Phase.OPEN)]
    broken = SimpleNamespace(**{**vars(outbound), "OUTBOUND": table})
    with pytest.raises(gen.GenerationError, match="빠진 짝"):
        gen.render(broken)
    with pytest.raises(gen.GenerationError, match="이름의 낱말"):
        gen._label({}, outbound.Kind.CANCEL)


def test_check_reports_a_stale_document(gen: ModuleType, tmp_path: Path) -> None:
    stale = tmp_path / "bot-outbound.md"
    stale.write_text("옛 글\n", encoding="utf-8")
    assert gen.main(["--check", "--output", str(stale)]) == 1
    gen.main(["--output", str(stale)])
    assert gen.main(["--check", "--output", str(stale)]) == 0
