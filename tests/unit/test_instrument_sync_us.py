"""미국 종목의 동기화 ``ante instrument sync --exchange US`` (#3938).

파일은 모두 만든 자료이고(``kis_overseas_master``) 받기는 가짜다. 답이 필요한 테스트만
자기 가짜 세션으로 바꾼다.
"""

from __future__ import annotations

import aiohttp
import pytest

from tests.unit.kis_overseas_wire import RefusingSession


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """가짜를 주지 않은 받기는 모두 실패한다. 실제 주소에 닿는 테스트가 없다."""
    monkeypatch.setattr("aiohttp.ClientSession", RefusingSession)


async def test_every_request_is_refused_by_default() -> None:
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectionError):
            session.get("https://example.invalid/")
