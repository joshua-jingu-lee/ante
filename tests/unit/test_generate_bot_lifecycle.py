"""``scripts/generate_bot_lifecycle.py``의 결정성·대표 상태·``--check`` 테스트.

생성 문서의 값은 전이 모델에서 온다. 생성기가 손으로 가지는 것은 대표 상태의
이름, 기대 단계, 거기 닿는 사건의 열뿐이고, 그 열이 실제로 닿는지는 여기서 잠근다.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ante.bot import lifecycle
from ante.bot.config import BotStatus

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _ROOT / "scripts" / "generate_bot_lifecycle.py"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_CHECK_COMMAND = "python scripts/generate_bot_lifecycle.py --check"
_COMMAND = "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_lifecycle.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gen() -> ModuleType:
    return _load("generate_bot_lifecycle", _SCRIPT_PATH)


def test_each_route_reaches_its_expected_stage(gen: ModuleType) -> None:
    table = {route.name: route for route in gen.routes(lifecycle)}
    missed = []
    for name, route in table.items():
        state = gen.reach(lifecycle, route, table)
        if state.stage is not route.expected:
            missed.append(f"{name}: {route.expected.name}, 닿은 곳 {state.stage.name}")
    assert missed == []


def test_there_are_fourteen_routes_with_distinct_names(gen: ModuleType) -> None:
    names = [route.name for route in gen.routes(lifecycle)]
    assert len(names) == 14
    assert len(set(names)) == len(names)


def test_every_stage_appears_among_routes(gen: ModuleType) -> None:
    table = {route.name: route for route in gen.routes(lifecycle)}
    reached = {gen.reach(lifecycle, route, table).stage for route in table.values()}
    assert reached == set(lifecycle.Stage)


def test_drive_to_end_finishes_within_sixteen_steps(gen: ModuleType) -> None:
    assert gen.MAX_DRIVE_STEPS == 16
    table = {route.name: route for route in gen.routes(lifecycle)}
    for route in table.values():
        state = gen.reach(lifecycle, route, table)
        final, walked, _effects = gen.drive(lifecycle, state)
        assert walked <= 16, route.name
        assert final.stage not in (lifecycle.Stage.STOPPING, lifecycle.Stage.DELETING)


def test_every_reason_has_a_stop_reason_row(gen: ModuleType) -> None:
    rows = gen.reason_routes(lifecycle)
    assert list(rows) == list(lifecycle.Reason)


def test_committed_document_is_current(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert gen.render_bot_lifecycle() == committed


def test_header_follows_other_generated_documents(gen: ModuleType) -> None:
    head = gen.render(lifecycle).splitlines()[:8]
    assert head == [
        "# Ante Bot Lifecycle",
        "",
        "봇의 전이 모델(`src/ante/bot/lifecycle.py`)을 사람이 읽는 요약으로 정리한 "
        "문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_bot_lifecycle.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 전이 모델을 수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{_COMMAND}`",
        f"> Check 명령: `{_COMMAND} --check`",
    ]


def _section_rows(text: str, start: str, end: str) -> dict[str, list[str]]:
    body = text[text.index(start) : text.index(end)]
    rows: dict[str, list[str]] = {}
    for line in body.splitlines():
        if line.startswith("| ") and not line.startswith("| ---"):
            cells = line.strip("| ").split(" | ")
            rows[cells[0].removesuffix("(주)")] = cells
    return rows


_WAITED_START = ("정지 중", "정지 중, 시작을 기다림", "한도 소진의 정지 중")
_REFUSED_START = (
    "정지 중, 삭제로 감",
    "삭제 중",
    "삭제 멈춤",
    "삭제됨",
    "계좌 정지 중의 쉼",
    "종료 중의 쉼",
)


def test_run_effect_cells_read_the_effects_after_waiting(gen: ModuleType) -> None:
    rows = _section_rows(gen.render(lifecycle), "## 7.", "## 8.")
    effect = {name: cells[2] for name, cells in rows.items()}
    wrong = [
        n for n in _WAITED_START if not effect[n].startswith("정리 뒤 발행과 알림 있음")
    ]
    assert wrong == []
    assert effect["재시작 대기"].startswith("발행과 알림 없음")
    assert effect["생성됨"].startswith("발행과 알림 있음")
    refused = [n for n in _REFUSED_START if effect[n] != "거부, 효과 없음"]
    assert refused == []


SPEC_POINTED_SECTIONS = [
    "## 1. 보이는 상태와 그 전이",
    "## 2. 단계와 사유",
    "## 3. 정지의 사유별 단계",
    "## 4. 삭제의 단계와 멈춤 단계",
    "## 5. 단계마다의 효과와 기한",
    "## 6. 대표 상태",
    "## 7. 명령과 사건의 답",
    "## 8. 실행의 실패",
    "## 9. 멈춘 사유",
    "## 10. 이름 붙은 집합",
]
"스펙(bot 03)이 표의 번호로 가리키는 절. 번호나 표제가 바뀌면 그 가리킴을 함께 고친다."


def test_section_numbers_and_titles_are_fixed(gen: ModuleType) -> None:
    text = gen.render(lifecycle)
    titles = [line for line in text.splitlines() if line.startswith("## ")]
    assert titles == SPEC_POINTED_SECTIONS


SPEC_POINTED_ROWS = {
    "## 6.": ("생성됨", "정지됨", "서버 재시작 뒤"),
    "## 7.": ("정지 중", "정지 중, 시작을 기다림", "재시작 대기"),
}
"스펙(bot 03)이 표 6과 표 7에서 이름으로 가리키는 행."


def test_rows_named_by_the_spec_exist(gen: ModuleType) -> None:
    text = gen.render(lifecycle)
    ends = {"## 6.": "## 7.", "## 7.": "## 8."}
    missing = [
        (start, name)
        for start, names in SPEC_POINTED_ROWS.items()
        for name in names
        if name not in _section_rows(text, start, ends[start])
    ]
    assert missing == []


def test_waiting_cells_carry_the_end_after_that_intent(gen: ModuleType) -> None:
    rows = _section_rows(gen.render(lifecycle), "## 7.", "## 8.")
    stopping = rows["정지 중"]
    assert "끝까지 밟으면 8걸음, `DELETED` · `deleted`, 성공" in stopping[4]
    assert "끝까지 밟으면 4걸음, `IDLE` · `stopped`, 성공, 집계" in stopping[3]
    assert "끝까지 밟으면 4걸음, `RUNNING` · `running`, 성공" in stopping[1]


def test_stop_of_a_resting_bot_answers_an_empty_tally(gen: ModuleType) -> None:
    rows = _section_rows(gen.render(lifecycle), "## 7.", "## 8.")
    resting = [rows[name][3] for name in ("생성됨", "정지됨", "서버 재시작 뒤")]
    assert resting == ["`IDLE`, 성공, 빈 집계"] * 3


def test_unknown_event_class_fails_generation(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    @dataclasses.dataclass(frozen=True)
    class Surprise:
        pass

    fake = type("Alias", (), {"__value__": lifecycle.Event.__value__ | Surprise})
    monkeypatch.setattr(lifecycle, "Event", fake)
    with pytest.raises(gen.GenerationError, match="Surprise"):
        gen.render(lifecycle)


def test_dropping_an_unlisted_event_fails_generation(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    fewer = dict(gen.UNLISTED_EVENTS)
    fewer.pop("Deadline")
    monkeypatch.setattr(gen, "UNLISTED_EVENTS", fewer)
    with pytest.raises(gen.GenerationError, match="Deadline"):
        gen.render(lifecycle)


def test_command_columns_follow_desired(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    fewer = dict(gen.DESIRED_LABELS)
    fewer.pop("DELETE")
    monkeypatch.setattr(gen, "DESIRED_LABELS", fewer)
    with pytest.raises(gen.GenerationError, match="DELETE"):
        gen.render(lifecycle)


def test_every_shown_status_appears_among_routes(gen: ModuleType) -> None:
    table = {route.name: route for route in gen.routes(lifecycle)}
    shown = {gen.reach(lifecycle, route, table).shown for route in table.values()}
    assert shown == set(BotStatus)


def test_render_twice_is_identical(gen: ModuleType) -> None:
    assert gen.render(lifecycle) == gen.render(lifecycle)


def test_shown_pairs_rows_follow_enum_order(gen: ModuleType) -> None:
    order = list(BotStatus)
    expected = sorted(
        lifecycle.SHOWN_PAIRS, key=lambda p: (order.index(p[0]), order.index(p[1]))
    )
    text = gen.render(lifecycle)
    rows = [f"| `{a.value}` | `{b.value}` |" for a, b in expected]
    positions = [text.index(row) for row in rows]
    assert positions == sorted(positions)


def test_unreached_route_fails_generation(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = gen.routes

    def broken(model: ModuleType) -> tuple[object, ...]:
        found = list(original(model))
        found[0] = dataclasses.replace(found[0], expected=lifecycle.Stage.DELETED)
        return tuple(found)

    monkeypatch.setattr(gen, "routes", broken)
    with pytest.raises(gen.GenerationError, match="생성됨"):
        gen.render(lifecycle)


def test_missing_stage_fails_generation(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = gen.routes

    def fewer(model: ModuleType) -> tuple[object, ...]:
        return tuple(
            route
            for route in original(model)
            if route.expected is not lifecycle.Stage.RESTART_WAIT
        )

    monkeypatch.setattr(gen, "routes", fewer)
    with pytest.raises(gen.GenerationError, match="RESTART_WAIT"):
        gen.render(lifecycle)


def test_long_drive_fails_generation(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gen, "MAX_DRIVE_STEPS", 1)
    with pytest.raises(gen.GenerationError):
        gen.render(lifecycle)


def test_check_fails_when_stop_plan_row_changes(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "bot-lifecycle.md"
    output.write_text(gen.render(lifecycle), encoding="utf-8")
    shorter = lifecycle.STOP_PLAN[lifecycle.Reason.SHUTDOWN][1:]
    monkeypatch.setitem(lifecycle.STOP_PLAN, lifecycle.Reason.SHUTDOWN, shorter)
    assert gen._check_output(output, gen.render(lifecycle)) == 1


def test_check_fails_when_shown_pair_changes(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "bot-lifecycle.md"
    output.write_text(gen.render(lifecycle), encoding="utf-8")
    pairs = lifecycle.SHOWN_PAIRS - {(BotStatus.ERROR, BotStatus.DELETED)}
    monkeypatch.setattr(lifecycle, "SHOWN_PAIRS", pairs)
    assert gen._check_output(output, gen.render(lifecycle)) == 1


def test_named_set_rows_come_from_the_model(gen: ModuleType) -> None:
    text = gen.render(lifecycle)
    assert "| `ALIVE_SHOWN` | `running`, `stopping` |" in text
    assert "| `RESTING_SHOWN` | `created`, `stopped` |" in text
    assert "| `STOPPABLE_SHOWN` | `running`, `stopping`, `error` |" in text
    assert "어느 집합에도 들지 않는 보이는 상태: `deleted`." in text


def test_check_fails_when_a_named_set_changes(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "bot-lifecycle.md"
    output.write_text(gen.render(lifecycle), encoding="utf-8")
    fewer = lifecycle.ALIVE_SHOWN - {BotStatus.STOPPING}
    monkeypatch.setitem(lifecycle.NAMED_SHOWN, "ALIVE_SHOWN", fewer)
    assert gen._check_output(output, gen.render(lifecycle)) == 1


def _run(
    *args: str, home: Path, cwd: Path = _ROOT, hashseed: str = "0"
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["ANTE_CONFIG_DIR"] = str(home / "ante-config")
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(_ROOT / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = hashseed
    return subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_output_is_byte_identical_across_hash_seed_and_cwd(
    gen: ModuleType, tmp_path: Path
) -> None:
    first = _run("--stdout", home=tmp_path, hashseed="0")
    second = _run("--stdout", home=tmp_path, cwd=tmp_path, hashseed="12345")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert first.stdout == second.stdout
    assert first.stdout == gen.render_bot_lifecycle()


def test_check_exit_codes(tmp_path: Path) -> None:
    output = tmp_path / "bot-lifecycle.md"
    assert _run("--output", str(output), home=tmp_path).returncode == 0
    assert _run("--check", "--output", str(output), home=tmp_path).returncode == 0
    text = output.read_text(encoding="utf-8")
    output.write_text(text.replace("정지", "정치", 1), encoding="utf-8")
    stale = _run("--check", "--output", str(output), home=tmp_path)
    assert stale.returncode == 1
    assert "is stale." in stale.stdout
    assert f"Run: {_COMMAND}" in stale.stdout
    missing = _run("--check", "--output", str(tmp_path / "absent.md"), home=tmp_path)
    assert missing.returncode == 1


def test_check_and_stdout_are_exclusive(tmp_path: Path) -> None:
    result = _run("--check", "--stdout", home=tmp_path)
    assert result.returncode == 2
    assert "cannot be used together" in result.stderr


def test_ci_lint_job_runs_the_check() -> None:
    workflow = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    runs = [
        str(step.get("run", ""))
        for step in workflow["jobs"]["lint"]["steps"]
        if step.get("name") == "Generated artifact sync check"
    ]
    assert len(runs) == 1
    assert _CHECK_COMMAND in runs[0].splitlines()
