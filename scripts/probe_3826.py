"""버리는 브랜치에만 있다: 날을 넘는 재기동의 시나리오를 변형마다 돌린다 (#3826)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MARK = "PROBE-3826"
SCENARIO = "tests/e2e/test_day_crossing_restart.py"
VARIANTS = ("none", "v1", "v2", "v3", "v4", "v5", "v6")
CELLS = re.compile(r"어긋난 칸: (\{.*\})")


def _row(variant: str, code: int, report: Path) -> str:
    """변형, 종료 코드, 결과와 초, 어긋난 칸(관측값), 실패 문구의 첫 줄."""
    if not report.exists():
        return f"{MARK} | {variant} | exit {code} | 보고가 없다"
    (case,) = ET.parse(report).getroot().iter("testcase")
    bad = [child for child in case if child.tag in ("failure", "error")]
    outcome = "/".join(child.tag for child in bad) or "passed"
    said = [(c.get("message") or "").splitlines() or [""] for c in bad]
    first = " // ".join(lines[0][:400] for lines in said)
    cells = CELLS.search(first)
    if not bad:
        wrong = "-"
    elif cells is None:
        wrong = "칸이 아니다"
    else:
        pairs = ast.literal_eval(cells[1])
        wrong = ", ".join(f"{k}={seen!r}" for k, (seen, _) in pairs.items())
    seconds = float(case.get("time") or 0)
    return (
        f"{MARK} | {variant} | exit {code} | {outcome} {seconds:.1f}s | {wrong}"
        f" | {first}"
    )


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
            [sys.executable, "-m", "pytest", SCENARIO, "--tb=short", "-q", "-rA"]
            + [f"--junitxml={report}"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        print(proc.stdout, proc.stderr, "::endgroup::", sep="\n", flush=True)
        rows.append(_row(variant, proc.returncode, report))
        rows += [
            f"{MARK} | {variant} | {line}"
            for line in dict.fromkeys(proc.stdout.splitlines())
            if line.startswith("DAY-CROSSING")
        ]
    print(f"{MARK} TABLE BEGIN", *rows, f"{MARK} TABLE END", sep="\n", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
