"""StrategyContextFactory -- 계좌 거래모드별 StrategyContext 자동 조립."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ante.account.models import TradingMode
from ante.account.presets import UNKNOWN_MARKET
from ante.bot.config import BotConfig
from ante.bot.providers.live import LivePortfolioView
from ante.bot.providers.virtual import (
    VirtualExecutor,
    VirtualOrderView,
    VirtualPortfolioView,
)
from ante.core.exchange import bar_exchange
from ante.strategy.base import OrderView, PortfolioView
from ante.strategy.context import StrategyContext

if TYPE_CHECKING:
    from ante.account.service import AccountService
    from ante.bot.providers.live import (
        LiveOrderView,
        LiveTradeHistoryView,
    )
    from ante.data.store import ParquetStore
    from ante.gateway.gateway import APIGateway
    from ante.strategy.base import DataProvider, TradeHistoryView
    from ante.trade.order_tracker import OrderTracker
    from ante.trade.position import PositionHistory
    from ante.trade.recorder import TradeRecorder
    from ante.treasury.manager import TreasuryManager

logger = logging.getLogger(__name__)


class StrategyContextFactory:
    """Account.trading_mode에 따라 적절한 StrategyContext를 생성.

    main.py에서 생성되어 BotManager에 주입된다.
    """

    def __init__(
        self,
        data_provider: DataProvider,
        account_service: AccountService | None = None,
        live_portfolio: LivePortfolioView | None = None,
        live_order_view: LiveOrderView | None = None,
        virtual_executor: VirtualExecutor | None = None,
        live_trade_history: LiveTradeHistoryView | None = None,
        treasury_manager: TreasuryManager | None = None,
        position_history: PositionHistory | None = None,
        api_gateway: APIGateway | None = None,
        parquet_store: ParquetStore | None = None,
        order_tracker: OrderTracker | None = None,
        trade_recorder: TradeRecorder | None = None,
    ) -> None:
        self._data_provider = data_provider
        self._account_service = account_service
        self._live_portfolio = live_portfolio
        self._live_order_view = live_order_view
        self._virtual_executor = virtual_executor
        self._live_trade_history = live_trade_history
        self._treasury_manager = treasury_manager
        self._position_history = position_history
        self._api_gateway = api_gateway
        self._parquet_store = parquet_store
        self._order_tracker = order_tracker
        self._trade_recorder = trade_recorder

    def create(self, config: BotConfig) -> StrategyContext:
        """BotConfig 기반으로 적절한 StrategyContext 생성.

        AccountService가 주입된 경우 Account.trading_mode로 분기하고,
        없으면 기본값(VIRTUAL)으로 동작한다.
        """
        trading_mode = self._resolve_trading_mode(config)
        if trading_mode == TradingMode.VIRTUAL:
            return self._create_virtual_context(config)
        return self._create_live_context(config)

    def _resolve_trading_mode(self, config: BotConfig) -> TradingMode:
        """계좌의 trading_mode를 조회한다. AccountService 미설정 시 VIRTUAL."""
        if self._account_service is None:
            return TradingMode.VIRTUAL
        account = self._account_service.get_sync(config.account_id)
        if account is None:
            logger.warning("계좌 '%s' 미발견 -- VIRTUAL 모드로 대체", config.account_id)
            return TradingMode.VIRTUAL
        return account.trading_mode

    def _get_live_portfolio(self, config: BotConfig) -> LivePortfolioView:
        """봇 계좌의 LivePortfolioView(계좌 Treasury가 없으면 기본 live_portfolio)."""
        if self._treasury_manager and self._position_history:
            try:
                treasury = self._treasury_manager.get(config.account_id)
                return LivePortfolioView(
                    treasury=treasury,
                    position_history=self._position_history,
                    account_id=config.account_id,
                    order_tracker=self._order_tracker,
                )
            except KeyError:
                logger.warning(
                    "계좌 '%s'의 Treasury 미발견 -- 기본 포트폴리오 사용",
                    config.account_id,
                )

        if self._live_portfolio is not None:
            return self._live_portfolio

        msg = "Live 봇 생성에 필요한 Portfolio Provider가 설정되지 않았습니다"
        raise ValueError(msg)

    def _resolve_live_order_view(self, config: BotConfig) -> OrderView:
        """봇별 LiveOrderView 를 결정."""
        if self._order_tracker is not None:
            from ante.bot.providers.live import LiveOrderView

            return LiveOrderView(
                order_tracker=self._order_tracker,
                account_id=config.account_id,
            )
        if self._live_order_view is not None:
            return self._live_order_view
        return _EmptyOrderView()

    def _resolve_live_trade_history(self, config: BotConfig) -> TradeHistoryView | None:
        """봇별 LiveTradeHistoryView 를 결정."""
        if self._trade_recorder is not None:
            from ante.bot.providers.live import LiveTradeHistoryView

            return LiveTradeHistoryView(
                trade_recorder=self._trade_recorder,
                account_id=config.account_id,
            )
        return self._live_trade_history

    def _bar_exchange(self, config: BotConfig) -> str:
        """봇 계좌의 봉의 거래소. 계좌가 없으면 ``XXXX`` 다."""
        if self._account_service is None:
            return "KRX"
        account = self._account_service.get_sync(config.account_id)
        return (
            UNKNOWN_MARKET.exchange
            if account is None
            else bar_exchange(account.exchange)
        )

    def _build_data_provider(self, config: BotConfig) -> DataProvider:
        """봇별 LiveDataProvider(게이트웨이가 없으면 공유 data_provider)."""
        if self._api_gateway is None:
            return self._data_provider
        from ante.gateway.data_provider import LiveDataProvider

        return LiveDataProvider(
            gateway=self._api_gateway,
            parquet_store=self._parquet_store,
            account_id=config.account_id,
            exchange=self._bar_exchange(config),
        )

    def _create_live_context(self, config: BotConfig) -> StrategyContext:
        """Live 봇용 StrategyContext 생성."""
        portfolio = self._get_live_portfolio(config)
        order_view = self._resolve_live_order_view(config)

        ctx = StrategyContext(
            bot_id=config.bot_id,
            data_provider=self._build_data_provider(config),
            portfolio=portfolio,
            order_view=order_view,
            trade_history=self._resolve_live_trade_history(config),
        )
        logger.info("Live StrategyContext 생성: %s", config.bot_id)
        return ctx

    def _create_virtual_context(self, config: BotConfig) -> StrategyContext:
        """Virtual 계좌 봇용 StrategyContext 생성."""
        virtual_portfolio = self._get_virtual_portfolio(config)

        if self._virtual_executor:
            self._virtual_executor.register_bot(config.bot_id)

        ctx = StrategyContext(
            bot_id=config.bot_id,
            data_provider=self._build_data_provider(config),
            portfolio=virtual_portfolio,
            order_view=VirtualOrderView(),
        )
        logger.info("Virtual StrategyContext 생성: %s", config.bot_id)
        return ctx

    def _get_virtual_portfolio(self, config: BotConfig) -> PortfolioView:
        """봇 계좌의 VirtualPortfolioView, Treasury·PositionHistory가 없으면 빈 뷰."""
        if self._treasury_manager is None or self._position_history is None:
            logger.warning(
                "Virtual 계좌 봇 '%s': Treasury 또는 PositionHistory 미주입 "
                "-- 빈 포트폴리오",
                config.bot_id,
            )
            return _EmptyPortfolioView()
        try:
            treasury = self._treasury_manager.get(config.account_id)
        except KeyError:
            logger.warning(
                "Virtual 계좌 봇 '%s': 계좌 '%s'의 Treasury 미발견 -- 빈 포트폴리오",
                config.bot_id,
                config.account_id,
            )
            return _EmptyPortfolioView()
        return VirtualPortfolioView(
            treasury=treasury,
            position_history=self._position_history,
            account_id=config.account_id,
        )


class _EmptyPortfolioView(PortfolioView):
    """Virtual 봇의 Treasury·PositionHistory가 없을 때의 잔고 0·보유 없음 뷰."""

    def get_positions(self, bot_id: str) -> dict[str, Any]:
        return {}

    def get_balance(self, bot_id: str) -> dict[str, float]:
        return {"allocated": 0.0, "available": 0.0, "reserved": 0.0}


class _EmptyOrderView(OrderView):
    """order_tracker 와 공유 live_order_view 가 모두 미주입일 때의 fallback.

    virtual-only/legacy 환경에서 LIVE 컨텍스트 생성이 ValueError 로 깨지지 않도록
    빈 미체결 목록을 반환한다(회귀 방지).
    """

    def get_open_orders(self, bot_id: str) -> list[dict[str, Any]]:
        return []
