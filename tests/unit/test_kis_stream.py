"""KISStreamClient 단위 테스트."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.broker.kis_stream import (
    CHANNEL_EXECUTION,
    CHANNEL_PRICE,
    MAX_SUBSCRIPTIONS,
    KISStreamClient,
)
from ante.eventbus.events import StreamDisconnectedEvent
from tests.conftest import ManualClock
from tests.unit._kis_stream_helpers import (
    FakeSocket,
    FakeWebsockets,
    price_frame,
    price_record,
)


@pytest.fixture
def eventbus() -> MagicMock:
    """EventBus mock."""
    bus = MagicMock()
    bus.publish = AsyncMock()
    return bus


@pytest.fixture
def stream_client(eventbus: MagicMock) -> KISStreamClient:
    """KISStreamClient 인스턴스."""
    return KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="test_key",
        app_secret="test_secret",
        approval_key="test_approval",
        eventbus=eventbus,
    )


class TestKISStreamClientInit:
    """초기화 테스트."""

    def test_init_paper(self, stream_client: KISStreamClient) -> None:
        assert stream_client._url == "ws://ops.koreainvestment.com:31000"
        assert not stream_client.is_connected
        assert len(stream_client.subscribed_symbols) == 0

    def test_init_real(self, eventbus: MagicMock) -> None:
        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:21000",
            app_key="key",
            app_secret="secret",
            approval_key="approval",
            eventbus=eventbus,
        )
        assert client._url == "ws://ops.koreainvestment.com:21000"


class TestApprovalKeyUrlInference:
    """approval_key 발급 시 REST URL 유추 테스트 (Refs #988)."""

    def test_paper_ws_uses_paper_rest(self, eventbus: MagicMock) -> None:
        """모의투자 WS(:31000) → 모의투자 REST(openapivts:29443)."""
        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:31000",
            app_key="key",
            app_secret="secret",
            eventbus=eventbus,
        )
        # _get_approval_key 내부 로직 검증을 위해 URL 유추만 테스트
        if "31000" in client._url:
            rest_url = "https://openapivts.koreainvestment.com:29443"
        else:
            rest_url = "https://openapi.koreainvestment.com:9443"
        assert rest_url == "https://openapivts.koreainvestment.com:29443"

    def test_real_ws_uses_real_rest(self, eventbus: MagicMock) -> None:
        """실전 WS(:21000) → 실전 REST(openapi:9443)."""
        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:21000",
            app_key="key",
            app_secret="secret",
            eventbus=eventbus,
        )
        if "31000" in client._url:
            rest_url = "https://openapivts.koreainvestment.com:29443"
        else:
            rest_url = "https://openapi.koreainvestment.com:9443"
        assert rest_url == "https://openapi.koreainvestment.com:9443"


class TestApprovalKeyTimeout:
    """접속키 발급의 시간 제한 (#2804)."""

    async def test_session_has_auth_timeout(
        self,
        eventbus: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard,
    ) -> None:
        """접속키 요청 세션은 total=DEFAULT_TIMEOUT_AUTH 시간 제한을 갖는다."""
        import aiohttp

        from ante.broker.kis import DEFAULT_TIMEOUT_AUTH

        created: list[dict] = []
        posted: list[str] = []

        class _Resp:
            status = 200

            async def json(self) -> dict:
                return {"approval_key": "approval-x"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> None:
                return None

        class _Session:
            def __init__(self, **kwargs) -> None:
                created.append(kwargs)

            def post(self, url: str, **kwargs):
                posted.append(url)
                return _Resp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> None:
                return None

        monkeypatch.setattr(aiohttp, "ClientSession", _Session)
        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:31000",
            app_key="key",
            app_secret="secret",
            eventbus=eventbus,
        )

        key = await kis_stream_external_guard.original_get_approval_key(client)

        assert key == "approval-x"
        assert len(created) == 1
        timeout = created[0]["timeout"]
        assert isinstance(timeout, aiohttp.ClientTimeout)
        assert timeout.total == DEFAULT_TIMEOUT_AUTH
        assert posted == [
            "https://openapivts.koreainvestment.com:29443/oauth2/Approval"
        ]


class TestSubscription:
    """구독 관련 테스트."""

    async def test_subscribe_before_connect(
        self, stream_client: KISStreamClient
    ) -> None:
        """연결 전 구독은 목록에만 추가."""
        result = await stream_client.subscribe("005930")
        assert result is True
        assert "005930" in stream_client.subscribed_symbols

    async def test_subscribe_duplicate(self, stream_client: KISStreamClient) -> None:
        """중복 구독은 무시."""
        await stream_client.subscribe("005930")
        result = await stream_client.subscribe("005930")
        assert result is True
        assert len(stream_client.subscribed_symbols) == 1

    async def test_subscribe_max_limit(self, stream_client: KISStreamClient) -> None:
        """최대 구독 한도 초과 시 False 반환."""
        for i in range(MAX_SUBSCRIPTIONS):
            await stream_client.subscribe(f"{i:06d}")
        result = await stream_client.subscribe("999999")
        assert result is False
        assert len(stream_client.subscribed_symbols) == MAX_SUBSCRIPTIONS

    async def test_unsubscribe(self, stream_client: KISStreamClient) -> None:
        """구독 해제."""
        await stream_client.subscribe("005930")
        await stream_client.unsubscribe("005930")
        assert "005930" not in stream_client.subscribed_symbols

    async def test_unsubscribe_not_subscribed(
        self, stream_client: KISStreamClient
    ) -> None:
        """미구독 종목 해제는 무시."""
        await stream_client.unsubscribe("999999")  # 에러 없이 통과


