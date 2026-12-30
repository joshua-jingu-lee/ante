"""해외 어댑터와 종목 마스터의 내려받기가 쓰는 가짜 HTTP 세션 (#3932, #3937).

소켓을 열지 않는다. ``aiohttp`` 의 세션에서 제품이 쓰는 것만 흉내 낸다. 요청의 방법과
주소와 인자를 그대로 적고, 리다이렉트는 끄지 않으면 실제처럼 따라간다. 한 주소의 답은
``Reply`` 이거나 요청의 인자나 바디를 받아 답을 만드는 함수다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import aiohttp


@dataclass(frozen=True)
class Reply:
    """한 주소의 답. ``hang`` 은 멈추는 자리(``get`` 이나 ``body``)다."""

    status: int = 200
    chunks: tuple[bytes, ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)
    location: str = ""
    repeat: bool = False
    hang: str = ""
    error: Exception | None = None
    body_error: Exception | None = None
    close_before_body: bool = False
    content: Any = None

    @classmethod
    def of(cls, payload: Any, status: int = 200, tr_cont: str | None = None) -> Reply:
        """JSON 본문의 답. ``tr_cont`` 를 주면 그 머리말을 싣는다."""
        headers = {} if tr_cont is None else {"tr_cont": tr_cont}
        body = json.dumps(payload).encode()
        return cls(status=status, chunks=(body,), headers=headers)


Answer = Reply | Callable[[dict[str, str]], Reply]


class _Response:
    def __init__(self, wire: FakeWire, reply: Reply) -> None:
        self._wire = wire
        self._reply = reply
        self.status = reply.status
        self.headers = dict(reply.headers)
        self.content = self if reply.content is None else reply.content

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        if self._reply.close_before_body:
            await self._wire.close()
        while True:
            for chunk in self._reply.chunks:
                await asyncio.sleep(0)
                if self._wire.closed:
                    raise aiohttp.ClientConnectionError("Connection closed")
                for start in range(0, len(chunk), size):
                    yield chunk[start : start + size]
            if not self._reply.repeat:
                break
        if self._reply.hang == "body":
            await asyncio.Event().wait()
        if self._reply.body_error is not None:
            raise self._reply.body_error

    async def read(self) -> bytes:
        return b"".join([chunk async for chunk in self.iter_chunked(1 << 16)])

    async def text(self, **_: Any) -> str:
        return (await self.read()).decode()

    async def json(self) -> Any:
        return json.loads(await self.read())


class _Context:
    def __init__(
        self, wire: FakeWire, url: str, follow: bool, params: dict[str, str]
    ) -> None:
        self._wire = wire
        self._url = url
        self._follow = follow
        self._params = params

    async def __aenter__(self) -> _Response:
        reply = self._wire.replies.get(self._url)
        if reply is None:
            raise AssertionError(f"준비하지 않은 주소로 보냈다: {self._url}")
        if not isinstance(reply, Reply):
            reply = reply(self._params)
        if reply.hang == "get":
            await asyncio.Event().wait()
        if reply.error is not None:
            raise reply.error
        if reply.location and self._follow:
            reply = Reply(chunks=(b"moved",))
        self._wire.open += 1
        return _Response(self._wire, reply)

    async def __aexit__(self, *_: object) -> None:
        self._wire.open -= 1


class FakeWire:
    """주소마다의 답을 가진 세션. ``calls`` 는 방법과 주소와 나머지 인자다."""

    def __init__(self, replies: Mapping[str, Answer]) -> None:
        self.replies: dict[str, Answer] = dict(replies)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.closed = False
        self.open = 0

    def _sent(self, method: str, url: str, options: dict[str, Any]) -> _Context:
        self.calls.append((method, url, options))
        if self.closed:
            raise RuntimeError("Session is closed")
        follow = options.get("allow_redirects", True)
        given = options.get("params") or options.get("json") or {}
        return _Context(self, url, follow, given)

    def get(self, url: str, **options: Any) -> _Context:
        return self._sent("GET", url, options)

    def post(self, url: str, **options: Any) -> _Context:
        return self._sent("POST", url, options)

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> FakeWire:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class RefusingSession(FakeWire):
    """``aiohttp.ClientSession`` 의 자리에 두어 모든 요청을 실패시키는 세션 (#3938)."""

    def __init__(self, *_: object, **__: object) -> None:
        super().__init__({})

    def _sent(self, method: str, url: str, options: dict[str, Any]) -> _Context:
        raise aiohttp.ClientConnectionError("테스트는 실제 주소로 나가지 않는다")
