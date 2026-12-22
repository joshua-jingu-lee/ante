#!/usr/bin/env python3
"""봇 수명주기의 전이 모델 요약 문서 자동 생성/check.

``src/ante/bot/lifecycle.py``의 자료(정지의 사유별 단계, 삭제의 단계, 단계마다의
효과, 보이는 상태의 쌍)를 읽고, 대표 상태들에서 전이 함수를 평가해
docs/architecture/generated/bot-lifecycle.md를 생성한다.

SSOT: ``src/ante/bot/lifecycle.py``
-> docs/architecture/generated/bot-lifecycle.md

생성기가 손으로 가지는 것은 대표 상태의 이름, 기대 단계, 거기 닿는 사건의 열과
표의 머리글뿐이다. 표의 값은 모두 모델을 읽거나 전이 함수를 평가해 얻는다.
집합은 열거형의 정의 차례로 정렬하고 사전은 정의 차례로 돈다. 해시, 시계,
환경을 읽지 않는다.

사용법:
    python scripts/generate_bot_lifecycle.py
    python scripts/generate_bot_lifecycle.py --output <path>
    python scripts/generate_bot_lifecycle.py --stdout
    python scripts/generate_bot_lifecycle.py --check

    <path> 기본값: docs/architecture/generated/bot-lifecycle.md
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import importlib.util
import sys
import typing
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import ModuleType
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "bot-lifecycle.md"
)
GENERATE_COMMAND = (
    "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_lifecycle.py"
)
MAX_DRIVE_STEPS = 16
_CODE_MARKS = ("`", "|", "\n", "\r")
_NEW_CALL = "q"
DESIRED_LABELS = {"RUN": "실행", "STOP": "정지", "DELETE": "삭제"}
TABLE_EVENTS = {"AccountSuspended": "계좌 정지", "Shutdown": "종료"}
UNLISTED_EVENTS = {
    "RunEnded": "표 8과 「끝까지 밟으면」이 다룬다",
    "StepEnded": "「끝까지 밟으면」이 성공으로 넣는다",
    "Deadline": "기한이 지난 단계는 미완으로 세고 다음 단계로 간다(표 5의 기한)",
    "RestartDue": "재시작 대기의 타이머가 넣는다",
    "RestartCountReset": "안정 실행 뒤 횟수만 지운다",
    "AccountResumed": "계좌 정지의 표지만 지우고 아무것도 시작하지 않는다",
}
_SHUTDOWN_RUN_DEADLINE = "SHUTDOWN_RUN_DEADLINE_SECONDS"


class GenerationError(RuntimeError):
    """대표 상태가 기대에 닿지 않거나 표기 규칙을 모르는 값."""


def _load_import_guard() -> Any:
    guard_path = PROJECT_ROOT / "scripts" / "check_import_path.py"
    spec = importlib.util.spec_from_file_location("check_import_path", guard_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load import guard: {guard_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _assert_current_worktree_import_path() -> None:
    guard = _load_import_guard()
    try:
        guard.check_import_path(PROJECT_ROOT)
    except guard.ImportPathCheckError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


# ── 대표 상태(손으로 가지는 자료) ─────────────────────────────────────────


@dataclass(frozen=True)
class Route:
    """대표 상태 하나: 이름, 기대 단계, 시작점(복원이나 앞의 대표 상태), 사건의 열."""

    name: str
    expected: Any
    start: Any
    events: tuple[Any, ...] = ()
    policy: Any = None
    note: str = ""


def routes(m: ModuleType) -> tuple[Route, ...]:
    """대표 상태 열넷. 시작점이 문자열이면 앞의 대표 상태의 이름이다."""
    stage, saved, intent = m.Stage, m.Saved, m.Intent
    run, stop, delete = m.Desired.RUN, m.Desired.STOP, m.Desired.DELETE
    command = m.Reason.COMMAND
    by_command = m.IntentReason.COMMAND
    failed_run = m.RunEnded(1, m.RunEnd.EXCEPTION)
    delete_from_save = saved(delete, command, False, m.DeleteStep.SAVE)
    return (
        Route("생성됨", stage.IDLE, saved(stop, command, True)),
        Route("정지됨", stage.IDLE, saved(stop, command, False)),
        Route("실행 중", stage.RUNNING, "생성됨", (intent(run, by_command, None),)),
        Route("정지 중", stage.STOPPING, "실행 중", (intent(stop, by_command, None),)),
        Route(
            "정지 중, 시작을 기다림",
            stage.STOPPING,
            "정지 중",
            (intent(run, by_command, "w"),),
        ),
        Route(
            "정지 중, 삭제로 감",
            stage.STOPPING,
            "실행 중",
            (intent(delete, by_command, None),),
        ),
        Route("재시작 대기", stage.RESTART_WAIT, "실행 중", (failed_run,)),
        Route(
            "한도 소진의 정지 중",
            stage.STOPPING,
            "실행 중",
            (failed_run,),
            policy=m.Policy(1, False),
        ),
        Route("삭제 중", stage.DELETING, "생성됨", (intent(delete, by_command, None),)),
        Route(
            "삭제 멈춤",
            stage.DELETE_STALLED,
            delete_from_save,
            (m.StepEnded(m.DeleteStep.SAVE, 1, m.Outcome.FAILED, m.Tally()),),
        ),
        Route(
            "삭제됨",
            stage.DELETED,
            delete_from_save,
            (m.StepEnded(m.DeleteStep.SAVE, 1, m.Outcome.OK, m.Tally()),),
        ),
        Route("계좌 정지 중의 쉼", stage.IDLE, "정지됨", (m.AccountSuspended(),)),
        Route("종료 중의 쉼", stage.IDLE, "정지됨", (m.Shutdown(),)),
        Route("서버 재시작 뒤", stage.IDLE, saved(run, command, False)),
    )


def reason_routes(m: ModuleType) -> dict[Any, tuple[str, tuple[Any, ...]]]:
    """멈춘 사유마다 (시작의 대표 상태, 넣는 사건의 열). 사유의 정의 차례다."""
    rows: dict[Any, tuple[str, tuple[Any, ...]]] = {}
    for reason in m.Reason:
        if reason.name in m.IntentReason.__members__:
            entry = m.IntentReason[reason.name]
            rows[reason] = ("실행 중", (m.Intent(m.Desired.STOP, entry, None),))
        elif reason is m.Reason.ACCOUNT_SUSPENDED:
            rows[reason] = ("실행 중", (m.AccountSuspended(),))
        elif reason is m.Reason.SHUTDOWN:
            rows[reason] = ("실행 중", (m.Shutdown(),))
        elif reason is m.Reason.RESTART_EXHAUSTED:
            rows[reason] = ("한도 소진의 정지 중", ())
        elif reason is m.Reason.SERVER_RESTART:
            rows[reason] = ("서버 재시작 뒤", ())
        else:
            raise GenerationError(f"멈춘 사유의 행이 없는 사유: {reason.name}")
    return rows


# ── 모델의 평가 ──────────────────────────────────────────────────────────


def _default_policy(m: ModuleType) -> Any:
    return m.Policy(1, True)


def reach(m: ModuleType, route: Route, table: Mapping[str, Route]) -> Any:
    """대표 상태의 시작점에서 사건의 열을 밟은 상태."""
    return _reach_with_effects(m, route, table)[0]


def _reach_with_effects(
    m: ModuleType, route: Route, table: Mapping[str, Route]
) -> tuple[Any, tuple[Any, ...]]:
    if isinstance(route.start, str):
        state, effects = _reach_with_effects(m, table[route.start], table)
    else:
        state, effects = m.restore(route.start)
    policy = route.policy if route.policy is not None else _default_policy(m)
    for event in route.events:
        state, made = m.step(state, event, policy)
        effects = (*effects, *made)
    return state, effects


def drive(m: ModuleType, state: Any) -> tuple[Any, int, tuple[Any, ...]]:
    """정리의 단계를 모두 성공으로 끝까지 밟는다. 걸음의 수가 넘치면 실패한다."""
    policy = _default_policy(m)
    busy = (m.Stage.STOPPING, m.Stage.DELETING)
    walked = 0
    effects: tuple[Any, ...] = ()
    while state.stage in busy:
        if walked >= MAX_DRIVE_STEPS:
            raise GenerationError(
                f"끝까지 밟기가 {MAX_DRIVE_STEPS}걸음 안에 끝나지 않는다"
            )
        if state.step is m.StopStep.END_RUN:
            event = m.RunEnded(state.run, m.RunEnd.CANCELLED)
        else:
            event = m.StepEnded(state.step, state.entry, m.Outcome.OK, m.Tally())
        state, made = m.step(state, event, policy)
        effects = (*effects, *made)
        walked += 1
    return state, walked, effects


def _resolved(m: ModuleType) -> list[tuple[Route, Any]]:
    found = routes(m)
    table = {route.name: route for route in found}
    if len(table) != len(found):
        raise GenerationError("대표 상태의 이름이 겹친다")
    resolved: list[tuple[Route, Any]] = []
    missed: list[str] = []
    for route in found:
        state = reach(m, route, table)
        if state.stage is not route.expected:
            missed.append(
                f"{route.name}: 기대 {route.expected.name}, 닿은 곳 {state.stage.name}"
            )
        resolved.append((route, state))
    if missed:
        raise GenerationError(
            "대표 상태가 기대 단계에 닿지 않는다: " + "; ".join(missed)
        )
    seen = {state.stage for _route, state in resolved}
    absent = [s.name for s in m.Stage if s not in seen]
    if absent:
        raise GenerationError("대표 상태에 나오지 않는 단계: " + ", ".join(absent))
    shown = {state.shown for _route, state in resolved}
    unshown = [s.name for s in m.BotStatus if s not in shown]
    if unshown:
        raise GenerationError(
            "대표 상태에 나오지 않는 보이는 상태: " + ", ".join(unshown)
        )
    for route, state in resolved:
        drive(m, state)
    return resolved


# ── 칸 표기 ──────────────────────────────────────────────────────────────


def _code(text: str) -> str:
    if not text or any(mark in text for mark in _CODE_MARKS):
        raise GenerationError(f"unsupported code-cell text: {text!r}")
    return f"`{text}`"


def _order(enum_type: type[Enum], member: Enum) -> int:
    return list(enum_type).index(member)


def _step_order(m: ModuleType, step_: Any) -> tuple[int, int]:
    if isinstance(step_, m.StopStep):
        return (0, _order(m.StopStep, step_))
    return (1, _order(m.DeleteStep, step_))


def _step_name(step_: Any) -> str:
    return f"{type(step_).__name__}.{step_.name}"


def _value_text(value: object) -> str:
    if isinstance(value, Enum):
        return value.name
    if value is None or isinstance(value, bool | int | float):
        return repr(value)
    if isinstance(value, str):
        return f'"{value}"'
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _object_text(value)
    raise GenerationError(f"unsupported value: {value!r}")


def _object_text(value: Any) -> str:
    args: list[str] = []
    trailing_defaults: list[str] = []
    for field in dataclasses.fields(value):
        current = getattr(value, field.name)
        text = _value_text(current)
        if field.default is not dataclasses.MISSING and current == field.default:
            trailing_defaults.append(text)
            continue
        args.extend(trailing_defaults)
        trailing_defaults = []
        args.append(text)
    return f"{type(value).__name__}({', '.join(args)})"


def _row(cells: Iterable[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _table(header: Iterable[str], rows: Iterable[Iterable[str]]) -> list[str]:
    head = list(header)
    return [_row(head), _row("---" for _ in head), *(_row(r) for r in rows)]


def _named(route: Route) -> str:
    return f"{route.name}(주)" if route.note else route.name


def _stage_cell(state: Any) -> str:
    if state.step is None:
        return _code(state.stage.name)
    return f"{_code(state.stage.name)} · {_code(_step_name(state.step))}"


def _route_events(route: Route) -> str:
    parts: list[str] = []
    if isinstance(route.start, str):
        parts.append(f"{route.start}에서")
    else:
        parts.append(_code(f"restore({_object_text(route.start)})") + "에서")
    events = [_code(_object_text(event)) for event in route.events]
    if route.policy is not None:
        events.append(f"정책 {_code(_object_text(route.policy))}")
    if events:
        parts.append(", ".join(events))
    else:
        parts[-1] = parts[-1].removesuffix("에서")
    return " ".join(parts)


def _reply_text(reply: Any, mark_empty: bool = False) -> str:
    if reply.ok:
        if reply.tally is None:
            return "성공"
        empty = mark_empty and reply.tally == type(reply.tally)()
        return "성공, 빈 집계" if empty else "성공, 집계"
    if reply.code is not None:
        return _code(reply.code)
    return "실패, 집계" if reply.tally is not None else "실패"


def _answer_of(
    m: ModuleType, rid: str, after: Any, effects: Iterable[Any], mark: bool = False
) -> str:
    for effect in effects:
        if isinstance(effect, m.Reply) and effect.request_id == rid:
            return _reply_text(effect, mark)
    if any(waiting == rid for _kind, waiting in after.waiters):
        return "기다림"
    return "답 없음"


def _cell(m: ModuleType, before: Any, event: Any, policy: Any) -> str:
    after, effects = m.step(before, event, policy)
    text = _stage_cell(after)
    old_ids = sorted(rid for _kind, rid in before.waiters)
    calls: list[tuple[str, str]] = []
    if isinstance(event, m.Intent) and event.request_id is not None:
        calls.append(("새 호출 " if old_ids else "", event.request_id))
    calls += [("기다리던 호출 ", rid) for rid in old_ids]
    answers = [(lb, rid, _answer_of(m, rid, after, effects, True)) for lb, rid in calls]
    if answers:
        text += ", " + ", ".join(f"{lb}{answer}" for lb, _rid, answer in answers)
    waited = [(lb, rid) for lb, rid, answer in answers if answer == "기다림"]
    if waited:
        final, walked, later = drive(m, after)
        text += (
            f"; 끝까지 밟으면 {walked}걸음, {_stage_cell(final)} · "
            f"{_code(final.shown.value)}"
        )
        for lb, rid in waited:
            text += f", {lb}{_answer_of(m, rid, final, later)}"
    return text


def _run_effect_cell(m: ModuleType, before: Any, policy: Any) -> str:
    event = m.Intent(m.Desired.RUN, m.IntentReason.COMMAND, _NEW_CALL)
    after, effects = m.step(before, event, policy)
    others = [e for e in effects if not isinstance(e, m.Reply)]
    replies = [e for e in effects if isinstance(e, m.Reply)]
    if any(r.request_id == _NEW_CALL and not r.ok for r in replies):
        if others:
            raise GenerationError(f"거부된 시작이 효과를 낸다: {others!r}")
        return "거부, 효과 없음"
    prefix = ""
    if _answer_of(m, _NEW_CALL, after, effects) == "기다림":
        after, _walked, later = drive(m, after)
        effects = (*effects, *later)
        prefix = "정리 뒤 "
    published = any(
        isinstance(e, m.Publish) and e.kind is m.PublishKind.STARTED for e in effects
    )
    notified = any(
        isinstance(e, m.Notify) and e.kind is m.NotifyKind.STARTED for e in effects
    )
    if published and notified:
        announce = "발행과 알림 있음"
    elif not published and not notified:
        announce = "발행과 알림 없음"
    else:
        marks = {True: "있음", False: "없음"}
        announce = f"발행 {marks[published]}, 알림 {marks[notified]}"
    return f"{prefix}{announce}, 횟수 {before.attempts}에서 {after.attempts}"


def _drive_cell(m: ModuleType, state: Any) -> str:
    final, walked, effects = drive(m, state)
    if walked == 0:
        return "밟을 단계 없음"
    text = f"{walked}걸음, {_stage_cell(final)} · {_code(final.shown.value)}"
    for rid in sorted(rid for _kind, rid in state.waiters):
        text += f", 기다리던 호출 {_answer_of(m, rid, final, effects)}"
    return text


def _reason_text(reason: Any) -> str:
    return "`null`" if reason is None else _code(reason.value)


# ── Markdown 생성 ────────────────────────────────────────────────────────


def _check_events(m: ModuleType) -> None:
    model = {cls.__name__ for cls in typing.get_args(m.Event.__value__)}
    named = {"Intent", *TABLE_EVENTS, *UNLISTED_EVENTS}
    unknown = sorted(model - named)
    gone = sorted(named - model)
    if unknown or gone:
        raise GenerationError(
            "사건의 모음과 생성기의 목록이 어긋난다: 모르는 사건 "
            + (", ".join(unknown) or "없음")
            + ", 모델에 없는 사건 "
            + (", ".join(gone) or "없음")
        )
    names = [d.name for d in m.Desired]
    if sorted(names) != sorted(DESIRED_LABELS):
        missing = sorted(set(names) ^ set(DESIRED_LABELS))
        raise GenerationError(
            "바라는 상태의 열의 이름이 어긋난다: " + ", ".join(missing)
        )


def _same_for_every_end(m: ModuleType, running: Any, policy: Any) -> list[str]:
    base = m.step(running, m.RunEnded(running.run, m.RunEnd.EXCEPTION), policy)
    kinds = []
    for kind in m.RunEnd:
        if m.step(running, m.RunEnded(running.run, kind), policy) != base:
            raise GenerationError(f"실행의 끝의 종류에 따라 결과가 다르다: {kind.name}")
        kinds.append(_code(kind.name))
    return kinds


def render(m: ModuleType) -> str:
    """전이 모델 모듈에서 문서 전체를 만든다."""
    _check_events(m)
    resolved = _resolved(m)
    table = {route.name: route for route, _state in resolved}
    states = {route.name: state for route, state in resolved}
    policy = _default_policy(m)
    status_order = list(m.BotStatus)

    lines = [
        "# Ante Bot Lifecycle",
        "",
        "봇의 전이 모델(`src/ante/bot/lifecycle.py`)을 사람이 읽는 요약으로 정리한 "
        "문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_bot_lifecycle.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 전이 모델을 수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{GENERATE_COMMAND}`",
        f"> Check 명령: `{GENERATE_COMMAND} --check`",
        "",
        "표의 값은 모델의 자료를 읽거나 대표 상태에서 전이 함수 `step`을 평가해 "
        "얻는다. 전이표 전체가 아니라 요약이다. 정책은 따로 적지 않으면 "
        f"`{_object_text(policy)}`이다.",
        "",
        "## 1. 보이는 상태와 그 전이",
        "",
        "보이는 상태: "
        + ", ".join(_code(s.value) for s in status_order)
        + ". 아래는 `SHOWN_PAIRS`의 쌍이다.",
        "",
    ]
    pairs = sorted(
        m.SHOWN_PAIRS,
        key=lambda p: (status_order.index(p[0]), status_order.index(p[1])),
    )
    lines += _table(
        ("에서", "로"), ((_code(a.value), _code(b.value)) for a, b in pairs)
    )

    entry_names = set(m.IntentReason.__members__)
    lines += ["", "## 2. 단계와 사유", "", "단계(`Stage`):", ""]
    lines += _table(("단계", "값"), ((_code(s.name), _code(s.value)) for s in m.Stage))
    lines += ["", "사유(`Reason`):", ""]
    lines += _table(
        ("사유", "값", "바깥의 입구"),
        (
            (
                _code(r.name),
                _code(r.value),
                "입구" if r.name in entry_names else "안에서 생김",
            )
            for r in m.Reason
        ),
    )

    lines += ["", "## 3. 정지의 사유별 단계", "", "`STOP_PLAN`의 행이다.", ""]
    lines += _table(
        ("사유", "단계"),
        (
            (_code(r.value), ", ".join(_code(s.name) for s in m.STOP_PLAN[r]))
            for r in m.Reason
            if r in m.STOP_PLAN
        ),
    )
    without = [_code(r.value) for r in m.Reason if r not in m.STOP_PLAN]
    if without:
        lines += ["", "정지의 단계가 없는 사유: " + ", ".join(without) + "."]

    halting = sorted(m.HALTING_STEPS, key=lambda s: _step_order(m, s))
    lines += [
        "",
        "## 4. 삭제의 단계와 멈춤 단계",
        "",
        "`DELETE_PLAN`의 차례다. 멈춤 단계(`HALTING_STEPS`: "
        + ", ".join(_code(_step_name(s)) for s in halting)
        + ")는 효과가 첫 실패에서 멈추고, 실패나 기한으로 끝나면 삭제가 멈춘다.",
        "",
    ]
    lines += _table(
        ("단계", "멈춤 단계"),
        (
            (_code(s.name), "예" if s in m.HALTING_STEPS else "아니오")
            for s in m.DELETE_PLAN
        ),
    )

    lines += [
        "",
        "## 5. 단계마다의 효과와 기한",
        "",
        "`STEP_EFFECTS`와 `step_deadline`이다.",
        "",
    ]
    rows5 = []
    for step_, kinds in m.STEP_EFFECTS.items():
        low, high = m.step_deadline(step_, 1.0), m.step_deadline(step_, 2.0)
        deadline = f"{low:g}초"
        if (low, high) == (1.0, 2.0):
            deadline = (
                f"실행의 시간 제한(서버 종료 때는 {_code(_SHUTDOWN_RUN_DEADLINE)} "
                f"{getattr(m, _SHUTDOWN_RUN_DEADLINE):g}초)"
            )
        names = ", ".join(_code(k.__name__) for k in kinds)
        rows5.append((_code(_step_name(step_)), names, deadline))
    lines += _table(("단계", "효과", "기한"), rows5)
    lines += ["", "기한의 상수:", ""]
    lines += _table(
        ("상수", "초"),
        (
            (_code(name), f"{getattr(m, name):g}")
            for name in vars(m)
            if name.endswith("_SECONDS")
        ),
    )

    lines += [
        "",
        "## 6. 대표 상태",
        "",
        "생성기가 가진 사건의 열을 `restore`에서 밟아 만든 상태다. 「끝까지 밟으면」은 "
        "정지 중이나 삭제 중인 동안 실행 끝냄이면 실행의 취소된 끝을, 아니면 단계의 "
        f"성공을 넣어 {MAX_DRIVE_STEPS}걸음 안에서 끝낸 결과다. 다른 열은 사건의 열을 "
        "밟은 바로 그 상태의 값이다.",
        "",
    ]
    lines += _table(
        (
            "대표 상태",
            "사건의 열",
            "단계 · 걸음",
            "보이는 상태",
            "멈춘 사유",
            "끝까지 밟으면",
        ),
        (
            (
                _named(route),
                _route_events(route),
                _stage_cell(state),
                _code(state.shown.value),
                _reason_text(m.stop_reason(state)),
                _drive_cell(m, state),
            )
            for route, state in resolved
        ),
    )
    lines += _notes(resolved)

    commands = [
        (DESIRED_LABELS[d.name], m.Intent(d, m.IntentReason.COMMAND, _NEW_CALL))
        for d in m.Desired
    ]
    others = [(label, getattr(m, name)()) for name, label in TABLE_EVENTS.items()]
    waiting = [
        (route.name, rid)
        for route, state in resolved
        for _kind, rid in sorted(state.waiters, key=lambda w: w[1])
    ]
    lines += [
        "",
        "## 7. 명령과 사건의 답",
        "",
        "대표 상태마다 사건 하나를 `step`에 넣은 한 걸음의 새 단계와 답이다. 명령은 "
        "바라는 상태(`Desired`)마다 "
        + ", ".join(_code(_object_text(e)) for _label, e in commands)
        + "이다.",
        "",
        "칸의 글의 규칙: 새 단계와 걸음, 그다음 답이다. 답은 식별자 "
        + _code(f'"{_NEW_CALL}"')
        + "의 `Reply`(성공, 성공과 집계, 거부의 코드, 실패와 집계)이고, 답이 없고 "
        "대기에 오르면 「기다림」이고, 그 뒤에 그 의도를 받은 상태에서 정리를 끝까지 "
        "밟은 걸음과 끝의 단계와 그 호출의 답을 「끝까지 밟으면」으로 적는다. 한 "
        "걸음의 답에서 집계가 비었으면 「빈 집계」다. 끝까지 밟은 답은 단계마다 빈 "
        "집계를 넣어 밟은 것이라 「집계」로만 적는다. "
        "식별자가 없는 사건("
        + ", ".join(label for label, _e in others)
        + ")의 칸에는 새 호출의 답이 없다. 「실행의 효과」만은 한 걸음이 아니다: "
        "시작이 기다림이면 정리를 끝까지 밟은 길에서 낸 효과를 「정리 뒤」로 적고, "
        "거부면 「거부, 효과 없음」이다. 효과는 「봇 시작」의 발행과 알림의 있고 "
        "없음과 재시작 횟수의 앞과 뒤다.",
        "",
        "표에 싣지 않는 사건: "
        + "; ".join(f"{_code(name)}({why})" for name, why in UNLISTED_EVENTS.items())
        + ".",
    ]
    for name, rid in waiting:
        lines.append("")
        waited = _code(_object_text(table[name].events[-1]))
        lines.append(
            f"「{name}」의 행에서 기다리던 호출은 {table[name].start}에서 넣은 "
            f"{waited}(식별자 {_code(_value_text(rid))})이고, 칸마다 새 호출의 답과 "
            "기다리던 호출의 답을 나눠 적는다."
        )
    lines.append("")
    lines += _table(
        (
            "대표 상태",
            *(
                col
                for label, e in commands
                for col in (
                    (label, "실행의 효과") if e.desired is m.Desired.RUN else (label,)
                )
            ),
            *(label for label, _e in others),
        ),
        (
            (
                _named(route),
                *(
                    col
                    for _label, e in commands
                    for col in (
                        (_cell(m, state, e, policy), _run_effect_cell(m, state, policy))
                        if e.desired is m.Desired.RUN
                        else (_cell(m, state, e, policy),)
                    )
                ),
                *(_cell(m, state, e, policy) for _label, e in others),
            )
            for route, state in resolved
        ),
    )
    lines += _notes(resolved)

    running = states["실행 중"]
    failure = m.RunEnded(running.run, m.RunEnd.EXCEPTION)
    lines += [
        "",
        "## 8. 실행의 실패",
        "",
        f"실행 중에서 {_code(_object_text(failure))}를 넣은 한 걸음의 결과다. "
        "실행의 끝의 종류 "
        + ", ".join(_same_for_every_end(m, running, policy))
        + "가 모두 같은 결과를 낸다(생성기가 확인한다). 한도를 다 쓴 정지의 뒤의 "
        "단계는 표 6 「한도 소진의 정지 중」의 「끝까지 밟으면」이다.",
        "",
    ]
    rows8 = []
    for pol in (policy, m.Policy(1, False)):
        after, effects = m.step(running, failure, pol)
        kinds = ", ".join(_code(type(e).__name__) for e in effects)
        plan = [after.step, *after.remaining] if after.step is not None else []
        steps = ", ".join(_code(_step_name(s)) for s in plan) if plan else "없음"
        rows8.append((_code(_object_text(pol)), _code(after.stage.name), kinds, steps))
    lines += _table(("정책", "새 단계", "낸 효과", "정리의 단계"), rows8)

    lines += [
        "",
        "## 9. 멈춘 사유",
        "",
        "사유마다 그 정지를 끝까지 밟은 상태의 `stop_reason`이다.",
        "",
    ]
    rows9 = []
    noted = []
    for reason, (base, events) in reason_routes(m).items():
        state = states[base]
        for event in events:
            state, _made = m.step(state, event, policy)
        final, _walked, _effects = drive(m, state)
        shown = [_code(_object_text(e)) for e in events]
        how = f"{_named(table[base])}에서 " + (", ".join(shown) if shown else "그대로")
        how += ", 끝까지 밟음"
        if table[base].note:
            noted.append(table[base])
        rows9.append((_code(reason.value), how, _reason_text(m.stop_reason(final))))
    lines += _table(("사유", "사건의 열", "`stop_reason`"), rows9)
    lines += _notes([(route, None) for route in noted])

    named = list(m.NAMED_SHOWN)
    if not named:
        raise GenerationError("전이 모델에 이름 붙은 보이는 상태의 집합이 없다")
    covered = set().union(*m.NAMED_SHOWN.values())
    outside = [_code(s.value) for s in status_order if s not in covered]
    lines += [
        "",
        "## 10. 이름 붙은 집합",
        "",
        "전이 모델이 내는 보이는 상태의 집합이다. 보이는 상태의 멤버를 모아 손으로 "
        "적은 집합은 구조 테스트(`tests/unit/contracts/test_bot_lifecycle_sets.py`)의 "
        "허용 목록 밖에 없다. 단계와의 합치는 전수 탐색이 본다.",
        "",
    ]
    lines += _table(
        ("집합", "원소"),
        (
            (
                _code(name),
                ", ".join(
                    _code(s.value) for s in status_order if s in m.NAMED_SHOWN[name]
                ),
            )
            for name in named
        ),
    )
    lines += [
        "",
        "어느 집합에도 들지 않는 보이는 상태: "
        + (", ".join(outside) if outside else "없음")
        + ".",
    ]
    return "\n".join(lines) + "\n"


def _notes(resolved: Iterable[tuple[Route, Any]]) -> list[str]:
    notes = [route for route, _state in resolved if route.note]
    return (
        ["", *(f"주: 「{route.name}」의 행은 {route.note}." for route in notes)]
        if notes
        else []
    )


def render_bot_lifecycle() -> str:
    """실제 전이 모델로 문서를 만든다."""
    from ante.bot import lifecycle

    return render(lifecycle)


# ── check ────────────────────────────────────────────────────────────────


def _display_path(output_path: Path) -> Path:
    try:
        return output_path.relative_to(PROJECT_ROOT)
    except ValueError:
        return output_path


def _check_output(output_path: Path, content: str) -> int:
    current = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
    rel_output = _display_path(output_path)
    if current == content:
        print(f"{rel_output} is up to date.")
        return 0
    print(f"{rel_output} is stale.")
    print(f"Run: {GENERATE_COMMAND}")
    print()
    diff = list(
        difflib.unified_diff(
            current.splitlines(),
            content.splitlines(),
            fromfile=f"a/{rel_output}",
            tofile=f"b/{rel_output}",
            lineterm="",
        )
    )
    max_lines = 120
    for line in diff[:max_lines]:
        print(line)
    if len(diff) > max_lines:
        print(f"... diff truncated ({len(diff) - max_lines} more lines)")
    return 1


def main(argv: list[str] | None = None) -> int:
    """스크립트 진입점."""
    parser = argparse.ArgumentParser(
        description="봇 수명주기의 전이 모델 요약 문서 자동 생성/check",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=(
            "출력 파일 경로. 상대 경로는 저장소 루트 기준으로 해석한다 "
            "(기본: docs/architecture/generated/bot-lifecycle.md)"
        ),
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="파일 대신 stdout으로 출력",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="파일을 수정하지 않고 generated 문서가 최신인지 확인",
    )
    args = parser.parse_args(argv)
    _assert_current_worktree_import_path()

    output_path = args.output
    if not output_path.is_absolute():
        output_path = PROJECT_ROOT / output_path

    if args.stdout and args.check:
        parser.error("--stdout and --check cannot be used together")

    content = render_bot_lifecycle()
    if args.stdout:
        sys.stdout.write(content)
        return 0
    if args.check:
        return _check_output(output_path, content)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    print(f"Generated {_display_path(output_path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
