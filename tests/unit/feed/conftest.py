"""feed 단위 테스트 공용 픽스처."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.unit.feed.datagokr_stub import DataGoKrStub


@pytest.fixture
def dg_stub() -> Iterator[DataGoKrStub]:
    """127.0.0.1의 data.go.kr 흉내 서버 (테스트마다 새로)."""
    stub = DataGoKrStub()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()
