"""Broker Adapter 모듈 단위 테스트."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.account.errors import InvalidAccountIdError
from ante.backtest import executor as backtest_executor
from ante.broker import (
    APIError,
    AuthenticationError,
    BrokerAdapter,
    BrokerError,
    KISAdapter,
    OrderNotFoundError,
    OrderRegistry,
    RateLimitError,
)
from ante.broker.base import ORDER_SIDES
from ante.core import Database
from ante.rule import engine as rule_engine

# ── 주문 side 집합 (#3056) ─────────────────────────


def test_order_sides_match_rule_engine_and_backtest() -> None:
    """브로커·규칙 엔진·백테스트의 허용 side 집합이 같다."""
    assert ORDER_SIDES == frozenset({"buy", "sell"})
    assert set(ORDER_SIDES) == set(rule_engine._VALID_ORDER_SIDES)
    assert set(ORDER_SIDES) == set(backtest_executor._ALLOWED_SIDES)


# ── 예외 계층 ──────────────────────────────────────


class TestExceptions:
    def test_hierarchy(self):
        """예외 계층 구조."""
        assert issubclass(AuthenticationError, BrokerError)
        assert issubclass(APIError, BrokerError)
        assert issubclass(OrderNotFoundError, BrokerError)
        assert issubclass(RateLimitError, BrokerError)

    def test_api_error_fields(self):
        """APIError 필드."""
        e = APIError("test", status_code=400, error_code="ERR001")
        assert str(e) == "test"
        assert e.status_code == 400
        assert e.error_code == "ERR001"


# ── BrokerAdapter ABC ──────────────────────────────


class TestBrokerAdapterABC:
    def test_cannot_instantiate(self):
        """ABC 직접 인스턴스화 불가."""
        with pytest.raises(TypeError):
            BrokerAdapter({})  # type: ignore[abstract]

    def test_normalize_symbol(self):
        """종목코드 표준화."""

        class DummyBroker(BrokerAdapter):
            purchasable_probe_symbol = "005930"

            async def connect(self) -> None: ...
            async def disconnect(self) -> None: ...
            async def get_account_balance(self) -> dict[str, float]: ...
            async def get_positions(self) -> list[dict[str, Any]]: ...
            async def get_current_price(self, symbol: str) -> float: ...
            async def get_buyable(
                self,
                symbol: str,
                price: float | None = None,
                order_type: str = "market",
            ) -> dict[str, float]: ...
            async def place_order(
                self,
                symbol: str,
                side: str,
                quantity: float,
                order_type: str = "market",
                price: float | None = None,
                stop_price: float | None = None,
            ) -> str: ...
            async def cancel_order(self, order_id: str) -> bool: ...
            async def modify_order(
                self,
                order_id: str,
                *,
                quantity: float | None = None,
                price: float | None = None,
                order_type: str = "limit",
            ) -> bool: ...
            async def get_order_status(self, order_id: str) -> dict[str, Any]: ...
            async def get_pending_orders(self) -> list[dict[str, Any]]: ...
            async def get_account_positions(self) -> list[dict[str, Any]]: ...
            async def get_order_history(
                self, from_date: str | None = None, to_date: str | None = None
            ) -> list[dict[str, Any]]: ...
            async def get_instruments(
                self, exchange: str = "KRX"
            ) -> list[dict[str, Any]]: ...
            def get_commission_info(self) -> Any: ...

        broker = DummyBroker({})
        assert broker.normalize_symbol("5930") == "005930"
        assert broker.normalize_symbol("005930") == "005930"
        assert broker.normalize_symbol("AAPL") == "AAPL"

    def test_config_stored(self):
        """config 저장."""

        class MinBroker(BrokerAdapter):
            purchasable_probe_symbol = "005930"

            async def connect(self) -> None: ...
            async def disconnect(self) -> None: ...
            async def get_account_balance(self) -> dict[str, float]: ...
            async def get_positions(self) -> list[dict[str, Any]]: ...
            async def get_current_price(self, symbol: str) -> float: ...
            async def get_buyable(
                self,
                symbol: str,
                price: float | None = None,
                order_type: str = "market",
            ) -> dict[str, float]: ...
            async def place_order(
                self,
                symbol: str,
                side: str,
                quantity: float,
                order_type: str = "market",
                price: float | None = None,
                stop_price: float | None = None,
            ) -> str: ...
            async def cancel_order(self, order_id: str) -> bool: ...
            async def modify_order(
                self,
                order_id: str,
                *,
                quantity: float | None = None,
                price: float | None = None,
                order_type: str = "limit",
            ) -> bool: ...
            async def get_order_status(self, order_id: str) -> dict[str, Any]: ...
            async def get_pending_orders(self) -> list[dict[str, Any]]: ...
            async def get_account_positions(self) -> list[dict[str, Any]]: ...
            async def get_order_history(
                self, from_date: str | None = None, to_date: str | None = None
            ) -> list[dict[str, Any]]: ...
            async def get_instruments(
                self, exchange: str = "KRX"
            ) -> list[dict[str, Any]]: ...
            def get_commission_info(self) -> Any: ...

        cfg = {"key": "value"}
        broker = MinBroker(cfg)
        assert broker.config == cfg
        assert broker.is_connected is False


# ── KISAdapter ─────────────────────────────────────


KIS_CONFIG = {
    "app_key": "test_key",
    "app_secret": "test_secret",
    "account_no": "1234567801",
    "is_paper": True,
}


class TestKISAdapterInit:
    def test_paper_mode(self):
        """모의투자 모드 초기화."""
        adapter = KISAdapter(KIS_CONFIG)
        assert adapter.is_paper is True
        assert "openapivts" in adapter.base_url
        assert adapter._rate_limit_per_window == 1
        assert adapter.is_connected is False

    def test_live_mode(self):
        """실전투자 모드 초기화."""
        config = {**KIS_CONFIG, "is_paper": False}
        adapter = KISAdapter(config)
        assert adapter.is_paper is False
        assert "openapi.koreainvestment" in adapter.base_url
        assert adapter._rate_limit_per_window == 3


class TestKISAdapterMapping:
    def test_map_order_type(self):
        """주문 유형 매핑."""
        adapter = KISAdapter(KIS_CONFIG)
        assert adapter._map_order_type("market") == "01"
        assert adapter._map_order_type("limit") == "00"
        with pytest.raises(BrokerError):
            adapter._map_order_type("unknown")

    def test_map_order_status(self):
        """주문 상태 코드 매핑."""
        adapter = KISAdapter(KIS_CONFIG)
        assert adapter._map_order_status("10") == "pending"
        assert adapter._map_order_status("30") == "filled"
        assert adapter._map_order_status("40") == "cancelled"
        assert adapter._map_order_status("99") == "unknown"

    def test_build_order_data_market(self):
        """시장가 주문 데이터 구성."""
        adapter = KISAdapter(KIS_CONFIG)
        data = adapter._build_order_data("005930", "buy", 10.0, "market", None)
        assert data["PDNO"] == "005930"
        assert data["ORD_DVSN"] == "01"
        assert data["ORD_QTY"] == "10"
        assert data["ORD_UNPR"] == "0"

    def test_build_order_data_limit(self):
        """지정가 주문 데이터 구성."""
        adapter = KISAdapter(KIS_CONFIG)
        data = adapter._build_order_data("005930", "buy", 5.0, "limit", 70000.0)
        assert data["ORD_DVSN"] == "00"
        assert data["ORD_UNPR"] == "70000"

    async def test_stop_order_raises(self):
        """없는 유형인 stop은 BrokerError."""
        adapter = KISAdapter(KIS_CONFIG)
        with pytest.raises(BrokerError, match="stop"):
            await adapter.place_order("005930", "buy", 10, order_type="stop")

    def test_normalize_symbol(self):
        """종목코드 표준화."""
        adapter = KISAdapter(KIS_CONFIG)
        assert adapter.normalize_symbol("5930") == "005930"
        assert adapter.normalize_symbol("005930") == "005930"

    def test_balance_params(self):
        """잔고 조회 파라미터."""
        adapter = KISAdapter(KIS_CONFIG)
        params = adapter._balance_params()
        assert params["CANO"] == "12345678"
        assert params["ACNT_PRDT_CD"] == "01"


class TestKISAdapterAPI:
    """KIS API 호출 테스트 (aiohttp mock)."""

    @pytest.fixture
    def adapter(self):
        a = KISAdapter(KIS_CONFIG)
        a.access_token = "test_token"
        a.token_expires_at = datetime.now(UTC) + timedelta(hours=23)
        a.is_connected = True
        return a

    def _mock_response(self, json_data: dict, status: int = 200) -> AsyncMock:
        """Mock aiohttp response."""
        resp = AsyncMock()
        resp.status = status
        resp.json = AsyncMock(return_value=json_data)
        resp.text = AsyncMock(return_value="error text")
        # 연속조회 헤더 tr_cont (#2126): 단일 페이지로 끝나도록 "D" 고정.
        # 실제 dict 로 지정해 AsyncMock 자동 속성(미await coroutine) 경고를 막는다.
        resp.headers = {"tr_cont": "D"}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)
        return resp

    async def test_get_account_balance(self, adapter):
        """계좌 잔고 조회.

        #2384: psbl_sbst_amt(예수금 대용가능금액)는 substitute_amount 키로
        보존하고, purchasable_amount(주문가능액) 키는 반환 dict에서 제거된다.
        """
        mock_resp = self._mock_response(
            {
                "rt_cd": "0",
                "output2": [
                    {
                        "dnca_tot_amt": "5000000",
                        "tot_evlu_amt": "10000000",
                        "pchs_amt_smtl_amt": "4500000",
                        "evlu_amt_smtl_amt": "5500000",
                        "evlu_pfls_smtl_amt": "1000000",
                        "psbl_sbst_amt": "123000",
                    }
                ],
            }
        )
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        balance = await adapter.get_account_balance()
        assert balance["cash"] == 5_000_000.0
        assert balance["total_assets"] == 10_000_000.0
        # psbl_sbst_amt → substitute_amount (#2384)
        assert balance["substitute_amount"] == 123_000.0
        # purchasable_amount(주문가능액) 키는 제거 — get_buyable이 SSOT (#2384)
        assert "purchasable_amount" not in balance

    async def test_get_positions(self, adapter):
        """포지션 조회."""
        mock_resp = self._mock_response(
            {
                "rt_cd": "0",
                "output1": [
                    {
                        "pdno": "005930",
                        "prdt_name": "삼성전자",
                        "hldg_qty": "100",
                        "pchs_avg_pric": "70000",
                        "prpr": "75000",
                        "evlu_amt": "7500000",
                        "evlu_pfls_amt": "500000",
                        "evlu_erng_rt": "7.14",
                    },
                    {
                        "pdno": "000660",
                        "prdt_name": "SK하이닉스",
                        "hldg_qty": "0",
                        "pchs_avg_pric": "0",
                        "prpr": "0",
                        "evlu_amt": "0",
                        "evlu_pfls_amt": "0",
                        "evlu_erng_rt": "0",
                    },
                ],
                "output2": [],
            }
        )
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        positions = await adapter.get_positions()
        assert len(positions) == 1
        assert positions[0]["symbol"] == "005930"
        assert positions[0]["quantity"] == 100.0

    # ── get_buyable (inquire-psbl-order, #2384) ──────────────

    _PSBL_ORDER_OUTPUT = {
        "nrcvb_buy_amt": "9998235",
        "max_buy_amt": "9998235",
        "ord_psbl_cash": "10000000",
        "nrcvb_buy_qty": "59",
        "max_buy_qty": "59",
    }

    async def test_get_buyable_mapping(self, adapter):
        """inquire-psbl-order 5필드 → get_buyable 반환 dict 매핑 (#2384)."""
        mock_resp = self._mock_response(
            {"rt_cd": "0", "output": dict(self._PSBL_ORDER_OUTPUT)}
        )
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        # 지정가(price 명시)는 get_current_price를 호출하지 않는다.
        result = await adapter.get_buyable("069500", price=170000.0, order_type="limit")
        assert result == {
            "order_buyable_amount": 9_998_235.0,  # ← nrcvb_buy_amt (SSOT)
            "max_buyable_amount": 9_998_235.0,  # ← max_buy_amt
            "order_cash": 10_000_000.0,  # ← ord_psbl_cash
            "order_buyable_qty": 59.0,  # ← nrcvb_buy_qty
            "max_buyable_qty": 59.0,  # ← max_buy_qty
        }

    async def test_get_buyable_paper_live_tr_id(self, adapter):
        """모의/실전 tr_id 분기 (VTTC8908R / TTTC8908R) (#2384)."""
        captured: dict[str, Any] = {}

        async def fake_request(method, url, tr_id, **kwargs):
            captured["tr_id"] = tr_id
            captured["params"] = kwargs.get("params")
            return {"rt_cd": "0", "output": dict(self._PSBL_ORDER_OUTPUT)}

        # 모의 (is_paper=True 기본)
        adapter._request = fake_request  # type: ignore[method-assign]
        await adapter.get_buyable("005930", price=70000.0)
        assert captured["tr_id"] == "VTTC8908R"

        # 실전
        live = KISAdapter({**KIS_CONFIG, "is_paper": False})
        live._request = fake_request  # type: ignore[method-assign]
        await live.get_buyable("005930", price=70000.0)
        assert captured["tr_id"] == "TTTC8908R"

    async def test_get_buyable_market_uses_current_price(self, adapter):
        """시장가 probe: ORD_DVSN='01' + ORD_UNPR=현재가(get_current_price) (#2384)."""
        captured: dict[str, Any] = {}

        async def fake_request(method, url, tr_id, **kwargs):
            if "inquire-price" in url:
                return {"rt_cd": "0", "output": {"stck_prpr": "55000"}}
            captured["params"] = kwargs.get("params")
            return {"rt_cd": "0", "output": dict(self._PSBL_ORDER_OUTPUT)}

        adapter._request = fake_request  # type: ignore[method-assign]
        # price=None → 시장가, get_current_price로 ORD_UNPR 보충.
        await adapter.get_buyable("005930", price=None, order_type="market")
        params = captured["params"]
        assert params["ORD_DVSN"] == "01"  # 시장가 — KIS 공식 샘플 확정
        assert params["ORD_UNPR"] == "55000"  # 현재가 → 실가('0' 아님)
        assert params["PDNO"] == "005930"
        assert params["CMA_EVLU_AMT_ICLD_YN"] == "N"
        assert params["OVRS_ICLD_YN"] == "N"
        assert params["CANO"] == "12345678"
        assert params["ACNT_PRDT_CD"] == "01"

    async def test_get_buyable_fallback_on_missing(self, adapter):
        """nrcvb_buy_amt missing → ord_psbl_cash 폴백 (#2384 G6)."""

        async def fake_request(method, url, tr_id, **kwargs):
            return {
                "rt_cd": "0",
                "output": {"max_buy_amt": "5000000", "ord_psbl_cash": "7000000"},
            }

        adapter._request = fake_request  # type: ignore[method-assign]
        result = await adapter.get_buyable("005930", price=70000.0)
        # nrcvb_buy_amt 부재 → ord_psbl_cash로 폴백
        assert result["order_buyable_amount"] == 7_000_000.0

    @pytest.mark.parametrize("raw", ["", "N/A", None])
    async def test_get_buyable_fallback_on_unparseable(self, adapter, raw):
        """nrcvb_buy_amt 가 있어도 숫자로 읽히지 않으면 ord_psbl_cash 로 폴백한다."""

        async def fake_request(method, url, tr_id, **kwargs):
            return {
                "rt_cd": "0",
                "output": {"nrcvb_buy_amt": raw, "ord_psbl_cash": "7000000"},
            }

        adapter._request = fake_request  # type: ignore[method-assign]
        result = await adapter.get_buyable("005930", price=70000.0)
        assert result["order_buyable_amount"] == 7_000_000.0

    async def test_get_buyable_value_zero_no_fallback(self, adapter):
        """nrcvb_buy_amt==0 은 정상값 — 폴백하지 않는다 (#2384 G6)."""

        async def fake_request(method, url, tr_id, **kwargs):
            return {
                "rt_cd": "0",
                "output": {"nrcvb_buy_amt": "0", "ord_psbl_cash": "7000000"},
            }

        adapter._request = fake_request  # type: ignore[method-assign]
        result = await adapter.get_buyable("005930", price=70000.0)
        # 0은 정상값이므로 ord_psbl_cash로 폴백 금지 → 0.0 그대로
        assert result["order_buyable_amount"] == 0.0

    async def test_place_order(self, adapter):
        """주문 접수."""
        mock_resp = self._mock_response(
            {"rt_cd": "0", "output": {"ODNO": "0001234567"}}
        )
        session = MagicMock()
        session.post = MagicMock(return_value=mock_resp)
        adapter._session = session

        order_id = await adapter.place_order("005930", "buy", 10.0)
        assert order_id == "0001234567"

    async def test_place_order_stop_raises(self, adapter):
        """없는 유형인 stop은 BrokerError."""
        with pytest.raises(BrokerError, match="stop"):
            await adapter.place_order("005930", "buy", 10, order_type="stop")

    async def test_cancel_order(self, adapter):
        """주문 취소."""
        mock_resp = self._mock_response({"rt_cd": "0"})
        session = MagicMock()
        session.post = MagicMock(return_value=mock_resp)
        adapter._session = session

        result = await adapter.cancel_order("0001234567")
        assert result is True

    async def test_get_order_status(self, adapter):
        """주문 상태 조회."""
        mock_resp = self._mock_response(
            {
                "rt_cd": "0",
                "output": [
                    {
                        "odno": "0001234567",
                        "pdno": "005930",
                        "sll_buy_dvsn_cd": "02",
                        "ord_qty": "10",
                        "tot_ccld_qty": "10",
                        "rmn_qty": "0",
                        "ord_stat_cd": "30",
                        "ord_unpr": "70000",
                        "avg_prvs": "70000",
                    }
                ],
            }
        )
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        status = await adapter.get_order_status("0001234567")
        assert status["order_id"] == "0001234567"
        assert status["side"] == "buy"
        assert status["status"] == "filled"
        assert status["filled_quantity"] == 10.0

    async def test_get_order_status_not_found(self, adapter):
        """존재하지 않는 주문 조회 시 OrderNotFoundError."""
        mock_resp = self._mock_response({"rt_cd": "0", "output": []})
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        with pytest.raises(OrderNotFoundError):
            await adapter.get_order_status("nonexistent")

    async def test_api_error_handling(self, adapter):
        """API 에러 응답 처리."""
        mock_resp = self._mock_response({"rt_cd": "1", "msg1": "잘못된 요청"})
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        with pytest.raises(APIError, match="잘못된 요청"):
            await adapter.get_account_balance()

    async def test_http_error_handling(self, adapter):
        """HTTP 에러 응답 처리."""
        mock_resp = self._mock_response({}, status=500)
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        with pytest.raises(APIError, match="HTTP 500"):
            await adapter.get_account_balance()

    async def test_get_pending_orders(self, adapter):
        """미체결 주문 목록 조회."""
        mock_resp = self._mock_response(
            {
                "rt_cd": "0",
                "output": [
                    {
                        "odno": "001",
                        "pdno": "005930",
                        "sll_buy_dvsn_cd": "02",
                        "ord_qty": "10",
                        "tot_ccld_qty": "0",
                        "rmn_qty": "10",
                        "ord_stat_cd": "10",
                    }
                ],
            }
        )
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        orders = await adapter.get_pending_orders()
        assert len(orders) == 1
        assert orders[0]["status"] == "pending"

    async def test_get_account_positions_for_reconcile(self, adapter):
        """대사용 포지션 조회."""
        mock_resp = self._mock_response(
            {
                "rt_cd": "0",
                "output1": [
                    {
                        "pdno": "005930",
                        "prdt_name": "삼성전자",
                        "hldg_qty": "50",
                        "pchs_avg_pric": "65000",
                        "prpr": "70000",
                        "evlu_amt": "3500000",
                        "evlu_pfls_amt": "250000",
                        "evlu_erng_rt": "7.69",
                    }
                ],
                "output2": [],
            }
        )
        session = MagicMock()
        session.get = MagicMock(return_value=mock_resp)
        adapter._session = session

        positions = await adapter.get_account_positions()
        assert len(positions) == 1
        assert positions[0]["symbol"] == "005930"
        assert positions[0]["quantity"] == 50.0
        assert "name" not in positions[0]


# ── OrderRegistry ──────────────────────────────────


class TestOrderRegistry:
    @pytest.fixture
    async def db(self, tmp_path):
        database = Database(str(tmp_path / "test.db"))
        await database.connect()
        yield database
        await database.close()

    @pytest.fixture
    async def registry(self, db):
        r = OrderRegistry(db)
        await r.initialize()
        return r

    async def test_register_and_get(self, registry):
        """주문 등록 및 조회."""
        await registry.register("ord1", "acc-test", "bot1", "005930")
        bot_id = await registry.get_bot_id("ord1", "acc-test")
        assert bot_id == "bot1"

    async def test_get_nonexistent(self, registry):
        """존재하지 않는 주문 조회."""
        bot_id = await registry.get_bot_id("nonexistent", "acc-test")
        assert bot_id is None

    async def test_register_upsert(self, registry):
        """중복 등록 시 업데이트."""
        await registry.register("ord1", "acc-test", "bot1", "005930")
        await registry.register("ord1", "acc-test", "bot2", "005930")
        bot_id = await registry.get_bot_id("ord1", "acc-test")
        assert bot_id == "bot2"

    async def test_get_orders_by_bot(self, registry):
        """봇별 주문 조회."""
        await registry.register("ord1", "acc-test", "bot1", "005930")
        await registry.register("ord2", "acc-test", "bot1", "000660")
        await registry.register("ord3", "acc-test", "bot2", "005930")

        orders = await registry.get_orders_by_bot("acc-test", "bot1")
        assert len(orders) == 2
        assert {order["account_id"] for order in orders} == {"acc-test"}

    async def test_get_orders_by_bot_filters_account(self, registry):
        """동일 bot_id라도 account_id별 주문만 조회한다."""
        await registry.register("ord1", "acc-a", "bot1", "005930")
        await registry.register("ord2", "acc-b", "bot1", "000660")

        orders = await registry.get_orders_by_bot("acc-a", "bot1")
        assert [order["order_id"] for order in orders] == ["ord1"]

    async def test_register_rejects_invalid_account_id(self, registry):
        """fallback account_id는 저장하지 않는다."""
        with pytest.raises(InvalidAccountIdError, match="account_id"):
            await registry.register("ord1", "default", "bot1", "005930")

    async def test_remove(self, registry):
        """매핑 삭제."""
        await registry.register("ord1", "acc-test", "bot1", "005930")
        await registry.remove("ord1", "acc-test")
        bot_id = await registry.get_bot_id("ord1", "acc-test")
        assert bot_id is None

    async def test_remove_nonexistent(self, registry):
        """존재하지 않는 주문 삭제 (무시)."""
        await registry.remove("nonexistent", "acc-test")  # should not raise


# ── KISAdapter.connect() 인증 실패 시 session 정리 (#2368) ──────────


class TestKISAdapterConnectCleanup:
    """connect() 인증 실패/취소 시 aiohttp session 누수 방지 (#2368).

    근본 원인: connect()가 ClientSession 생성 후 _authenticate() raise 시
    session을 닫지 않고 전파 → stderr에 aiohttp Unclosed 경고 잔존.
    """

    @staticmethod
    def _patch_client_session(monkeypatch) -> MagicMock:
        """aiohttp.ClientSession() 생성을 추적 가능한 mock session으로 치환.

        connect() 내부 `import aiohttp` → `aiohttp.ClientSession()` 경로를
        가로채, 생성된 session 인스턴스의 close 호출/잔존 여부를 검증한다.
        """
        import aiohttp

        session = MagicMock(name="ClientSession")
        session.close = AsyncMock()
        monkeypatch.setattr(aiohttp, "ClientSession", MagicMock(return_value=session))
        return session

    async def test_connect_auth_failure_closes_session(self, monkeypatch):
        """인증 HTTP 403(EGW00133) 실패 시 session close + _session None + 미연결."""
        adapter = KISAdapter(KIS_CONFIG)
        session = self._patch_client_session(monkeypatch)

        # _authenticate 가 HTTP 403(EGW00133 형태 body)로 AuthenticationError raise.
        async def _fail() -> None:
            raise AuthenticationError(
                '인증 실패 (HTTP 403): {"error_code":"EGW00133",'
                '"error_description":"접근토큰 발급 잠시 후 다시 시도하세요"}'
            )

        monkeypatch.setattr(adapter, "_authenticate", _fail)

        with pytest.raises(AuthenticationError, match="EGW00133"):
            await adapter.connect()

        # (b) 생성됐던 session 이 닫히고 _session 이 비워졌다.
        session.close.assert_awaited_once()
        assert adapter._session is None
        # (c) 인증 성공 전이므로 미연결 상태 유지.
        assert adapter.is_connected is False

    async def test_connect_cancellation_closes_session(self, monkeypatch):
        """인증 대기 중 CancelledError → session 정리 + CancelledError 재전파."""
        adapter = KISAdapter(KIS_CONFIG)
        session = self._patch_client_session(monkeypatch)

        async def _cancel() -> None:
            raise asyncio.CancelledError()

        monkeypatch.setattr(adapter, "_authenticate", _cancel)

        with pytest.raises(asyncio.CancelledError):
            await adapter.connect()

        session.close.assert_awaited_once()
        assert adapter._session is None
        assert adapter.is_connected is False

    async def test_connect_close_failure_preserves_original_error(self, monkeypatch):
        """cleanup close() 실패는 swallow하고 원본 인증 예외를 보존한다."""
        adapter = KISAdapter(KIS_CONFIG)
        session = self._patch_client_session(monkeypatch)
        session.close = AsyncMock(side_effect=RuntimeError("close boom"))

        async def _fail() -> None:
            raise AuthenticationError("인증 실패 (HTTP 403): EGW00133")

        monkeypatch.setattr(adapter, "_authenticate", _fail)

        # close 실패가 원본 예외를 가리지 않는다.
        with pytest.raises(AuthenticationError, match="EGW00133"):
            await adapter.connect()

        session.close.assert_awaited_once()
        assert adapter._session is None
        assert adapter.is_connected is False

    async def test_connect_success_keeps_session(self, monkeypatch):
        """정상 connect → session 유지·is_connected True, 이후 disconnect 정상."""
        adapter = KISAdapter(KIS_CONFIG)
        session = self._patch_client_session(monkeypatch)

        async def _ok() -> None:
            adapter.access_token = "test_token"

        monkeypatch.setattr(adapter, "_authenticate", _ok)

        await adapter.connect()

        assert adapter._session is session
        assert adapter.is_connected is True
        session.close.assert_not_called()

        await adapter.disconnect()
        session.close.assert_awaited_once()
        assert adapter._session is None
        assert adapter.is_connected is False

    async def test_connect_idempotent_keeps_existing_session(self, monkeypatch):
        """이미 연결된 adapter 에 connect 재호출 → 기존 session 유지·새 session 미생성.

        회귀 방지 (#2372): connect() 가 호출마다 새 ClientSession 을 생성하면,
        get_broker 직후 호출자(CLI _get_broker·runtime startup)가 connect 를
        재호출할 때 기존 session 이 교체되며 누수된다. 연결 상태면 no-op 으로
        멱등하게 동작해야 한다.
        """
        adapter = KISAdapter(KIS_CONFIG)

        async def _ok() -> None:
            adapter.access_token = "test_token"

        monkeypatch.setattr(adapter, "_authenticate", _ok)

        # ClientSession 생성 횟수 추적.
        import aiohttp

        created_sessions: list[MagicMock] = []

        def _make_session(*args, **kwargs):  # noqa: ANN002, ANN003
            s = MagicMock(name=f"ClientSession-{len(created_sessions)}")
            s.close = AsyncMock()
            created_sessions.append(s)
            return s

        monkeypatch.setattr(aiohttp, "ClientSession", _make_session)

        # 1) 첫 connect: session 1개 생성·연결 성공.
        await adapter.connect()
        first_session = adapter._session
        assert first_session is created_sessions[0]
        assert adapter.is_connected is True
        assert len(created_sessions) == 1

        # 2) 재호출(멱등): 새 session 미생성, 기존 session 그대로 유지.
        await adapter.connect()
        assert adapter._session is first_session
        assert len(created_sessions) == 1
        first_session.close.assert_not_called()
