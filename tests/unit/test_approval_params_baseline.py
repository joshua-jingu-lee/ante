"""결재 요청 매개변수 처리의 결과가 고치기 전의 고정 자료와 칸마다 같다 (#3547).

고정 자료(``tests/fixtures/approval_params_baseline.json``)는 고치기 전의 코드에서
``tests.unit.approval_params_matrix``로 한 번 뽑았다. 어긋나는 칸은 코드를 고친다 —
고정 자료를 다시 뽑지 않는다. 의존성은 모두 가짜이고 DB는 임시 디렉터리에 있다.
판정으로 바뀐 칸은 고정 자료를 그대로 두고 ``approval_params_overrides.json``의
새 기록을 겹친다 — 그 칸의 집합은 첫 조각의 리터럴 셋과 #3575·#3579의 술어들
(``tests.unit.approval_params_changes``, #3593·#3658·#3654 포함)가 고른 칸이고 수는
리터럴로 잠근다(#3690의 예산 변경의 봇의 확인 포함).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import approval_params_changes as changes
from tests.unit import approval_params_matrix as matrix

_CELLS = matrix.cells()
_OVERRIDES = matrix.FIXTURE.with_name("approval_params_overrides.json")
_FIRST_SLICE = {
    "budget_change-18-evaluate-on",
    "budget_change-63-evaluate-on",
    "budget_change-64-evaluate-on",
}
_BOT_CHANGED = set(changes.changed_cells())
_ACCOUNT_CHANGED = set(changes.account_changed_cells())
_STRATEGY_CHANGED = set(changes.strategy_changed_cells())
_BOT_CREATE_CHANGED = set(changes.bot_create_changed_cells())
_STOP_REASON_CHANGED = set(changes.stop_reason_changed_cells())
_RESUME_CHECK_CHANGED = set(changes.resume_check_changed_cells())
_BUDGET_TARGET_CHANGED = set(changes.budget_target_changed_cells())
_OVERRIDDEN = (
    _FIRST_SLICE
    | _BOT_CHANGED
    | _ACCOUNT_CHANGED
    | _STRATEGY_CHANGED
    | _BOT_CREATE_CHANGED
    | _STOP_REASON_CHANGED
    | _RESUME_CHECK_CHANGED
    | _BUDGET_TARGET_CHANGED
)
_APPROVAL_REASON = ["IntentReason", "<IntentReason.APPROVAL: 'approval'>"]
_FORMAT_TAIL = "는 문자열이어야 합니다"


@pytest.fixture(scope="module")
def _baseline() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = json.loads(
        matrix.FIXTURE.read_text(encoding="utf-8")
    )
    return loaded


@pytest.fixture(scope="module")
def _expected(_baseline: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    return _baseline | {name: entry["record"] for name, entry in overrides.items()}


def test_overrides_are_exactly_the_judged_cells() -> None:
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    assert set(overrides) == _OVERRIDDEN
    assert len(_BOT_CHANGED) == 185
    assert len(_ACCOUNT_CHANGED) == 51
    assert len(_STRATEGY_CHANGED) == 80
    assert len(_BOT_CREATE_CHANGED) == 71
    assert len(_STOP_REASON_CHANGED) == 24
    assert len(_RESUME_CHECK_CHANGED) == 3
    assert len(_BUDGET_TARGET_CHANGED) == 91
    assert len(overrides) == 508
    assert all(set(entry) == {"reason", "record"} for entry in overrides.values())
    assert all(entry["reason"] for entry in overrides.values())
    assert {overrides[name]["reason"] for name in _BOT_CHANGED} == {changes.REASON}
    assert {overrides[name]["reason"] for name in _ACCOUNT_CHANGED} == {
        changes.ACCOUNT_REASON
    }
    assert {overrides[name]["reason"] for name in _STRATEGY_CHANGED} == {
        changes.STRATEGY_REASON
    }
    assert {overrides[name]["reason"] for name in _BOT_CREATE_CHANGED} == {
        changes.BOT_CREATE_REASON
    }
    assert {overrides[name]["reason"] for name in _STOP_REASON_CHANGED} == {
        changes.STOP_REASON
    }
    assert {overrides[name]["reason"] for name in _RESUME_CHECK_CHANGED} == {
        changes.RESUME_CHECK_REASON
    }
    assert {overrides[name]["reason"] for name in _BUDGET_TARGET_CHANGED} == {
        changes.BUDGET_TARGET_REASON
    }


@pytest.mark.parametrize("name", sorted(_RESUME_CHECK_CHANGED))
def test_resume_check_records_pass_the_check_that_failed_on_the_state(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    """#3654: 상태로 실패하던 재개의 사전 검증이 지나가고, 부른 것은 봇의 조회뿐이다."""
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    before = _baseline[name]
    assert before["outcome"] == "error"
    assert before["message"] == "봇이 running 상태 (stopped/error 필요)"
    assert record["outcome"] == "ok"
    assert record["calls"] == before["calls"]
    assert record["allocations"] == before["allocations"]