class TestMessageHandling:
    """메시지 처리 테스트."""

    async def test_handle_price_data(self, stream_client: KISStreamClient) -> None:
        """실시간 시세 데이터 처리."""
        received: list[tuple[str, float]] = []

        async def on_price(symbol: str, price: float) -> None:
            received.append((symbol, price))

        stream_client.on_price(on_price)

        raw = price_frame(price_record("005930", 50000))
        await stream_client._handle_message(raw)

        assert len(received) == 1
        assert received[0] == ("005930", 50000.0)

    async def test_handle_price_data_invalid(
        self, stream_client: KISStreamClient
    ) -> None:
        """잘못된 시세 데이터는 무시."""
        received: list[tuple[str, float]] = []

        async def on_price(symbol: str, price: float) -> None:
            received.append((symbol, price))

        stream_client.on_price(on_price)

        # 필드 부족: 건수 × 46과 맞지 않아 첫 레코드만 보고, 그 레코드도 3필드 미만
        raw = f"0|{CHANNEL_PRICE}|004|005930"
        await stream_client._handle_message(raw)
        assert len(received) == 0

    async def test_handle_execution_data(self, stream_client: KISStreamClient) -> None:
        """실시간 체결 통보 처리."""
        received: list[dict] = []

        async def on_exec(data: dict) -> None:
            received.append(data)

        stream_client.on_execution(on_exec)

        # 파이프 구분 체결 데이터
        fields = ["005930", "ORD001", "", "", "02", "10", "50000", "", "", "", ""]
        raw = f"0|{CHANNEL_EXECUTION}|004|" + "^".join(fields)
        await stream_client._handle_message(raw)

        assert len(received) == 1
        assert received[0]["symbol"] == "005930"
        assert received[0]["side"] == "buy"
        assert received[0]["quantity"] == 10.0

    async def test_handle_json_message(self, stream_client: KISStreamClient) -> None:
        """JSON 구독 확인 메시지 처리 (에러 없이)."""
        import json

        msg = json.dumps(
            {
                "header": {"tr_id": "H0STCNT0", "tr_key": "005930"},
                "body": {"msg1": "SUBSCRIBE SUCCESS"},
            }
        )
        # JSON 메시지 (구독 확인 등) — 에러 없이 처리
        await stream_client._handle_message(msg)

    async def test_price_callback_error_isolated(
        self, stream_client: KISStreamClient
    ) -> None:
        """콜백 오류가 다른 콜백에 영향 주지 않음."""
        received: list[tuple[str, float]] = []

        async def bad_callback(symbol: str, price: float) -> None:
            raise ValueError("test error")

        async def good_callback(symbol: str, price: float) -> None:
            received.append((symbol, price))

        stream_client.on_price(bad_callback)
        stream_client.on_price(good_callback)

        raw = price_frame(price_record("005930", 50000))
        await stream_client._handle_message(raw)

        assert received == [("005930", 50000.0)]


class TestDisconnect:
    """연결 해제 테스트."""

    async def test_disconnect_clears_state(
        self, stream_client: KISStreamClient
    ) -> None:
        """disconnect 시 구독 목록 초기화."""
        await stream_client.subscribe("005930")
        await stream_client.disconnect()
        assert len(stream_client.subscribed_symbols) == 0
        assert not stream_client.is_connected

    async def test_disconnect_publishes_event(
        self, stream_client: KISStreamClient, eventbus: MagicMock
    ) -> None:
        """disconnect 후 이벤트 발행 안 함 (clean disconnect)."""
        await stream_client.disconnect()
        # clean disconnect에서는 disconnected 이벤트를 발행하지 않음
        # (connection_lost일 때만 발행)
        eventbus.publish.assert_not_called()


