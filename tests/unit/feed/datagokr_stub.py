"""data.go.kr을 흉내 내는 127.0.0.1 서버와 본문 도우미 (#3710).

수집기의 실제 ``_do_request``(aiohttp 세션과 응답의 디코딩)를 지나게 한다.
서버는 별도 스레드의 루프에서 돌아 동기 CLI 테스트에서도 쓸 수 있다.
외부 주소에는 닿지 않는다. 키는 누가 봐도 가짜인 글이다.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from yarl import URL

from ante.feed.sources.data_go_kr import BASE_URL

V3_PATH = URL(BASE_URL).path

GATEWAY_NULL_KEY = {
    "OpenAPI_ServiceResponse": {
        "cmmMsgHeader": {
            "errMsg": "SERVICE_KEY_IS_NULL",
            "returnAuthMsg": "서비스 접근거부",
            "returnReasonCode": "20",
        }
    }
}
GATEWAY_NOT_REGISTERED = {
    "OpenAPI_ServiceResponse": {
        "cmmMsgHeader": {
            "errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
            "returnAuthMsg": "등록되지 않은 서비스키",
            "returnReasonCode": "30",
        }
    }
}


def gateway(code: str | None, err: str | None = None, msg: str | None = None) -> dict:
    """게이트웨이 형식(``OpenAPI_ServiceResponse.cmmMsgHeader``)의 본문."""
    header: dict[str, str] = {}
    if err is not None:
        header["errMsg"] = err
    if msg is not None:
        header["returnAuthMsg"] = msg
    if code is not None:
        header["returnReasonCode"] = code
    return {"OpenAPI_ServiceResponse": {"cmmMsgHeader": header}}


def legacy(code: str, msg: str = "MSG") -> dict:
    """기존 형식(``response.header``)의 본문."""
    return {"response": {"header": {"resultCode": code, "resultMsg": msg}}}


def page(items: list[dict], total: int, page_no: int = 1) -> dict:
    """정상(``00``) 한 페이지. 페이지 정보는 숫자다."""
    return {
        "response": {
            "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
            "body": {
                "numOfRows": 1000,
                "pageNo": page_no,
                "totalCount": total,
                "items": {"item": items} if items else "",
            },
        }
    }


@dataclass(frozen=True)
class Reply:
    """서버가 돌려줄 응답 하나. ``body`` 가 None이면 본문이 없다.

    ``truncated`` 면 본문을 다 보내기 전에 연결을 끊는다(본문 읽기가 실패한다).
    """

    status: int = 200
    body: Any = None
    content_type: str = "application/json"
    truncated: bool = False

    def render(self) -> web.Response:
        if self.body is None:
            return web.Response(status=self.status)
        if isinstance(self.body, (dict, list)):
            text = json.dumps(self.body, ensure_ascii=False)
        else:
            text = str(self.body)
        return web.Response(
            status=self.status, text=text, content_type=self.content_type
        )


async def _truncated(request: web.Request, status: int) -> web.StreamResponse:
    """길이를 200바이트로 알리고 몇 바이트만 보낸 뒤 연결을 끊는다."""
    resp = web.StreamResponse(status=status)
    resp.content_type = "application/json"
    resp.content_length = 200
    await resp.prepare(request)
    await resp.write(b'{"OpenAPI_Servi')
    assert request.transport is not None
    request.transport.close()
    return resp


class DataGoKrStub:
    """차례대로 응답하는 서버. 마지막 응답은 되풀이한다."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        self._replies: list[Reply] = []
        self._lock = threading.Lock()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._runner: web.AppRunner | None = None
        self._port = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def script(self, *replies: Reply) -> None:
        with self._lock:
            self._replies = list(replies)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}{V3_PATH}"

    @property
    def paths(self) -> list[str]:
        return [p for p, _ in self.requests]

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        with self._lock:
            self.requests.append((request.path, dict(request.query)))
            if not self._replies:
                reply = Reply(599, "no script", "text/plain")
            elif len(self._replies) > 1:
                reply = self._replies.pop(0)
            else:
                reply = self._replies[0]
        if reply.truncated:
            return await _truncated(request, reply.status)
        return reply.render()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start())
        self._ready.set()
        self._loop.run_forever()

    async def _start(self) -> None:
        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self._port = self._runner.addresses[0][1]

    def start(self) -> None:
        self._thread.start()
        assert self._ready.wait(10), "서버가 뜨지 않았다"

    def stop(self) -> None:
        if self._runner is not None:
            fut = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop)
            fut.result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()
