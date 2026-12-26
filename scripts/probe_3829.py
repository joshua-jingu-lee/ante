"""버리는 브랜치에만 있다: 정산 전의 정지의 시나리오를 변형마다 돌린다 (#3829)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MARK = "PROBE-3829"
SCENARIOS = (
    "tests/e2e/test_stop_before_settlement.py",
    "tests/e2e/probe_shutdown_3829.py",
)
VARIANTS = ("none", "v1", "v2", "v3", "v4")
CELLS = re.compile(r"어긋난 칸: (\{.*\})")
KEPT = ("STOP-BEFORE-SETTLEMENT", "e2e-judge")


def _row(variant: str, case: ET.Element) -> str:
    """변형, 칸, 결과와 초, 끝의 단언에서 어긋난 칸(관측값), 실패 문구의 첫 줄."""
    whole = case.get("name") or ""
    kind = "종료" if "shutdown" in whole else "정지"
    name = f"{kind} " + whole.partition("[")[2].rstrip("]")
    bad = [child for child in case if child.tag in ("failure", "error")]
    outcome = "/".join(child.tag for child in bad) or "passed"
    said = [(c.get("message") or "").splitlines() or [""] for c in bad]
    first = " // ".join(lines[0][:600] for lines in said)
    cells = CELLS.search(first)
    if not bad:
        wrong = "-"
    elif cells is None:
        wrong = "칸이 아니다"
    else:
        pairs = ast.literal_eval(cells[1])
        wrong = ", ".join(f"{k}={seen!r}" for k, (seen, _) in pairs.items())
    seconds = float(case.get("time") or 0)
    return f"{MARK} | {variant} | {name} | {outcome} {seconds:.1f}s | {wrong} | {first}"


def _rows(variant: str, code: int, report: Path) -> list[str]:
    if not report.exists():
        return [f"{MARK} | {variant} | exit {code} | 보고가 없다"]
    cases = list(ET.parse(report).getroot().iter("testcase"))
    head = f"{MARK} | {variant} | exit {code} | 칸 {len(cases)}"
    return [head, *[_row(variant, case) for case in cases]]


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    rows: list[str] = []
    for variant in VARIANTS:
        env = {k: v for k, v in os.environ.items() if k != "ANTE_E2E_VARIANT"}
        if variant != "none":
            env["ANTE_E2E_VARIANT"] = variant
        report = out / f"{variant}.xml"
        print(f"::group::{MARK} RUN {variant}", flush=True)
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", *SCENARIOS, "--tb=short", "-q", "-rA"]
            + [f"--junitxml={report}"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        print(proc.stdout, proc.stderr, "::endgroup::", sep="\n", flush=True)
        rows += _rows(variant, proc.returncode, report)
        found = [re.sub(r"^E\s+", "", x) for x in proc.stdout.splitlines()]
        rows += [
            f"{MARK} | {variant} | {line}"
            for line in dict.fromkeys(found)
            if line.startswith(KEPT)
        ]
    print(f"{MARK} TABLE BEGIN", *rows, f"{MARK} TABLE END", sep="\n", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
