"""기동 경로에서 불량 잔고 동기화 주기를 거부한다 (Refs #3136)."""

from pathlib import Path

import pytest

from ante.config import Config, ConfigError
from ante.main import Services, _init_core


@pytest.mark.parametrize("value", [0, -5, "300", float("nan"), True])
async def test_init_core_stops_before_db_on_invalid_interval(
    tmp_path: Path, value: object
) -> None:
    """불량 주기면 _init_core가 ConfigError로 멈추고 DB를 열지 않는다."""
    db_path = tmp_path / "db" / "ante.db"
    s = Services()
    s.config = Config(
        static={
            "db": {"path": str(db_path)},
            "treasury": {"sync_interval_seconds": value},
        },
        secrets={},
    )
    with pytest.raises(ConfigError, match="treasury.sync_interval_seconds"):
        await _init_core(s)
    assert s.db is None
    assert not db_path.parent.exists()
