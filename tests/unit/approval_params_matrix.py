"""결재 요청 매개변수 처리의 입력 표·실행기·고정 자료 생성 도우미 (#3547).

결재 유형 10개마다 요청의 꼴(맞는 꼴, 키마다 없음과 받는 형식 밖의 값들, 결함이 둘인
꼴)을 실제 ``ApprovalService``와 임시 DB와 가짜 의존성으로 태워 결과를 기록한다.
길은 제출, 재상신, 저장된 대기 결재의 승인, 실행기의 직접 호출, 전결 평가기의 직접
호출이고 제출과 평가기는 전결을 끄고 켠 두 번을 돈다. 값은 모두 가짜다.
고정 자료는 고치기 전의 코드에서 한 번 뽑고, 그 뒤에는 다시 뽑지 않는다::

    PYTHONPATH=src:. python -m tests.unit.approval_params_matrix --write

고정 파일이 이미 있으면 ``--write``는 거부하고 ``--force``가 있어야 덮어쓴다.
``--only <유형>``은 그 유형의 칸만 다시 뽑아 나머지 칸과 합친다(``--force`` 없이).
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import dataclasses
import inspect
import json
import math
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ante.account.errors import AccountNotFoundError
from ante.account.models import TradingMode
from ante.approval.models import ApprovalRequest, ApprovalStatus, ApprovalType
from ante.bot.config import BotStatus
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    ApprovalCreatedEvent,
    ApprovalResolvedEvent,
    NotificationEvent,
)
from ante.main import Services, _init_approval
from tests.unit.test_approval_handlers_characterization import (
    _bot,
    _BotManager,
    _Log,
    _PositionHistory,
    _record,
    _ReportStore,
    _RuleEngineManager,
    _StrategyRegistry,
    _Treasury,
    _TreasuryManager,
)

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "approval_params_baseline.json"
)

TYPES: tuple[str, ...] = tuple(t.value for t in ApprovalType)
PATHS = ("submit", "reopen", "approve", "exec", "evaluate")
AUTO_PATHS = frozenset({"submit", "evaluate"})
FIXED_ID = "fake-approval-0001"
REQUESTER = "agent-fake"

_ABSENT = object()
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_ID_KINDS: list[Any] = [_ABSENT, None, "", 7, True, ["x"], {"k": 1}, 1.5]
_ACCOUNT_KINDS: list[Any] = [
    _ABSENT,
    None,
    "",
    7,
    True,
    ["acc-a"],
    "default",
    "acc-b",
    "a!b",
    "ab",
]
_AMOUNT_KINDS: list[Any] = [
    _ABSENT,
    None,
    "500",
    True,
    False,
    -1,
    -0.5,
    math.inf,
    -math.inf,
    math.nan,
    10**400,
    [500],
    {"v": 500},
    0,
    0.0,
    500.5,
    6_000_000,
    2**63,
    1e308,
]
_CURRENT_KINDS: list[Any] = [
    _ABSENT,
    None,
    "300",
    True,
    -1,
    math.inf,
    math.nan,
    10**400,
    300.0,
    0,
    [300],
]


@dataclass(frozen=True)
class Cell:
    name: str
    type: str
    params: Any
    path: str
    auto: bool


def _with(valid: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    shaped = copy.deepcopy(valid)
    if value is _ABSENT:
        shaped.pop(key, None)
    else:
        shaped[key] = value
    return shaped


def _key_shapes(
    valid: dict[str, Any], kinds: dict[str, list[Any]]
) -> list[dict[str, Any]]:
    return [
        _with(valid, key, value) for key, values in kinds.items() for value in values
    ]


def _merge(valid: dict[str, Any], **changes: Any) -> dict[str, Any]:
    shaped = copy.deepcopy(valid)
    for key, value in changes.items():
        if value is _ABSENT:
            shaped.pop(key, None)
        else:
            shaped[key] = value
    return shaped


_BUDGET = {"account_id": "acc-a", "bot_id": "b-stopped", "amount": 500, "current": 300}
_STRATEGY_ADOPT = {"strategy_id": "s-registered", "report_id": "r-1"}
_STRATEGY_RETIRE = {"strategy_id": "s-adopted", "report_id": "r-1"}
_BOT_CONFIG = {
    "bot_id": "b-new",
    "strategy_id": "s-adopted",
    "name": "가짜 봇",
    "account_id": "acc-a",
    "interval_seconds": 60,
}
_BOT_STRATEGY = {"bot_id": "b-stopped", "strategy_id": "s-adopted"}
_RULE = {"account_id": "acc-a", "bot_id": "b-stopped", "rules": [{"type": "fake"}]}


def _budget_shapes() -> list[Any]:
    v = _BUDGET
    return [
        v,
        {},
        _merge(v, current=_ABSENT),
        _merge(v, reason="가짜 사유"),
        _merge(v, bot_id="b-new"),
        _merge(v, bot_id="b-running", amount=100.0, current=_ABSENT),
        *_key_shapes(
            v,
            {
                "account_id": _ACCOUNT_KINDS,
                "bot_id": [*_ID_KINDS, "b-missing"],
                "amount": _AMOUNT_KINDS,
                "current": _CURRENT_KINDS,
            },
        ),
        _merge(v, account_id="acc-b", amount="500"),
        _merge(v, account_id="acc-b", bot_id=None),
        _merge(v, account_id=7, amount="500"),
        _merge(v, account_id="default", bot_id="", amount=-1),
        _merge(v, bot_id="", amount="x"),
        _merge(v, bot_id=7, current="x"),
        _merge(v, amount=-1, current="x"),
        _merge(v, account_id="acc-b", current="x"),
        _merge(v, bot_id="", current=_ABSENT),
        _merge(v, bot_id="", amount=6_000_000),
    ]


def _strategy_shapes(valid: dict[str, Any]) -> list[Any]:
    kinds = [*_ID_KINDS, "s-missing"]
    return [
        valid,
        {},
        _merge(valid, reason="가짜 사유", strategy_name="가짜"),
        *_key_shapes(
            valid,
            {"strategy_id": kinds, "report_id": [*_ID_KINDS, "r-missing"]},
        ),
        _merge(valid, strategy_id="s-archived"),
        _merge(valid, report_id="r-other-name"),
    ]


def _bot_create_shapes() -> list[Any]:
    def cfg(**changes: Any) -> dict[str, Any]:
        return {"config": _merge(_BOT_CONFIG, **changes)}

    shapes: list[Any] = [
        {"config": dict(_BOT_CONFIG)},
        {},
        {"config": None},
        {"config": ["x"]},
        {"config": "x"},
        {"config": dict(_BOT_CONFIG), "account_id": "acc-a"},
        {"config": dict(_BOT_CONFIG), "reason": "가짜 사유"},
        cfg(extra_key=1),
        cfg(account_id=_ABSENT) | {"account_id": "acc-a"},
        cfg(account_id="acc-live"),
    ]
    kinds: dict[str, list[Any]] = {
        "bot_id": [*_ID_KINDS, "b-stopped", "B!x"],
        "strategy_id": [*_ID_KINDS, "s-registered", "s-missing"],
        "name": [_ABSENT, None, "", 7, ["x"]],
        "account_id": _ACCOUNT_KINDS,
        "interval_seconds": [_ABSENT, None, "60", True, 1.5, 0, -5, [60]],
    }
    for key, values in kinds.items():
        shapes.extend(cfg(**{key: value}) for value in values)
    shapes.extend(
        [
            cfg(bot_id=7, strategy_id=7),
            cfg(bot_id="B!x", account_id=7),
            cfg(strategy_id=_ABSENT, extra_key=1),
        ]
    )
    return shapes


def _bot_strategy_shapes() -> list[Any]:
    v = _BOT_STRATEGY
    return [
        v,
        {},
        _merge(v, reason="가짜 사유"),
        *_key_shapes(
            v,
            {
                "bot_id": [*_ID_KINDS, "b-missing", "b-running", "b-created"],
                "strategy_id": [*_ID_KINDS, "s-registered", "s-missing"],
            },
        ),
        _merge(v, bot_id="b-missing", strategy_id=7),
    ]


def _bot_only_shapes(valid_bot: str) -> list[Any]:
    v = {"bot_id": valid_bot}
    return [
        v,
        {},
        _merge(v, reason="가짜 사유"),
        *_key_shapes(
            v,
            {
                "bot_id": [
                    *_ID_KINDS,
                    "b-missing",
                    "b-running",
                    "b-error",
                    "b-stopped-pos",
                ]
            },
        ),
    ]


def _rule_shapes() -> list[Any]:
    v = _RULE
    return [
        v,
        {},
        _merge(v, reason="가짜 사유"),
        *_key_shapes(
            v,
            {
                "account_id": _ACCOUNT_KINDS,
                "bot_id": [*_ID_KINDS, "b-missing"],
                "rules": [_ABSENT, None, "x", {"k": 1}, []],
            },
        ),
        _merge(v, account_id="acc-b", rules="x"),
        _merge(v, bot_id=7, rules=None),
    ]


SHAPES: dict[str, list[Any]] = {
    "strategy_adopt": _strategy_shapes(_STRATEGY_ADOPT),
    "strategy_retire": _strategy_shapes(_STRATEGY_RETIRE),
    "bot_create": _bot_create_shapes(),
    "bot_assign_strategy": _bot_strategy_shapes(),
    "bot_change_strategy": _bot_strategy_shapes(),
    "bot_stop": _bot_only_shapes("b-running"),
    "bot_resume": _bot_only_shapes("b-stopped"),
    "bot_delete": _bot_only_shapes("b-stopped"),
    "budget_change": _budget_shapes(),
    "rule_change": _rule_shapes(),
}

VALID: dict[str, dict[str, Any]] = {t: SHAPES[t][0] for t in TYPES}


def cells(only: str | None = None) -> list[Cell]:
    """입력의 표 전부(칸 이름은 유일하다). ``only``면 그 유형의 칸만."""
    table: list[Cell] = []
    for approval_type in TYPES:
        if only is not None and approval_type != only:
            continue
        for index, params in enumerate(SHAPES[approval_type]):
            for path in PATHS:
                for auto in (False, True) if path in AUTO_PATHS else (False,):
                    suffix = "on" if auto else "off"
                    table.append(
                        Cell(
                            f"{approval_type}-{index:02d}-{path}-{suffix}",
                            approval_type,
                            params,
                            path,
                            auto,
                        )
                    )
    names = [c.name for c in table]
    if len(names) != len(set(names)):
        raise ValueError("칸 이름이 겹친다")
    return table


class _BudgetTreasury(_Treasury):
    def __init__(self, log: _Log, unallocated: float) -> None:
        super().__init__(log, unallocated)
        self.allocations: dict[str, Any] = {"b-stopped": 300.0, "b-running": 200.0}

    def get_budget(self, bot_id: Any) -> Any:
        self._log.add("treasury.get_budget", bot_id)
        allocated = self.allocations.get(bot_id)
        return None if allocated is None else SimpleNamespace(allocated=allocated)

    async def update_budget(self, bot_id: Any, amount: Any) -> None:
        self._log.add("treasury.update_budget", bot_id, amount)
        self.allocations[bot_id] = amount


class _AccountService:
    def __init__(self, log: _Log) -> None:
        self._log = log

    async def get(self, account_id: Any) -> Any:
        self._log.add("account_service.get", account_id)
        if account_id == "acc-a":
            return SimpleNamespace(trading_mode=TradingMode.VIRTUAL)
        if account_id == "acc-live":
            return SimpleNamespace(trading_mode=TradingMode.LIVE)
        raise AccountNotFoundError(f"가짜 계좌 없음: {account_id!r}")


@dataclass
class _Run:
    s: Services
    log: _Log
    events: list[Any]
    treasury: _BudgetTreasury


async def _build(tmp: Path, *, auto: bool) -> _Run:
    db = Database(str(tmp / "approval.db"))
    await db.connect()
    log = _Log()
    eventbus = EventBus()
    events: list[Any] = []

    async def _on_event(event: Any) -> None:
        events.append(event)

    for event_type in (ApprovalCreatedEvent, ApprovalResolvedEvent, NotificationEvent):
        eventbus.subscribe(event_type, _on_event)

    auto_config = {"enabled": auto, "rules": {}}
    s = Services()
    s.db = db
    s.eventbus = eventbus
    s.config = SimpleNamespace(
        get=lambda key, default=None: (
            auto_config if key == "approval.auto_approve" else {}
        )
    )
    s.account_service = _AccountService(log)
    s.report_store = _ReportStore(log)
    s.strategy_registry = _StrategyRegistry(
        log,
        {
            "s-adopted": _record("adopted"),
            "s-registered": _record("registered"),
            "s-archived": _record("archived"),
        },
    )
    s.bot_manager = _BotManager(
        log,
        {
            name: _bot(name, status)
            for name, status in (
                ("b-stopped", BotStatus.STOPPED),
                ("b-error", BotStatus.ERROR),
                ("b-running", BotStatus.RUNNING),
                ("b-created", BotStatus.CREATED),
                ("b-stopping", BotStatus.STOPPING),
                ("b-stopped-pos", BotStatus.STOPPED),
            )
        },
    )
    treasury = _BudgetTreasury(log, unallocated=1000.0)
    s.treasury_manager = _TreasuryManager(log, {"acc-a": treasury})
    s.rule_engine_manager = _RuleEngineManager(log)
    s.position_history = _PositionHistory(log, {"b-stopped-pos": [object()]})
    await _init_approval(s)
    return _Run(s, log, events, treasury)


async def _close(run: _Run) -> None:
    task = run.s.approval_expire_task
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    assert run.s.db is not None
    await run.s.db.close()


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return _UUID.sub("<id>", value)
    if isinstance(value, list | tuple):
        return [_norm(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _norm(v) for k, v in value.items()}
    return value


def _arg(value: Any) -> list[str]:
    return [type(value).__name__, _norm(repr(value))]


def _calls(log: _Log) -> list[Any]:
    return [
        [name, [_arg(a) for a in args], {k: _arg(v) for k, v in sorted(kw.items())}]
        for name, args, kw in log.calls
    ]


def _events(events: list[Any]) -> list[Any]:
    recorded = []
    for event in events:
        fields = {
            f.name: getattr(event, f.name)
            for f in dataclasses.fields(event)
            if f.name not in ("event_id", "timestamp")
        }
        recorded.append([type(event).__name__, _norm(fields)])
    return recorded


def _error(exc: BaseException) -> dict[str, Any]:
    return {
        "type": type(exc).__name__,
        "code": getattr(exc, "code", None),
        "message": _norm(str(exc)),
    }


async def _rows(run: _Run) -> list[Any]:
    assert run.s.db is not None
    rows = await run.s.db.fetch_all(
        "SELECT id, type, status, params, reviews, history, resolved_by "
        "FROM approvals ORDER BY created_at, id"
    )
    recorded = []
    for row in rows:
        reviews = json.loads(row["reviews"])
        history = json.loads(row["history"])
        recorded.append(
            {
                "id": _norm(row["id"]),
                "type": row["type"],
                "status": row["status"],
                "params": row["params"],
                "reviews": [
                    [r.get("reviewer"), r.get("result"), r.get("detail")]
                    for r in reviews
                ],
                "history": [
                    [h.get("action"), h.get("actor"), _norm(h.get("detail"))]
                    for h in history
                ],
                "resolved_by": row["resolved_by"],
            }
        )
    return recorded


async def _store(run: _Run, cell: Cell, status: str, params: Any) -> None:
    request = ApprovalRequest(
        id=FIXED_ID,
        type=cell.type,
        status=status,
        requester=REQUESTER,
        title="가짜 제목",
        params=copy.deepcopy(params),
        history=[{"action": "created", "actor": REQUESTER, "at": "", "detail": ""}],
        created_at="2026-01-01T00:00:00+00:00",
    )
    await run.s.approval_service._persist_request(request)


async def _act(run: _Run, cell: Cell) -> Any:
    service = run.s.approval_service
    params = copy.deepcopy(cell.params)
    if cell.path == "submit":
        request = await service.create(cell.type, REQUESTER, "가짜 제목", params=params)
        return request.status
    if cell.path == "reopen":
        await _store(run, cell, ApprovalStatus.REJECTED, VALID[cell.type])
        request = await service.reopen(FIXED_ID, REQUESTER, params=params)
        return request.status
    if cell.path == "approve":
        await _store(run, cell, ApprovalStatus.PENDING, cell.params)
        request = await service.approve(FIXED_ID, "user-fake")
        return request.status
    if cell.path == "exec":
        result = service._executors[cell.type](params)
        if inspect.isawaitable(result):
            await result
        return None
    return await service._auto_approve.should_auto_approve(cell.type, params)


async def run_cell(cell: Cell) -> dict[str, Any]:
    """한 칸을 임시 DB와 가짜 의존성으로 태워 결과를 기록한다(외부 연결 없음)."""
    with tempfile.TemporaryDirectory() as tmp:
        run = await _build(Path(tmp), auto=cell.auto)
        try:
            record: dict[str, Any]
            try:
                value = await _act(run, cell)
            except Exception as exc:
                record = {"outcome": "error", **_error(exc)}
            else:
                record = {"outcome": "ok", "value": value}
            record["calls"] = _calls(run.log)
            record["events"] = _events(run.events)
            record["rows"] = await _rows(run)
            record["allocations"] = [
                [k, _arg(v)] for k, v in sorted(run.treasury.allocations.items())
            ]
        finally:
            await _close(run)
    return record


async def run_all(only: str | None = None) -> dict[str, dict[str, Any]]:
    """표의 칸(``only``면 그 유형의 칸)의 결과."""
    return {cell.name: await run_cell(cell) for cell in cells(only)}


def dump(results: dict[str, dict[str, Any]]) -> str:
    """한 줄에 한 칸, 이름 순."""
    lines = [
        json.dumps(name)
        + ": "
        + json.dumps(results[name], ensure_ascii=False, sort_keys=True)
        for name in sorted(results)
    ]
    return "{\n" + ",\n".join(lines) + "\n}\n"


def main(argv: list[str] | None = None, path: Path = FIXTURE) -> int:
    """``--write``로 고정 자료를 쓴다(있으면 ``--force`` 또는 ``--only`` 필요)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--only", choices=TYPES)
    args = parser.parse_args(argv)
    if not args.write:
        parser.print_usage()
        return 2
    if args.only is not None:
        if not path.exists():
            print(f"{path.name}가 없다 — 먼저 --write", file=sys.stderr)
            return 1
        kept = {
            name: record
            for name, record in json.loads(path.read_text(encoding="utf-8")).items()
            if not name.startswith(f"{args.only}-")
        }
        fresh = asyncio.run(run_all(args.only))
        path.write_text(dump(kept | fresh), encoding="utf-8")
        print(f"{path.name}: {args.only} {len(fresh)}칸")
        return 0
    if path.exists() and not args.force:
        print(f"{path.name}가 이미 있다 — 덮어쓰려면 --force", file=sys.stderr)
        return 1
    path.write_text(dump(asyncio.run(run_all())), encoding="utf-8")
    print(f"{path.name}: {len(cells())}칸")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