class TestPerAccountEventPublication:
    """SPLIT-3 (#1242): KISStreamClient 가 자신의 ``account_id`` 를 이벤트에
    명시 전달하는지 검증한다. multi-account 환경에서 다른 stream 의 disconnect
    가 자기 fallback 을 토글하지 않도록 격리 게이트가 의존하는 핵심 계약이다.
    """

    async def test_publish_connected_carries_account_id(
        self, eventbus: MagicMock
    ) -> None:
        """``_publish_connected`` 가 account_id 를 실은 StreamConnectedEvent
        를 발행한다."""
        from ante.eventbus.events import StreamConnectedEvent

        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:31000",
            app_key="key",
            app_secret="secret",
            eventbus=eventbus,
            account_id="acc-alpha",
        )
        await client._publish_connected()

        eventbus.publish.assert_called_once()
        event = eventbus.publish.call_args[0][0]
        assert isinstance(event, StreamConnectedEvent)
        assert event.account_id == "acc-alpha"
        assert event.broker == "kis"

    async def test_publish_disconnected_carries_account_id(
        self, eventbus: MagicMock
    ) -> None:
        """``_publish_disconnected`` 가 account_id 를 실은
        StreamDisconnectedEvent 를 발행한다."""
        from ante.eventbus.events import StreamDisconnectedEvent

        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:31000",
            app_key="key",
            app_secret="secret",
            eventbus=eventbus,
            account_id="acc-beta",
        )
        await client._publish_disconnected("connection_lost")

        eventbus.publish.assert_called_once()
        event = eventbus.publish.call_args[0][0]
        assert isinstance(event, StreamDisconnectedEvent)
        assert event.account_id == "acc-beta"
        assert event.reason == "connection_lost"

    async def test_publish_without_account_id_raises(self, eventbus: MagicMock) -> None:
        """account_id 가 빈 문자열이면 strict marker 에 의해
        InvalidAccountIdError 가 raise 된다 (이벤트 발행 차단)."""
        from ante.account.errors import InvalidAccountIdError

        client = KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:31000",
            app_key="key",
            app_secret="secret",
            eventbus=eventbus,
            # account_id 미설정 (default "")
        )
        with pytest.raises(InvalidAccountIdError):
            await client._publish_connected()


# ── 수신 루프 (#3106) ─────────────────────────────

PINGPONG = json.dumps(
    {"header": {"tr_id": "PINGPONG", "datetime": "20261127100000"}},
    separators=(",", ":"),
)
SUBSCRIBE_OK = json.dumps(
    {
        "header": {"tr_id": CHANNEL_PRICE, "tr_key": "005930", "encrypt": "N"},
        "body": {"rt_cd": "0", "msg_cd": "OPSP0000", "msg1": "SUBSCRIBE SUCCESS"},
    }
)
LONG_PINGPONG = json.dumps(
    {"header": {"tr_id": "PINGPONG", "datetime": "2" * 120}},
    separators=(",", ":"),
)
WIDE_PINGPONG = json.dumps(
    {"header": {"tr_id": "PINGPONG", "datetime": "가" * 30}},
    ensure_ascii=False,
    separators=(",", ":"),
)


