"""``ante feed inject`` 가 봉을 쓰는 거래소의 표 (#3899).

실제 CSV와 실제 저장소로 명령을 끝까지 돌린다. 인증만 가짜다.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import polars as pl
import pytest
from click.testing import CliRunner, Result

from ante.cli.main import cli
from ante.member.models import Member, MemberRole, MemberType

HEADER = "timestamp,open,high,low,close,volume\n"
ROWS = "2026-01-02,100,110,90,105,1000\n2026-01-05,105,115,95,110,2000\n"

_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)


def _run(*args: str) -> Result:
    def authenticate(ctx: object) -> None:
        ctx.obj = {**(ctx.obj or {}), "member": _MASTER}  # type: ignore[attr-defined]

    with patch("ante.cli.main.authenticate_member", side_effect=authenticate):
        return CliRunner(mix_stderr=False).invoke(cli, list(args))


@pytest.fixture
def data(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def bars(tmp_path: Path) -> Path:
    path = tmp_path / "bars.csv"
    path.write_text(HEADER + ROWS, encoding="utf-8")
    return path


@pytest.fixture
def empty(tmp_path: Path) -> Path:
    path = tmp_path / "empty.csv"
    path.write_text(HEADER, encoding="utf-8")
    return path


def _inject(
    csv: Path, data: Path, symbol: str, *extra: str, fmt: str = "text"
) -> Result:
    return _run(
        *("--format", fmt, "feed", "inject", str(csv)),
        *("--data-path", str(data), "--symbol", symbol, *extra),
    )


def _files(data: Path) -> list[str]:
    return sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.is_file())


BEFORE_TEXT = {
    "bars": (
        "\nLoaded 2 rows from bars.csv\n"
        "Normalized: source=external, schema=OHLCV\n"
        "Validated: 2 rows passed\n"
        "Written to ohlcv/1d/KRX/005930/\n"
        "\nInjected 2 rows for 005930 (1d)\n"
    ),
    "empty": (
        "\nLoaded 0 rows from empty.csv\n"
        "Normalized: source=external, schema=OHLCV\n"
        "Validated: 0 rows passed\n"
        "Written to ohlcv/1d/KRX/005930/\n"
        "\nInjected 0 rows for 005930 (1d)\n"
    ),
}
BEFORE_JSON = (
    '{{\n  "rows": {rows},\n  "symbol": "005930",\n  "timeframe": "1d",\n'
    '  "source": "external",\n  "path": "{path}"\n}}\n'
)
"옵션이 생기기 전의 명령에서 받아 둔 출력."


@pytest.mark.parametrize("name", ["bars", "empty"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_without_the_option_output_and_bars_are_as_before(
    request: pytest.FixtureRequest, data: Path, name: str, fmt: str
) -> None:
    csv: Path = request.getfixturevalue(name)
    result = _inject(csv, data, "005930", fmt=fmt)

    rows = {"bars": 2, "empty": 0}[name]
    json_text = BEFORE_JSON.format(rows=rows, path=csv)
    assert result.exit_code == 0
    assert result.stdout == (BEFORE_TEXT[name] if fmt == "text" else json_text)
    if name == "empty":
        assert not data.exists()
        return
    assert _files(data) == ["ohlcv/1d/KRX/005930/2026-01.parquet"]
    stored = pl.read_parquet(data / "ohlcv/1d/KRX/005930/2026-01.parquet")
    assert stored.drop("timestamp").rows() == [
        ("005930", 100.0, 110.0, 90.0, 105.0, 1000, None, "external"),
        ("005930", 105.0, 115.0, 95.0, 110.0, 2000, None, "external"),
    ]
    assert stored["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%S%z").to_list() == [
        "2026-01-02T00:00:00+0000",
        "2026-01-05T00:00:00+0000",
    ]
