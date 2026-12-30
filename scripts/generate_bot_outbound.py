#!/usr/bin/env python3
"""봇에서 나가는 것의 판정의 표 문서 자동 생성/check.

``src/ante/bot/outbound.py``의 자료(나가는 것의 종류, 봇의 때와 그 우선순위, 답의 표
``OUTBOUND``, 게이트웨이의 관문의 표 ``DEPARTURES``)를 읽어
docs/architecture/generated/bot-outbound.md를 생성한다.

SSOT: ``src/ante/bot/outbound.py``
-> docs/architecture/generated/bot-outbound.md

생성기가 손으로 가지는 것은 열거형의 이름의 낱말과 표의 머리글뿐이다. 표의 값은
모두 판정의 자료를 읽어 얻는다. 열거형의 이름의 낱말이 없거나 표에 빠진 짝이 있으면
실패한다.

사용법:
    python scripts/generate_bot_outbound.py
    python scripts/generate_bot_outbound.py --output <path>
    python scripts/generate_bot_outbound.py --stdout
    python scripts/generate_bot_outbound.py --check

    <path> 기본값: docs/architecture/generated/bot-outbound.md
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import sys
from collections.abc import Iterable, Mapping
from enum import Enum
from pathlib import Path
from types import ModuleType
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "bot-outbound.md"
)
GENERATE_COMMAND = (
    "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_bot_outbound.py"
)
KIND_LABELS = {
    "NEW_ORDER": "새 주문(스텝, `on_data`)",
    "FOLLOW_UP": "`on_fill`의 후속 주문",
    "CANCEL": "`on_fill`과 `on_order_update`가 넣는 취소(넣을 때)",
    "MODIFY": "`on_fill`과 `on_order_update`가 넣는 정정(넣을 때)",
    "ON_STOP": "`on_stop`이 넣은 취소와 정정",
    "DRAWN_CANCEL": "꺼낸 취소(발행 직전)",
    "DRAWN_MODIFY": "꺼낸 정정(발행 직전)",
}
PHASE_LABELS = {
    "BLOCKED": "막힘",
    "DELETING": "삭제로 감",
    "CLOSED": "닫힘",
    "OPEN": "열림",
}
PHASE_NOTES = {
    "BLOCKED": "정지, 계좌 정지, 삭제, 서비스 종료의 요청을 감독자가 처리하기 전과 "
    "감독자가 닫힌 뒤",
    "DELETING": "삭제의 요청이 받아들여진 때부터 삭제가 멈춘 봇과 삭제된 봇까지"
    "(관리자의 목록의 그 이름이 그 봇 객체가 아니어도)",
    "CLOSED": "콜백이 시작될 때의 실행의 주문이 닫혔거나 세대가 바뀜"
    "(재시작 대기, 쉼, 정리 중)",
    "OPEN": "그 밖",
}
DEPARTURE_LABELS = {
    "SUBMIT": "새 주문의 제출",
    "MODIFY": "정정의 제출",
    "CANCEL": "취소의 제출",
}
STANDING_LABELS = {
    "LISTED": "목록에 있음",
    "STOPPED": "게이트웨이가 받은 뒤 기다리는 사이에 멈춤",
    "DELETING": "삭제로 감(멈춘 삭제 포함)",
    "ABSENT": "목록에 없음",
}
ANSWER_LABELS = {"SEND": "낸다", "KEEP": "둔다", "DROP": "버린다"}


class GenerationError(RuntimeError):
    """판정의 자료를 표로 옮길 수 없다(이름의 낱말이 없거나 빠진 짝)."""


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


def _label(labels: Mapping[str, str], member: Enum) -> str:
    try:
        return labels[member.name]
    except KeyError:
        raise GenerationError(f"이름의 낱말이 없다: {member!r}") from None


def _row(cells: Iterable[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def render(m: ModuleType) -> str:
    """판정 모듈에서 문서 전체를 만든다."""
    phases = list(m.PRIORITY)
    if sorted(p.name for p in phases) != sorted(p.name for p in m.Phase):
        raise GenerationError("우선순위에 모든 때가 한 번씩 있지 않다")
    missing = [(k, p) for k in m.Kind for p in m.Phase if (k, p) not in m.OUTBOUND]
    if missing:
        raise GenerationError(f"표에 빠진 짝: {missing!r}")
    absent = [
        (d, s) for d in m.Departure for s in m.Standing if (d, s) not in m.DEPARTURES
    ]
    if absent:
        raise GenerationError(f"관문의 표에 빠진 짝: {absent!r}")
    lines = [
        "# Ante Bot Outbound",
        "",
        "봇에서 전략의 것이 나가는 자리의 판정(`src/ante/bot/outbound.py`)을 표로 "
        "정리한 문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_bot_outbound.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 판정의 표를 수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{GENERATE_COMMAND}`",
        f"> Check 명령: `{GENERATE_COMMAND} --check`",
        "",
        "## 1. 봇의 때와 그 우선순위",
        "",
        "참인 때 가운데 위의 것이 그 봇의 때다.",
        "",
        _row(["차례", "때", "뜻"]),
        _row(["---", "---", "---"]),
    ]
    for order, phase in enumerate(phases, start=1):
        note = _label(PHASE_NOTES, phase)
        lines.append(_row([str(order), _label(PHASE_LABELS, phase), note]))
    lines += [
        "",
        "## 2. 나가는 것의 답",
        "",
        "「낸다」는 곧바로 발행, 「둔다」는 대기 액션으로 쌓음, 「버린다」는 "
        "경고 로그를 남기고 버림이다. 새 주문과 후속 주문은 시그널마다 발행 직전에, "
        "취소와 정정은 넣을 때와 발행 직전에 판정한다. 넣을 때 삭제로 가는 봇에는 "
        "쌓지 않고(다음 실행이 없다) 이미 꺼낸 취소는 낸다.",
        "",
        _row(["나가는 것", *(_label(PHASE_LABELS, p) for p in phases)]),
        _row(["---"] * (len(phases) + 1)),
    ]
    for kind in m.Kind:
        cells = [_label(ANSWER_LABELS, m.admit(kind, p)) for p in phases]
        lines.append(_row([_label(KIND_LABELS, kind), *cells]))
    lines += [
        "",
        "## 3. 이 표가 정하지 않는 것",
        "",
        "- 둔 대기 액션을 꺼내는 때: 시그널을 낸 뒤(시그널 수 초과면 시그널을 내지 "
        "않고 취소만) 묶음의 앞의 확인"
        "(`src/ante/bot/bot.py`의 실행 루프)이 정한다. "
        "그 확인이 막힘이면 꺼내지 않으므로 "
        "같은 막힘에서 취소가 묶음의 앞이면 대기 액션에 남고 도중이면 나간다.",
        "- 정리가 그때까지 쌓인 대기 액션을 버리는 것: 정리의 계획(`src/ante/bot/"
        "lifecycle.py`의 `STOP_PLAN`, `DELETE_PLAN`, `STEP_EFFECTS`)의 "
        "액션 버림 단계가 정한다.",
        "- 범위 밖의 액션: `on_step`, `on_start`, `on_data`, 콜백이 띄운 태스크가 넣은 "
        "취소와 정정은 넣을 때는 판정을 지나지 않고 두며 발행 직전에 지난다.",
        "",
        "## 4. 게이트웨이의 관문",
        "",
        "위의 판정을 지나 발행된 것도 증권사로 나가기 직전에 "
        "게이트웨이(`src/ante/gateway/gateway.py`)가 봇 관리자의 목록에서 본 그 봇의 "
        "처지를 다시 묻는다. 「버린다」는 주문이면 `OrderFailedEvent`와 알림, "
        "정정이면 `OrderModifyRejectedEvent`로 끝나고 사유는 `bot_deleted`다. "
        "기다림의 사이에 멈췄는지는 매수에만 묻는다. 보낼 준비가 기다린 매수는 "
        "봇의 때가 받은 때와 같은지도 묻는다. 그 사유는 `bot_stopped`다. "
        "취소는 묻지 않고 낸다.",
        "",
        _row(["나가는 것", *(_label(STANDING_LABELS, s) for s in m.Standing)]),
        _row(["---"] * (len(m.Standing) + 1)),
    ]
    for departure in m.Departure:
        answers = [
            _label(ANSWER_LABELS, m.DEPARTURES[(departure, s)]) for s in m.Standing
        ]
        lines.append(_row([_label(DEPARTURE_LABELS, departure), *answers]))
    lines.append("")
    return "\n".join(lines)


def render_bot_outbound() -> str:
    """실제 판정 모듈로 문서를 만든다."""
    from ante.bot import outbound

    return render(outbound)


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
    diff = difflib.unified_diff(
        current.splitlines(),
        content.splitlines(),
        fromfile=f"a/{rel_output}",
        tofile=f"b/{rel_output}",
        lineterm="",
    )
    for line in diff:
        print(line)
    return 1


def main(argv: list[str] | None = None) -> int:
    """스크립트 진입점."""
    parser = argparse.ArgumentParser(
        description="봇에서 나가는 것의 판정의 표 문서 자동 생성/check",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=(
            "출력 파일 경로. 상대 경로는 저장소 루트 기준으로 해석한다 "
            "(기본: docs/architecture/generated/bot-outbound.md)"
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

    content = render_bot_outbound()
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