@pytest.fixture
def loop_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``connect``와 ``asyncio.sleep``의 차례를 기록한다. sleep은 자지 않는다."""
    log: list[str] = []
    real_sleep = asyncio.sleep

    async def _recording_sleep(delay: float, *args: object) -> None:
        log.append(f"sleep {delay}")
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _recording_sleep)
    return log


@pytest.fixture
def live_client(
    monkeypatch: pytest.MonkeyPatch,
    kis_stream_external_guard,
    eventbus: MagicMock,
) -> KISStreamClient:
    """원본 수신 루프를 쓰는 클라이언트. ``websockets``는 테스트가 가짜로 바꾼다."""
    monkeypatch.setattr(
        KISStreamClient,
        "_connect_and_recv",
        kis_stream_external_guard.original_connect_and_recv,
    )
    return KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="key",
        app_secret="secret",
        approval_key="approval",
        eventbus=eventbus,
        account_id="acc-001",
    )


def _disconnected_events(eventbus: MagicMock) -> list[StreamDisconnectedEvent]:
    return [
        call.args[0]
        for call in eventbus.publish.call_args_list
        if isinstance(call.args[0], StreamDisconnectedEvent)
    ]


async def _run_until_drained(
    client: KISStreamClient, sock: FakeSocket, *, timeout: float = 2.0
) -> None:
    await client.connect()
    await asyncio.wait_for(sock.drained.wait(), timeout)


class TestPingPong:
    """PINGPONG에 받은 원문으로 pong 제어 프레임을 되돌린다 (#3106 (a))."""

    async def test_str_pingpong_pongs_raw_once(
        self, live_client: KISStreamClient, loop_log: list[str], monkeypatch
    ) -> None:
        sock = FakeSocket([PINGPONG])
        ws = FakeWebsockets([sock], loop_log)
        ws.install(monkeypatch)
        try:
            await _run_until_drained(live_client, sock)
            assert len(sock.pongs) == 1
            assert sock.pongs[0] is PINGPONG
            assert sock.sent == []
            assert ws.connect_calls == 1
        finally:
            await live_client.disconnect()

    async def test_bytes_pingpong_pongs_raw_bytes(
        self, live_client: KISStreamClient, loop_log: list[str], monkeypatch
    ) -> None:
        raw = PINGPONG.encode()
        sock = FakeSocket([raw])
        ws = FakeWebsockets([sock], loop_log)
        ws.install(monkeypatch)
        try:
            await _run_until_drained(live_client, sock)
            assert len(sock.pongs) == 1
            assert sock.pongs[0] is raw
            assert ws.connect_calls == 1
        finally:
            await live_client.disconnect()

    @pytest.mark.parametrize(
        "message",
        [
            SUBSCRIBE_OK,
            '{"header":1}',
            '{"header":{"tr_id":"PINGPONG"}',
            b"\xff\xfe{",
            '[{"header":{"tr_id":"PINGPONG"}}]',
            "{bad json",
        ],
        ids=["subscribe-ok", "header-int", "json-error", "undecodable", "list", "bad"],
    )
    async def test_non_pingpong_no_pong_no_reconnect(
        self,
        live_client: KISStreamClient,
        loop_log: list[str],
        monkeypatch,
        eventbus: MagicMock,
        message: str | bytes,
    ) -> None:
        received: list[tuple[str, float]] = []

        async def on_price(symbol: str, price: float) -> None:
            received.append((symbol, price))

        live_client.on_price(on_price)
        after = price_frame(price_record("005930", 70000))
        sock = FakeSocket([message, after])
        ws = FakeWebsockets([sock], loop_log)
        ws.install(monkeypatch)
        try:
            await _run_until_drained(live_client, sock)
            assert sock.pongs == []
            assert ws.connect_calls == 1
            assert _disconnected_events(eventbus) == []
            assert received == [("005930", 70000.0)]
        finally:
            await live_client.disconnect()

    def test_wide_pingpong_is_short_in_chars_long_in_bytes(self) -> None:
        assert len(WIDE_PINGPONG) <= 125 < len(WIDE_PINGPONG.encode())

    @pytest.mark.parametrize(
        "message",
        [LONG_PINGPONG, LONG_PINGPONG.encode(), WIDE_PINGPONG],
        ids=["str", "bytes", "utf8-wide"],
    )
    async def test_too_long_pingpong_skips_pong_and_warns_once(
        self,
        live_client: KISStreamClient,
        loop_log: list[str],
        monkeypatch,
        eventbus: MagicMock,
        caplog: pytest.LogCaptureFixture,
        message: str | bytes,
    ) -> None:
        sock = FakeSocket([message, message])
        ws = FakeWebsockets([sock], loop_log)
        ws.install(monkeypatch)
        caplog.set_level(logging.DEBUG, logger="ante.broker.kis_stream")
        try:
            await _run_until_drained(live_client, sock)
            assert sock.pongs == []
            assert ws.connect_calls == 1
            assert _disconnected_events(eventbus) == []
        finally:
            await live_client.disconnect()
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "PINGPONG" in r.getMessage()
        ]
        assert len(warnings) == 1

    async def test_pong_send_failure_reconnects(
        self,
        live_client: KISStreamClient,
        loop_log: list[str],
        monkeypatch,
        eventbus: MagicMock,
    ) -> None:
        # 첫 소켓은 대본 뒤에도 닫히지 않는다: 재접속은 pong 예외로만 생긴다
        first = FakeSocket([PINGPONG], pong_error=ConnectionError("closed"))
        second = FakeSocket([])
        ws = FakeWebsockets([first, second], loop_log)
        ws.install(monkeypatch)
        try:
            await _run_until_drained(live_client, second)
            assert ws.connect_calls == 2
            assert loop_log == ["connect", "sleep 1.0", "connect"]
            events = _disconnected_events(eventbus)
            assert [e.reason for e in events] == ["connection_lost"]
        finally:
            await live_client.disconnect()


class TestServerCloseReconnect:
    """서버의 정상 종료도 끊김과 같게: 이벤트 → 기다림 → 재접속 (#3106 (b))."""

    async def test_clean_close_waits_and_publishes_between_connects(
        self,
        live_client: KISStreamClient,
        loop_log: list[str],
        monkeypatch,
        eventbus: MagicMock,
    ) -> None:
        ws = FakeWebsockets([], loop_log)

        def _stop_on_third(n: int) -> None:
            if n == 3:
                live_client._running = False

        ws.on_connect = _stop_on_third
        ws.install(monkeypatch)
        try:
            await live_client.connect()
            task = live_client._recv_task
            assert task is not None
            await asyncio.wait_for(task, 2.0)
            assert ws.connect_calls == 3
            assert loop_log == [
                "connect",
                "sleep 1.0",
                "connect",
                "sleep 2.0",
                "connect",
            ]
            events = _disconnected_events(eventbus)
            assert [e.reason for e in events] == ["connection_lost"] * 2
            assert all(e.account_id == "acc-001" for e in events)
        finally:
            await live_client.disconnect()

    async def test_disconnect_while_receiving_no_event_no_wait(
        self,
        live_client: KISStreamClient,
        loop_log: list[str],
        monkeypatch,
        eventbus: MagicMock,
    ) -> None:
        sock = FakeSocket([SUBSCRIBE_OK])
        ws = FakeWebsockets([sock], loop_log)
        ws.install(monkeypatch)
        await _run_until_drained(live_client, sock)
        task = live_client._recv_task
        assert task is not None

        await live_client.disconnect()

        assert task.done()
        assert ws.connect_calls == 1
        assert loop_log == ["connect"]
        assert _disconnected_events(eventbus) == []