_UNTOUCHED = [["b-running", ["float", "200.0"]], ["b-stopped", ["float", "300.0"]]]


def _target_calls(bot_id: str) -> list[Any]:
    looked = ["bot_manager.get_bot", [["str", repr(bot_id)]], {}]
    if bot_id in changes.BUDGET_TARGET_MISSING_BOTS:
        return [looked]
    return [looked, ["bot_manager.is_bot_deleting", [["str", repr(bot_id)]], {}]]


def _predicted_calls(before: list[Any], bot_id: str) -> list[Any]:
    """Treasury 조회(전결의 할당 읽기 밖) 뒤마다 봇의 확인, 없는 봇이면 끝."""
    calls: list[Any] = []
    for index, call in enumerate(before):
        calls.append(call)
        following = before[index + 1][0] if index + 1 < len(before) else None
        if call[0] == "treasury_manager.get" and following != "treasury.get_budget":
            calls.extend(_target_calls(bot_id))
            if bot_id in changes.BUDGET_TARGET_MISSING_BOTS:
                return calls
    return calls


@pytest.mark.parametrize("name", sorted(_BUDGET_TARGET_CHANGED))
def test_budget_target_records_add_the_bot_check_or_refuse_a_missing_bot(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    """#3690: 봇의 확인이 기록에 더해지고, 결과는 없는 봇의 칸에서만 바뀐다."""
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    before = _baseline[name]
    _, index, path = changes.split(name)
    bot_id = matrix.SHAPES["budget_change"][index]["bot_id"]
    assert record["calls"] == _predicted_calls(before["calls"], bot_id)
    if bot_id not in changes.BUDGET_TARGET_MISSING_BOTS:
        assert record == before | {"calls": record["calls"]}
        return
    assert record["allocations"] == _UNTOUCHED
    if path in ("submit", "reopen"):
        assert record["outcome"] == "error"
        assert record["type"] == "ApprovalValidationError"
        assert record["code"] == "APPROVAL_VALIDATION_ERROR"
        assert record["message"] == "봇이 존재하지 않음"
        assert record["events"] == []
        assert _stored_rows(record) == ([] if path == "submit" else ["rejected"])
        return
    if path == "approve":
        assert record["value"] == "execution_failed"
        (row,) = record["rows"]
        assert row["history"][-1][0] == "execution_failed"
        assert row["history"][-1][2] == f"Bot not found: {bot_id}"
        return
    assert path == "exec"
    assert record["outcome"] == "error"
    assert record["type"] == "BotNotFoundError"
    assert record["code"] == "BOT_NOT_FOUND"


def _stops_the_bot(record: dict[str, Any]) -> bool:
    return any(name == "bot_manager.stop_bot" for name, _, _ in record["calls"])


def test_stop_reason_cells_are_the_bot_stop_cells_that_call_the_stop(
    _baseline: dict[str, dict[str, Any]],
) -> None:
    """#3658: 사유로 바뀐 칸은 앞의 판정 뒤에도 정지를 부르던 봇 정지의 칸 전부다."""
    earlier = _OVERRIDDEN - _STOP_REASON_CHANGED
    calling = {
        name
        for name, record in _baseline.items()
        if name not in earlier and _stops_the_bot(record)
    }
    assert calling == _STOP_REASON_CHANGED
    assert {changes.split(name)[0] for name in calling} == {"bot_stop"}


@pytest.mark.parametrize("name", sorted(_STOP_REASON_CHANGED))
def test_stop_reason_records_differ_only_in_the_stop_call_reason(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    before = _baseline[name]
    calls = [
        [call, args, {"reason": _APPROVAL_REASON}]
        if call == "bot_manager.stop_bot" and kwargs == {}
        else [call, args, kwargs]
        for call, args, kwargs in before["calls"]
    ]
    assert calls != before["calls"]
    assert record == before | {"calls": calls}


def _format_message(approval_type: str, message: str) -> bool:
    keys = changes.BOT_KEYS[approval_type]
    return message in {f"{approval_type} params.{key}{_FORMAT_TAIL}" for key in keys}


def _stored_rows(record: dict[str, Any]) -> list[str]:
    return [row["status"] for row in record["rows"]]


@pytest.mark.parametrize("name", sorted(_BOT_CHANGED))
def test_bot_override_records_carry_the_predicted_class(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    approval_type, _, path = changes.split(name)
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    assert record["calls"] == []
    assert record["allocations"] == _baseline[name]["allocations"]
    if path in ("submit", "reopen"):
        assert record["outcome"] == "error"
        assert record["type"] == "ApprovalValidationError"
        assert record["code"] == "APPROVAL_VALIDATION_ERROR"
        assert _format_message(approval_type, record["message"])
        assert record["events"] == []
        assert _stored_rows(record) == ([] if path == "submit" else ["rejected"])
        return
    if path == "approve":
        assert record["outcome"] == "ok"
        assert record["value"] == "execution_failed"
        (row,) = record["rows"]
        action, _, detail = row["history"][-1]
        assert action == "execution_failed"
        assert _format_message(approval_type, detail)
        return
    assert path == "exec"
    assert record["outcome"] == "error"
    assert record["type"] == "ValueError"
    assert _format_message(approval_type, record["message"])


def _account_message(approval_type: str, step: str) -> str:
    return f"(approval.{approval_type}.{step}) account_id는 문자열이어야 합니다"


@pytest.mark.parametrize("name", sorted(_ACCOUNT_CHANGED))
def test_account_override_records_carry_the_predicted_class(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    approval_type, _, path = changes.split(name)
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    assert record["calls"] == []
    assert record["allocations"] == _baseline[name]["allocations"]
    if path == "evaluate":
        assert record["outcome"] == "ok"
        assert record["value"] is False
        assert record["rows"] == []
        return
    if path in ("submit", "reopen"):
        step = "create" if path == "submit" else "reopen"
        assert record["outcome"] == "error"
        assert record["type"] == "InvalidAccountIdError"
        assert record["code"] == "VALIDATION_ERROR"
        assert record["message"] == _account_message(approval_type, step)
        assert record["events"] == []
        assert _stored_rows(record) == ([] if path == "submit" else ["rejected"])
        return
    if path == "approve":
        assert record["outcome"] == "ok"
        assert record["value"] == "execution_failed"
        (row,) = record["rows"]
        action, _, detail = row["history"][-1]
        assert action == "execution_failed"
        assert detail == _account_message(approval_type, "exec")
        return
    assert path == "exec"
    assert record["outcome"] == "error"
    assert record["type"] == "InvalidAccountIdError"
    assert record["message"] == _account_message(approval_type, "exec")


def _strategy_message(approval_type: str, name: str, path: str) -> str:
    shape = matrix.SHAPES[approval_type][int(name.rsplit("-", 3)[1])]
    value = shape.get("strategy_id")
    key = (
        "strategy_id"
        if value is not None and not isinstance(value, str)
        else "report_id"
    )
    assert key == "strategy_id" or path in ("submit", "reopen")
    return f"{approval_type} params.{key}{_FORMAT_TAIL}"


@pytest.mark.parametrize("name", sorted(_STRATEGY_CHANGED))
def test_strategy_override_records_carry_the_predicted_class(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    approval_type, _, path = changes.split(name)
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    message = _strategy_message(approval_type, name, path)
    assert record["calls"] == []
    assert record["allocations"] == _baseline[name]["allocations"]
    if path in ("submit", "reopen"):
        assert record["outcome"] == "error"
        assert record["type"] == "ApprovalValidationError"
        assert record["code"] == "APPROVAL_VALIDATION_ERROR"
        assert record["message"] == message
        assert record["events"] == []
        assert _stored_rows(record) == ([] if path == "submit" else ["rejected"])
        return
    if path == "approve":
        assert record["outcome"] == "ok"
        assert record["value"] == "execution_failed"
        (row,) = record["rows"]
        action, _, detail = row["history"][-1]
        assert action == "execution_failed"
        assert detail == message
        return
    assert path == "exec"
    assert record["outcome"] == "error"
    assert record["type"] == "ValueError"
    assert record["message"] == message


_BOT_CREATE_CONTEXT = "approval.bot_create.config"


def _bot_create_expected(name: str) -> tuple[str, str, str]:
    """칸의 (예외의 타입, 오류 코드, 문장) — 설정의 꼴에서만 정한다."""
    config = matrix.SHAPES["bot_create"][int(name.rsplit("-", 3)[1])]["config"]
    if not changes.bot_create_text_off(name):
        message = f"({_BOT_CREATE_CONTEXT}) account_id{_FORMAT_TAIL}"
        return "InvalidAccountIdError", "VALIDATION_ERROR", message
    bot_id = config.get("bot_id")
    if bot_id is not None and not isinstance(bot_id, str):
        message = f"({_BOT_CREATE_CONTEXT}) bot_id{_FORMAT_TAIL}"
        return "InvalidBotIdError", "VALIDATION_ERROR", message
    key = next(
        k
        for k in ("strategy_id", "name")
        if config.get(k) is not None and not isinstance(config[k], str)
    )
    message = f"bot_create config.{key}{_FORMAT_TAIL}"
    return "ApprovalValidationError", "APPROVAL_VALIDATION_ERROR", message


@pytest.mark.parametrize("name", sorted(_BOT_CREATE_CHANGED))
def test_bot_create_override_records_carry_the_predicted_class(
    name: str, _baseline: dict[str, dict[str, Any]]
) -> None:
    _, _, path = changes.split(name)
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    record = overrides[name]["record"]
    kind, code, message = _bot_create_expected(name)
    assert record["calls"] == []
    assert record["allocations"] == _baseline[name]["allocations"]
    if path in ("submit", "reopen"):
        assert record["outcome"] == "error"
        assert record["type"] == kind
        assert record["code"] == code
        assert record["message"] == message
        assert record["events"] == []
        assert _stored_rows(record) == ([] if path == "submit" else ["rejected"])
        return
    if path == "approve":
        assert record["outcome"] == "ok"
        assert record["value"] == "execution_failed"
        (row,) = record["rows"]
        action, _, detail = row["history"][-1]
        assert action == "execution_failed"
        assert detail == message
        return
    assert path == "exec"
    assert record["outcome"] == "error"
    assert record["type"] == ("ValueError" if code.startswith("APPROVAL") else kind)
    assert record["message"] == message


def test_cell_names_match_the_fixture(_baseline: dict[str, dict[str, Any]]) -> None:
    assert sorted(c.name for c in _CELLS) == sorted(_baseline)


def test_table_axes() -> None:
    assert {c.type for c in _CELLS} == set(matrix.TYPES)
    assert len(matrix.TYPES) == 10
    assert {c.path for c in _CELLS} == set(matrix.PATHS)
    for approval_type in matrix.TYPES:
        for path in matrix.AUTO_PATHS:
            autos = {
                c.auto for c in _CELLS if (c.type, c.path) == (approval_type, path)
            }
            assert autos == {False, True}


def test_budget_change_cells_carry_the_locked_records(
    _baseline: dict[str, dict[str, Any]],
) -> None:
    budget = {k: v for k, v in _baseline.items() if k.startswith("budget_change-")}
    evaluated = [
        v for k, v in budget.items() if k.endswith("-evaluate-on") and v["value"]
    ]
    assert any(
        call[0] == "treasury.get_budget" and call[1] == [["str", "''"]]
        for record in evaluated
        for call in record["calls"]
    )
    updates = [
        call[1][1][0]
        for k, v in budget.items()
        if k.endswith("-exec-off")
        for call in v["calls"]
        if call[0] == "treasury.update_budget"
    ]
    assert {"int", "float"} <= set(updates)
    exec_errors = {
        v["type"]
        for k, v in budget.items()
        if k.endswith("-exec-off") and v["outcome"] == "error"
    }
    assert {"InvalidAccountIdError", "ValueError", "KeyError"} <= exec_errors


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_cell_matches_the_fixture(
    cell: matrix.Cell, _expected: dict[str, dict[str, Any]]
) -> None:
    assert await matrix.run_cell(cell) == _expected[cell.name]


def test_write_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text("{}\n", encoding="utf-8")
    assert matrix.main(["--write"], path=target) == 1
    assert target.read_text(encoding="utf-8") == "{}\n"


def test_only_rewrites_one_type_and_keeps_the_rest(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text(
        json.dumps({"bot_stop-00-exec-off": {"kept": 1}, "bot_resume-99-x": {}}),
        encoding="utf-8",
    )
    assert matrix.main(["--write", "--only", "bot_resume"], path=target) == 0
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["bot_stop-00-exec-off"] == {"kept": 1}
    assert "bot_resume-99-x" not in written
    assert sorted(k for k in written if k.startswith("bot_resume-")) == sorted(
        c.name for c in matrix.cells("bot_resume")
    )