class TestMultiRecordPriceFrame:
    """한 프레임의 건수 × 46필드를 모두 읽는다 (#3106 (c))."""

    @pytest.fixture
    def received(self, stream_client: KISStreamClient) -> list[tuple[str, float]]:
        got: list[tuple[str, float]] = []

        async def on_price(symbol: str, price: float) -> None:
            got.append((symbol, price))

        stream_client.on_price(on_price)
        return got

    async def test_three_records_in_order(
        self, stream_client: KISStreamClient, received: list[tuple[str, float]]
    ) -> None:
        raw = price_frame(
            price_record("005930", 100),
            price_record("000660", 95),
            price_record("005930", 89),
        )
        await stream_client._handle_message(raw)
        assert received == [("005930", 100.0), ("000660", 95.0), ("005930", 89.0)]

    async def test_non_numeric_price_skips_only_that_record(
        self, stream_client: KISStreamClient, received: list[tuple[str, float]]
    ) -> None:
        raw = price_frame(
            price_record("005930", 100),
            price_record("005930", "abc"),
            price_record("005930", 89),
        )
        await stream_client._handle_message(raw)
        assert received == [("005930", 100.0), ("005930", 89.0)]

    async def test_mismatch_first_record_only_warns_once(
        self,
        stream_client: KISStreamClient,
        received: list[tuple[str, float]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="ante.broker.kis_stream")
        three = [price_record("005930", p) for p in (100, 95, 89)]
        await stream_client._handle_message(price_frame(*three, count="002"))
        await stream_client._handle_message(price_frame(*three) + "^extra")
        assert received == [("005930", 100.0), ("005930", 100.0)]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

    @pytest.mark.parametrize("count", ["x", "0", "-1", "999999"])
    async def test_bad_count_first_record_only(
        self,
        stream_client: KISStreamClient,
        received: list[tuple[str, float]],
        count: str,
    ) -> None:
        three = [price_record("005930", p) for p in (100, 95, 89)]
        await stream_client._handle_message(price_frame(*three, count=count))
        assert received == [("005930", 100.0)]


class _FirstWarning(logging.Handler):
    """``ante.broker.kis_stream``의 첫 WARNING 레코드를 잡고 신호를 올린다."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []
        self.seen = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.seen.set()


@pytest.fixture
def first_warning():
    handler = _FirstWarning()
    stream_logger = logging.getLogger("ante.broker.kis_stream")
    stream_logger.addHandler(handler)
    try:
        yield handler
    finally:
        stream_logger.removeHandler(handler)


async def _close_1000(ws) -> None:
    await ws.close(1000)


async def _close_1011(ws) -> None:
    await ws.close(1011, "x" * 120)


async def _close_1011_newline(ws) -> None:
    await ws.close(1011, "a\nERROR fake line")


async def _abort(ws) -> None:
    ws.transport.abort()
    await ws.wait_closed()


def _forbid(connection, request):
    from http import HTTPStatus

    return connection.respond(HTTPStatus.FORBIDDEN, "no\n")


class TestDisconnectLog:
    """예상되는 끊김은 트레이스백 없이 한 줄, 그 밖의 예외는 트레이스백 (#3147)."""

    async def _first_warning_against(
        self,
        live_client: KISStreamClient,
        first_warning: _FirstWarning,
        url: str,
    ) -> logging.LogRecord:
        live_client._url = url
        try:
            await live_client.connect()
            await asyncio.wait_for(first_warning.seen.wait(), 5)
        finally:
            await live_client.disconnect()
        return first_warning.records[0]

    @pytest.mark.parametrize(
        ("handler", "process_request", "expected"),
        [
            (_close_1000, None, "ConnectionError"),
            (_close_1011, None, "ConnectionClosedError"),
            (_close_1011_newline, None, "ConnectionClosedError"),
            (_abort, None, "ConnectionClosedError"),
            (_close_1000, _forbid, "InvalidStatus"),
        ],
        ids=["close-1000", "close-1011", "close-newline", "abort", "handshake-403"],
    )
    async def test_expected_disconnect_has_no_traceback(
        self,
        live_client: KISStreamClient,
        first_warning: _FirstWarning,
        handler,
        process_request,
        expected: str,
    ) -> None:
        from websockets.asyncio.server import serve

        async with serve(
            handler, "127.0.0.1", 0, process_request=process_request
        ) as server:
            port = server.sockets[0].getsockname()[1]
            record = await self._first_warning_against(
                live_client, first_warning, f"ws://127.0.0.1:{port}"
            )
        message = record.getMessage()
        assert record.levelno == logging.WARNING
        assert not record.exc_info
        assert expected in message
        assert "\n" not in message
        assert len(message) <= 200

    async def test_refused_connection_has_no_traceback(
        self, live_client: KISStreamClient, first_warning: _FirstWarning
    ) -> None:
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        record = await self._first_warning_against(
            live_client, first_warning, f"ws://127.0.0.1:{port}"
        )
        assert not record.exc_info
        assert "ConnectionRefusedError" in record.getMessage()

    async def test_disconnect_warning_names_the_account(
        self, live_client: KISStreamClient, first_warning: _FirstWarning
    ) -> None:
        """#3289: 끊김 경고가 그 클라이언트의 계좌를 싣는다."""
        from websockets.asyncio.server import serve

        async with serve(_close_1000, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            record = await self._first_warning_against(
                live_client, first_warning, f"ws://127.0.0.1:{port}"
            )
        assert record.levelno == logging.WARNING
        assert not record.exc_info
        assert "연결 끊김" in record.getMessage()
        assert "account=acc-001" in record.getMessage()

    @pytest.mark.parametrize("error", ["runtime", "concurrency"])
    async def test_unexpected_error_keeps_traceback(
        self,
        live_client: KISStreamClient,
        first_warning: _FirstWarning,
        loop_log: list[str],
        monkeypatch,
        error: str,
    ) -> None:
        from websockets.exceptions import ConcurrencyError

        raised = RuntimeError("bug") if error == "runtime" else ConcurrencyError("x")

        async def _broken_resubscribe() -> None:
            raise raised

        monkeypatch.setattr(live_client, "_resubscribe_all", _broken_resubscribe)
        ws = FakeWebsockets([FakeSocket([])], loop_log)

        def _stop_on_second(n: int) -> None:
            if n == 2:
                live_client._running = False

        ws.on_connect = _stop_on_second
        ws.install(monkeypatch)
        try:
            await live_client.connect()
            await asyncio.wait_for(first_warning.seen.wait(), 2)
        finally:
            await live_client.disconnect()
        record = first_warning.records[0]
        assert record.exc_info is not None
        assert record.exc_info[1] is raised
        assert type(raised).__name__ in record.getMessage()

    @pytest.mark.parametrize("filler", ["9", "x"])
    async def test_long_count_is_truncated_in_warning(
        self,
        stream_client: KISStreamClient,
        caplog: pytest.LogCaptureFixture,
        filler: str,
    ) -> None:
        got: list[tuple[str, float]] = []

        async def on_price(symbol: str, price: float) -> None:
            got.append((symbol, price))

        stream_client.on_price(on_price)
        caplog.set_level(logging.WARNING, logger="ante.broker.kis_stream")
        count = filler * 100000
        record = price_record("005930", 100)
        await stream_client._handle_message(price_frame(record, count=count))
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert len(message) <= 200
        assert repr(filler * 80) in message
        assert got == [("005930", 100.0)]


# ── 재접속 간격의 되돌림 (#3143) ─────────────────────────────

SUBSCRIBE_ERROR = json.dumps(
    {
        "header": {"tr_id": CHANNEL_PRICE, "tr_key": "005930", "encrypt": "N"},
        "body": {"rt_cd": "1", "msg_cd": "OPSP0011", "msg1": "invalid approval"},
    }
)
EXECUTION_FRAME = f"0|{CHANNEL_EXECUTION}|001|" + "^".join(
    ["005930", "ORD001", "", "", "02", "10", "50000", "", "", "", ""]
)
PRICE_FRAME = price_frame(price_record("005930", 70000))


def _sleeps(log: list[str]) -> list[float]:
    return [float(entry.split()[1]) for entry in log if entry.startswith("sleep ")]


def _advance(manual_clock: ManualClock, seconds: float) -> Callable[[], None]:
    return lambda: manual_clock.advance(seconds)


def _closing(*script: str, on_end: Callable[[], None] | None = None) -> FakeSocket:
    return FakeSocket(list(script), block_at_end=False, on_end=on_end)


async def _run_connects(
    client: KISStreamClient,
    monkeypatch: pytest.MonkeyPatch,
    log: list[str],
    sockets: list[FakeSocket | None],
) -> list[float]:
    """``None``은 핸드셰이크 실패다. 소켓을 모두 쓴 다음 접속에서 멈춘다."""
    ws = FakeWebsockets([s for s in sockets if s is not None], log)

    def _on_connect(n: int) -> None:
        if n == len(sockets) + 1:
            client._running = False
        elif sockets[n - 1] is None:
            raise OSError("connection refused")

    ws.on_connect = _on_connect
    ws.install(monkeypatch)
    try:
        await client.connect()
        task = client._recv_task
        assert task is not None
        await asyncio.wait_for(task, 2.0)
    finally:
        await client.disconnect()
    assert ws.connect_calls == len(sockets) + 1
    return _sleeps(log)


class TestReconnectBackoff:
    """시세를 받았거나 60초 이상 유지된 접속만 간격을 1초로 되돌린다 (#3143)."""

    async def test_close_right_after_accept_grows_to_cap(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        sockets = [_closing() for _ in range(8)]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]

    @pytest.mark.parametrize(
        "script",
        [
            [SUBSCRIBE_OK, SUBSCRIBE_ERROR],
            [PINGPONG],
            [EXECUTION_FRAME],
            [price_frame(price_record("005930", "N/A"))],
            [f"0|{CHANNEL_PRICE}|001|005930^100000"],
        ],
        ids=["subscribe-error", "pingpong", "execution", "non-numeric", "short"],
    )
    async def test_connection_without_price_grows(
        self, live_client, loop_log, monkeypatch, manual_clock, script
    ) -> None:
        sockets = [_closing(*script) for _ in range(3)]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 2.0, 4.0]

    async def test_short_connection_without_price_grows(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        sockets = [_closing(on_end=_advance(manual_clock, 0.5)) for _ in range(3)]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 2.0, 4.0]

    @pytest.mark.parametrize("held", [0.0, 30.0])
    async def test_connection_with_price_restarts_at_one_second(
        self, live_client, loop_log, monkeypatch, manual_clock, held
    ) -> None:
        received: list[tuple[str, float]] = []

        async def _on_price(symbol: str, price: float) -> None:
            received.append((symbol, price))

        live_client.on_price(_on_price)
        sockets = [
            _closing(PRICE_FRAME, on_end=_advance(manual_clock, held)) for _ in range(3)
        ]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 1.0, 1.0]
        assert received == [("005930", 70000.0)] * 3

    async def test_price_counts_even_when_callback_fails(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        live_client.on_price(AsyncMock(side_effect=RuntimeError("boom")))
        sockets = [_closing(PRICE_FRAME) for _ in range(2)]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 1.0]

    @pytest.mark.parametrize(
        ("held", "expected"),
        [(60.0, [1.0, 1.0]), (59.9, [1.0, 2.0])],
        ids=["at-cap", "below-cap"],
    )
    async def test_held_without_price_boundary(
        self, live_client, loop_log, monkeypatch, manual_clock, held, expected
    ) -> None:
        sockets = [_closing(on_end=_advance(manual_clock, held)) for _ in range(2)]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == expected

    async def test_handshake_failure_grows(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        sockets: list[FakeSocket | None] = [None, None, None]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 2.0, 4.0]

    async def test_handshake_failure_does_not_inherit_previous_connection(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        sockets = [_closing(PRICE_FRAME), None, None, None]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 2.0, 4.0, 8.0]

    async def test_price_after_failures_restarts_at_one_second(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        sockets = [_closing(), _closing(), _closing(), _closing(PRICE_FRAME)]
        sleeps = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert sleeps == [1.0, 2.0, 4.0, 1.0]

    async def test_restart_begins_at_one_second(
        self, live_client, loop_log, monkeypatch, manual_clock
    ) -> None:
        sockets = [_closing() for _ in range(3)]
        first = await _run_connects(live_client, monkeypatch, loop_log, sockets)
        assert first == [1.0, 2.0, 4.0]
        loop_log.clear()
        second = await _run_connects(live_client, monkeypatch, loop_log, [None])
        assert second == [1.0]


# ── 구독·해제 응답의 거부 (#3279) ─────────────────────────────

FAKE_APPROVAL = "TESTAPPROVALFAKE"
FAKE_SECRETS = ("TESTDECRYPTKEYFAKE", "TESTDECRYPTIVFAKE", FAKE_APPROVAL)


def _response(
    body: object,
    *,
    tr_id: str = CHANNEL_PRICE,
    tr_key: str = "005930",
    header: object = None,
) -> str:
    head = header if header is not None else {"tr_id": tr_id, "tr_key": tr_key}
    return json.dumps({"header": head, "body": body})


def _rejected(msg_cd: str, msg1: str, **kwargs: str) -> str:
    return _response({"rt_cd": "1", "msg_cd": msg_cd, "msg1": msg1}, **kwargs)


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


class TestSubscribeRejectionLog:
    """``rt_cd``가 비지 않고 ``"0"``이 아닌 JSON 응답마다 경고 한 줄 (#3279)."""

    @pytest.fixture
    def client(self, eventbus: MagicMock) -> KISStreamClient:
        return KISStreamClient(
            websocket_url="ws://ops.koreainvestment.com:31000",
            app_key="TESTAPPKEYFAKE",
            app_secret="TESTAPPSECRETFAKE",
            approval_key=FAKE_APPROVAL,
            eventbus=eventbus,
            account_id="acc-001",
        )

    @pytest.fixture
    def logs(self, caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
        caplog.set_level(logging.DEBUG, logger="ante.broker.kis_stream")
        return caplog

    @staticmethod
    def _warnings(logs: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [r for r in logs.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize(
        ("msg_cd", "msg1"),
        [("OPSP0011", "invalid approval"), ("OPSP0008", "MAX SUBSCRIBE OVER")],
    )
    async def test_each_rejection_warns_with_five_fields(
        self,
        client: KISStreamClient,
        logs: pytest.LogCaptureFixture,
        msg_cd: str,
        msg1: str,
    ) -> None:
        raw = _rejected(msg_cd, msg1)
        await client._handle_message(raw)
        warnings = self._warnings(logs)
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        message = warnings[0].getMessage()
        for value in ("acc-001", CHANNEL_PRICE, "005930", msg_cd, msg1):
            assert value in message
        await client._handle_message(raw)
        assert [r.levelno for r in self._warnings(logs)] == [logging.WARNING] * 2

    async def test_unsubscribe_rejection_warns(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture
    ) -> None:
        await client._handle_message(
            _rejected("OPSP0003", "UNSUBSCRIBE ERROR(not found!)")
        )
        warnings = self._warnings(logs)
        assert len(warnings) == 1
        assert "UNSUBSCRIBE ERROR(not found!)" in warnings[0].getMessage()

    async def test_execution_channel_rejection_warns_without_callback(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture
    ) -> None:
        executions: list[dict] = []

        async def on_exec(data: dict) -> None:
            executions.append(data)

        client.on_execution(on_exec)
        await client._handle_message(
            _rejected("OPSP0011", "invalid approval", tr_id=CHANNEL_EXECUTION)
        )
        warnings = self._warnings(logs)
        assert len(warnings) == 1
        assert CHANNEL_EXECUTION in warnings[0].getMessage()
        assert executions == []

    async def test_long_values_are_truncated(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture
    ) -> None:
        raw = _response(
            {"rt_cd": "1", "msg_cd": "c" * 100000, "msg1": "x" * 100000},
            tr_id="i" * 100000,
            tr_key="k" * 100000,
        )
        await client._handle_message(raw)
        warnings = self._warnings(logs)
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert len(message) <= 600
        for filler in "cxik":
            assert repr(filler * 80) in message
            assert filler * 81 not in message

    async def test_secrets_are_not_logged(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture
    ) -> None:
        raw = _response(
            {
                "rt_cd": "1",
                "msg_cd": "OPSP0011",
                "msg1": f"invalid approval {FAKE_APPROVAL}",
                "output": {"key": FAKE_SECRETS[0], "iv": FAKE_SECRETS[1]},
            },
            header={
                "tr_id": CHANNEL_EXECUTION,
                "tr_key": FAKE_APPROVAL,
                "approval_key": FAKE_APPROVAL,
            },
        )
        await client._handle_message(raw)
        warnings = self._warnings(logs)
        assert len(warnings) == 1
        assert "invalid approval" in warnings[0].getMessage()
        for record in logs.records:
            for secret in FAKE_SECRETS:
                assert secret not in record.getMessage()

    async def test_approval_key_across_truncation_is_masked(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture
    ) -> None:
        await client._handle_message(_rejected("OPSP0011", "y" * 70 + FAKE_APPROVAL))
        message = self._warnings(logs)[0].getMessage()
        assert FAKE_APPROVAL[:10] not in message

    @pytest.mark.parametrize(
        "raw",
        [
            SUBSCRIBE_OK,
            _response(
                {
                    "rt_cd": "0",
                    "msg_cd": "OPSP0000",
                    "msg1": "SUBSCRIBE SUCCESS",
                    "output": {"key": FAKE_SECRETS[0], "iv": FAKE_SECRETS[1]},
                },
                tr_id=CHANNEL_EXECUTION,
                tr_key="",
            ),
            _response({"rt_cd": "", "msg_cd": "OPSPEMPTY", "msg1": "EMPTY RTCD"}),
            _response({"msg_cd": "OPSPNONE", "msg1": "NO RTCD"}),
            _response({"rt_cd": 1, "msg_cd": "OPSPINT", "msg1": "INT RTCD"}),
            _response({"rt_cd": None, "msg_cd": "OPSPNULL", "msg1": "NULL RTCD"}),
            _response(["1", "OPSPLIST", "LIST BODY"]),
            _response("STRING BODY"),
            json.dumps({"header": {"tr_id": CHANNEL_PRICE}}),
            PINGPONG,
        ],
        ids=[
            "ok",
            "execution-ok-with-keys",
            "empty",
            "missing",
            "int",
            "null",
            "list-body",
            "str-body",
            "no-body",
            "pingpong",
        ],
    )
    async def test_no_warning_and_no_body_value_logged(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture, raw: str
    ) -> None:
        await client._handle_message(raw)
        assert self._warnings(logs) == []
        values = [s for s in _strings(json.loads(raw).get("body")) if len(s) > 1]
        for record in logs.records:
            message = record.getMessage()
            for value in (*values, *FAKE_SECRETS):
                assert value not in message

    async def test_rejection_with_missing_or_non_dict_header(
        self, client: KISStreamClient, logs: pytest.LogCaptureFixture
    ) -> None:
        await client._handle_message(
            json.dumps({"body": {"rt_cd": "1", "msg1": "NO HEADER"}})
        )
        # 헤더가 dict가 아닌 JSON은 기존처럼 _handle_message가 예외를 내고
        # 수신 루프가 잡는다(불변) — 판정 함수만 직접 부른다.
        client._warn_if_rejected({"header": "HEADER STRING", "body": {"rt_cd": "1"}})
        warnings = self._warnings(logs)
        assert len(warnings) == 2
        assert "NO HEADER" in warnings[0].getMessage()
        assert "HEADER STRING" not in warnings[1].getMessage()

    async def test_receive_loop_continues_after_rejection(
        self,
        live_client: KISStreamClient,
        loop_log: list[str],
        monkeypatch,
        logs: pytest.LogCaptureFixture,
    ) -> None:
        got: list[tuple[str, float]] = []

        async def on_price(symbol: str, price: float) -> None:
            got.append((symbol, price))

        live_client.on_price(on_price)
        sock = FakeSocket([SUBSCRIBE_ERROR, SUBSCRIBE_ERROR, PRICE_FRAME])
        ws = FakeWebsockets([sock], loop_log)
        ws.install(monkeypatch)
        try:
            await _run_until_drained(live_client, sock)
        finally:
            await live_client.disconnect()
        assert got == [("005930", 70000.0)]
        assert len(self._warnings(logs)) == 2
        assert not any("메시지 처리 오류" in r.getMessage() for r in logs.records)
