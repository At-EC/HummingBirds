import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from controllers.generic.pmm_mister_tiny import TinyBand, TinyState
from hummingbot.connector.exchange.paper_trade import create_paper_trade_market
from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.composite_order_book import CompositeOrderBook
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.event.event_forwarder import SourceInfoEventForwarder
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketEvent,
    OrderBookTradeEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.strategy_v2.controllers.executor_recovery import ExecutorRecoveryStore
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.position_executor.data_types import (
    PositionExecutorConfig,
    TripleBarrierConfig,
)
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import (
    CreateExecutorAction,
    FinalizeTinyMergeAction,
    FinishTinyEntryAction,
    MergeTinyPositionAction,
    PrepareTinyMergeAction,
)
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import PerformanceReport
from tiny_executor_regression import make_tiny_config, make_tiny_controller


TRADING_PAIR = "BTC-USDT"
CONNECTOR_NAME = "binance_paper_trade"


@pytest.fixture(autouse=True)
def preserve_rate_oracle_registrations():
    from hummingbot.core.rate_oracle.rate_oracle import RateOracle

    oracle = RateOracle.get_instance()
    previous = oracle._connectors.copy()
    yield
    oracle._connectors = previous


async def flush_connector_events():
    # PaperTradeExchange emits Created from trigger_event_async after 10 ms.
    await asyncio.sleep(0.02)
    await asyncio.sleep(0)


def make_controlled_connector():
    from hummingbot.core.rate_oracle.rate_oracle import RateOracle

    connector = create_paper_trade_market("binance", [TRADING_PAIR])
    assert type(connector) is PaperTradeExchange
    # Real fee conversion uses this connector's controlled mid-price, never network.
    RateOracle.get_instance().register_connector(connector)
    order_book = CompositeOrderBook()
    order_book.apply_snapshot(
        bids=[OrderBookRow(Decimal("98"), Decimal("100"), 1)],
        asks=[OrderBookRow(Decimal("102"), Decimal("100"), 1)],
        update_id=1,
    )
    connector.order_book_tracker.order_books[TRADING_PAIR] = order_book
    connector.order_book_tracker._order_books_initialized.set()
    assert connector.ready
    connector.set_balance("BTC", Decimal("1000"))
    connector.set_balance("USDT", Decimal("1000000"))
    # This compiled PaperTradeExchange's tick() does not reach TimeIterator.c_tick.
    connector._set_current_timestamp(100.0)
    return connector


class ControlledMarketDataProvider:
    def __init__(self, scenario, connector):
        self.scenario = scenario
        self.connector = connector

    def time(self):
        return self.scenario.now

    def get_connector(self, connector_name):
        assert connector_name == CONNECTOR_NAME
        return self.connector

    def get_price_by_type(self, connector_name, trading_pair, price_type):
        assert connector_name == CONNECTOR_NAME
        return self.connector.get_price_by_type(trading_pair, price_type)


class ControlledPaperStrategy:
    """Thin strategy adapter; every order operation goes to the real connector."""

    def __init__(self, scenario, connector, controller):
        self.scenario = scenario
        self.connectors = {CONNECTOR_NAME: connector}
        self.controllers = {"bot-a": controller}
        self.order_requests = {}

    @property
    def current_timestamp(self):
        return self.scenario.now

    def _record(self, order_id, side, kwargs):
        self.order_requests[order_id] = {"side": side, **kwargs}
        return order_id

    def buy(self, connector_name, trading_pair, amount, order_type, price,
            position_action=PositionAction.OPEN):
        connector = self.connectors[connector_name]
        order_id = connector.buy(
            trading_pair, amount, order_type, price, position_action=position_action
        )
        return self._record(order_id, TradeType.BUY, dict(
            trading_pair=trading_pair, amount=amount, order_type=order_type, price=price
        ))

    def sell(self, connector_name, trading_pair, amount, order_type, price,
             position_action=PositionAction.OPEN):
        connector = self.connectors[connector_name]
        order_id = connector.sell(
            trading_pair, amount, order_type, price, position_action=position_action
        )
        return self._record(order_id, TradeType.SELL, dict(
            trading_pair=trading_pair, amount=amount, order_type=order_type, price=price
        ))

    def cancel(self, connector_name, trading_pair, order_id):
        self.connectors[connector_name].cancel(trading_pair, order_id)


class ControlledPaperMergeScenario:
    def __init__(self, recovery_directory):
        self.now = 100.0
        self.connector = make_controlled_connector()
        self.connector_events = []
        self._event_listeners = []
        for market_event in (
            MarketEvent.BuyOrderCreated,
            MarketEvent.SellOrderCreated,
            MarketEvent.OrderFilled,
            MarketEvent.BuyOrderCompleted,
            MarketEvent.SellOrderCompleted,
            MarketEvent.OrderCancelled,
        ):
            listener = SourceInfoEventForwarder(
                lambda _, __, event: self.connector_events.append(event)
            )
            self.connector.add_listener(market_event, listener)
            self._event_listeners.append(listener)

        self.controller = make_tiny_controller(make_tiny_config(
            connector_name=CONNECTOR_NAME,
            open_order_type=OrderType.LIMIT,
            take_profit_order_type=OrderType.LIMIT,
            tiny_order_type=OrderType.LIMIT,
            tiny_enabled=True,
            tiny_buy_amount_quote="100",
            tiny_sell_amount_quote="100",
            tiny_take_profit="0.004",
            tiny_cooldown_time=60,
            min_order_amount_quote="0",
        ))
        self.controller.market_data_provider = ControlledMarketDataProvider(self, self.connector)
        self.controller.recovery_state = "READY"
        self.controller._recovery_pending = {}
        self.controller._recovery_coordinator = SimpleNamespace(
            store=ExecutorRecoveryStore("bot-a", recovery_directory)
        )
        self.controller._recovery_last_snapshots = None

        self.strategy = ControlledPaperStrategy(self, self.connector, self.controller)
        self.orchestrator = object.__new__(ExecutorOrchestrator)
        self.orchestrator.strategy = self.strategy
        self.orchestrator.executors_update_interval = 1.0
        self.orchestrator.executors_max_retries = 10
        self.orchestrator.active_executors = {"bot-a": []}
        self.orchestrator.positions_held = {"bot-a": []}
        self.orchestrator.cached_performance = {"bot-a": PerformanceReport()}

        self.band = TinyBand(1, "l1-buy-1", "l1-sell-1", Decimal("98"), Decimal("102"))
        self.l1 = {}
        self.tiny = {}

    @property
    def executors(self):
        return self.orchestrator.active_executors["bot-a"]

    @property
    def store(self):
        return self.controller._recovery_coordinator.store

    @property
    def active_order_ids(self):
        return {order.client_order_id for order in self.connector.limit_orders}

    def refresh(self):
        self.controller.executors_info = [executor.executor_info for executor in self.executors]

    def step(self, now=None, band=None):
        if now is not None:
            self.now = float(now)
        if band is not None:
            self.band = band
        self.refresh()
        assert self.controller.recovery_state == "READY", (
            self.controller.logger.return_value.error.call_args_list
        )
        return self.controller.tiny_actions_for_l1(self.band, Decimal("100"), self.now)

    def execute(self, actions):
        # Real Orchestrator routing and Executor.start/event registration; background
        # control loops are replaced only by explicit control_task calls below.
        with patch(
            "hummingbot.strategy_v2.runnable_base.safe_ensure_future",
            side_effect=lambda coroutine: coroutine.close(),
        ):
            self.orchestrator.execute_actions(actions)
        for executor in self.executors:
            if not isinstance(executor._sleep, AsyncMock):
                executor._sleep = AsyncMock()
        self.refresh()

    async def control_all(self):
        for executor in self.executors:
            await executor.control_task()
        await flush_connector_events()
        self.refresh()

    async def trade(self, side, price, amount="1000", trade_id=None):
        self.connector.order_books[TRADING_PAIR].apply_trade(OrderBookTradeEvent(
            trading_pair=TRADING_PAIR,
            timestamp=self.now,
            type=side,
            price=Decimal(price),
            amount=Decimal(amount),
            trade_id=trade_id,
        ))
        await flush_connector_events()
        self.refresh()

    def events(self, event_type, order_id=None):
        return [
            event for event in self.connector_events
            if isinstance(event, event_type)
            and (order_id is None or event.order_id == order_id)
        ]

    def _l1_config(self, side):
        executor_id = self.band.buy_executor_id if side == TradeType.BUY else self.band.sell_executor_id
        return PositionExecutorConfig(
            id=executor_id,
            timestamp=self.now,
            controller_id="bot-a",
            connector_name=CONNECTOR_NAME,
            trading_pair=TRADING_PAIR,
            side=side,
            entry_price=self.band.buy_price if side == TradeType.BUY else self.band.sell_price,
            amount=Decimal("0.8"),
            level_id="buy_0" if side == TradeType.BUY else "sell_0",
            triple_barrier_config=TripleBarrierConfig(
                take_profit=Decimal("0.001"),
                open_order_type=OrderType.LIMIT,
                take_profit_order_type=OrderType.LIMIT,
            ),
        )

    async def bootstrap(self):
        self.execute([
            CreateExecutorAction(controller_id="bot-a", executor_config=self._l1_config(side))
            for side in (TradeType.BUY, TradeType.SELL)
        ])
        self.l1 = {executor.config.side: executor for executor in self.executors}
        creates = self.step()
        assert len(creates) == 2
        assert all(isinstance(action, CreateExecutorAction) for action in creates)
        self.execute(creates)
        self.tiny = {
            executor.config.tiny.side: executor for executor in self.executors
            if executor.config.tiny is not None
        }
        assert set(self.tiny) == {TradeType.BUY, TradeType.SELL}
        await self.control_all()
        assert len(self.strategy.order_requests) == 4
        assert all(
            executor._open_order.order.current_state == OrderState.OPEN
            for executor in self.executors
        )
        assert len(self.active_order_ids) == 4
        assert all("://" in order_id for order_id in self.strategy.order_requests)


async def test_controlled_order_book_drives_real_limit_fill_events():
    connector = make_controlled_connector()
    events = []
    listeners = [
        SourceInfoEventForwarder(lambda _, __, event: events.append(event))
        for _ in range(3)
    ]
    for listener, market_event in zip(listeners, (
        MarketEvent.BuyOrderCreated,
        MarketEvent.OrderFilled,
        MarketEvent.BuyOrderCompleted,
    )):
        connector.add_listener(market_event, listener)

    order_id = connector.buy(
        TRADING_PAIR, Decimal("1"), OrderType.LIMIT, Decimal("99.9")
    )
    await flush_connector_events()

    assert len(events) == 1
    assert events[0].order_id == order_id
    assert len(connector.limit_orders) == 1

    connector.order_books[TRADING_PAIR].apply_trade(OrderBookTradeEvent(
        trading_pair=TRADING_PAIR,
        timestamp=100.0,
        type=TradeType.SELL,
        # PaperTradeExchange crosses a maker BUY only below its LIMIT price.
        price=Decimal("99.8"),
        amount=Decimal("1"),
        trade_id="controlled-entry-fill",
    ))
    await flush_connector_events()

    assert [type(event).__name__ for event in events] == [
        "BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"
    ]
    assert events[1].exchange_trade_id  # Assigned by PaperTradeExchange, not the test.
    assert events[1].amount == Decimal("1")
    assert events[1].price == Decimal("99.9")
    assert connector.limit_orders == []


async def test_real_connector_l1_tiny_merge_conserves_lots_fees_and_ready_checkpoint(tmp_path):
    scenario = ControlledPaperMergeScenario(tmp_path / "runtime")
    await scenario.bootstrap()
    parent = scenario.l1[TradeType.BUY]
    source = scenario.tiny[TradeType.BUY]
    opposite = scenario.tiny[TradeType.SELL]
    parent_entry = parent._open_order.order_id
    source_entry = source._open_order.order_id
    opposite_entry = opposite._open_order.order_id

    # One controlled SELL trade crosses both real BUY LIMIT orders. No Executor
    # process_order_* method is called anywhere in this integration scenario.
    await scenario.trade(TradeType.SELL, "97.9", trade_id="controlled-l1-and-tiny")

    assert parent._paper_trade_orders[parent_entry].current_state == OrderState.FILLED
    assert source._paper_trade_orders[source_entry].current_state == OrderState.FILLED
    assert len(scenario.events(OrderFilledEvent, parent_entry)) == 1
    assert len(scenario.events(OrderFilledEvent, source_entry)) == 1
    assert len(scenario.events(BuyOrderCompletedEvent, parent_entry)) == 1
    assert len(scenario.events(BuyOrderCompletedEvent, source_entry)) == 1
    assert opposite._paper_trade_orders[opposite_entry].current_state == OrderState.OPEN

    finish = scenario.step(scenario.now + 1)
    assert {type(action) for action in finish} == {FinishTinyEntryAction}
    assert {action.executor_id for action in finish} == {
        source.config.id, opposite.config.id
    }
    scenario.execute(finish)
    await flush_connector_events()

    assert opposite._paper_trade_orders[opposite_entry].current_state == OrderState.CANCELED
    assert len(scenario.events(OrderCancelledEvent, opposite_entry)) == 1
    assert opposite_entry not in scenario.active_order_ids

    # Real control tasks create both actual-fill TPs through Strategy -> Connector.
    await scenario.control_all()
    assert parent._take_profit_limit_order is not None
    parent_tp = parent._take_profit_limit_order.order_id
    tiny_tp = source._take_profit_limit_order.order_id
    assert parent._paper_trade_orders[parent_tp].current_state == OrderState.OPEN
    assert source._paper_trade_orders[tiny_tp].current_state == OrderState.OPEN
    assert len(scenario.events(SellOrderCreatedEvent, parent_tp)) == 1
    assert len(scenario.events(SellOrderCreatedEvent, tiny_tp)) == 1
    assert {parent_tp, tiny_tp} <= scenario.active_order_ids
    assert opposite.status == RunnableStatus.TERMINATED
    assert opposite.close_type == CloseType.COMPLETED

    original_parent_price = scenario.strategy.order_requests[parent_tp]["price"]
    original_parent_remaining = parent.amount_to_close
    original_tiny_remaining = source.amount_to_close
    original_fees = parent.cum_fees_quote + source.cum_fees_quote
    original_entry_quote = parent.open_filled_amount_quote + source._tiny_filled_quote
    original_executor_ids = {executor.config.id for executor in scenario.executors}
    assert original_parent_remaining > 0
    assert original_tiny_remaining > 0
    assert original_fees > 0  # Non-zero real Paper maker fees make conservation meaningful.
    assert Decimal("98") < scenario.strategy.order_requests[tiny_tp]["price"] < Decimal("102")

    # The initial band retains the TP. Only the next, narrower L1 band makes it
    # out of bounds and starts the real Prepare/Merge/Finalize protocol.
    assert scenario.step(scenario.now + 1) == []
    assert scenario.controller._tiny_coordinator.state == TinyState.TP_ACTIVE
    next_band = TinyBand(
        2, "l1-buy-2", "l1-sell-2", Decimal("98"), Decimal("100.2")
    )
    assert scenario.strategy.order_requests[tiny_tp]["price"] > next_band.sell_price
    prepare = scenario.step(scenario.now + 1, next_band)

    assert len(prepare) == 1 and isinstance(prepare[0], PrepareTinyMergeAction)
    assert scenario.controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING
    scenario.execute(prepare)
    await flush_connector_events()

    # Orchestrator persists through the real READY store before dispatching Prepare.
    saved = scenario.store.load()
    saved_source = next(
        record for record in saved["executors"]
        if record["executor_id"] == source.config.id
    )
    assert saved["tiny_state"]["merge_dispatch"] == {
        "action": None, "finalize": None, "restore": None
    }
    assert saved_source["tiny_runtime"]["merge_id"] is None
    assert saved_source["tiny_runtime"]["merge_pending"] is False
    assert scenario.controller.recovery_state == "READY"
    assert source._tiny_merge_ready
    assert source._tiny_merge_reconciled
    assert source._tiny_merge_remaining_amount == original_tiny_remaining
    assert source._paper_trade_orders[tiny_tp].current_state == OrderState.CANCELED
    assert len(scenario.events(OrderCancelledEvent, tiny_tp)) == 1

    merge = scenario.step(scenario.now + 1)
    assert len(merge) == 1 and isinstance(merge[0], MergeTinyPositionAction)
    merge_id = merge[0].merge_id
    scenario.execute(merge)
    await flush_connector_events()

    # The real pre-Merge persist is recoverable without pretending that the
    # parent cancellation already happened; only the in-memory latch is set.
    pre_merge_saved = scenario.store.load()
    pre_merge_source = next(
        record for record in pre_merge_saved["executors"]
        if record["executor_id"] == source.config.id
    )
    pre_merge_parent = next(
        record for record in pre_merge_saved["executors"]
        if record["executor_id"] == parent.config.id
    )
    assert pre_merge_saved["tiny_state"]["merge_id"] == merge_id
    assert pre_merge_saved["tiny_state"]["merge_dispatch"]["action"] is None
    assert pre_merge_source["tiny_runtime"]["merge_id"] == merge_id
    assert pre_merge_source["tiny_runtime"]["merge_ready"] is True
    assert pre_merge_parent["pending_l1_merge"] is None
    assert merge_id not in pre_merge_parent["applied_tiny_merge_ids"]
    assert scenario.controller._tiny_merge_action_sent == merge_id

    merged_tp = parent._take_profit_limit_order.order_id
    assert merged_tp != parent_tp
    assert parent._paper_trade_orders[parent_tp].current_state == OrderState.CANCELED
    assert parent._paper_trade_orders[merged_tp].current_state == OrderState.OPEN
    assert len(scenario.events(OrderCancelledEvent, parent_tp)) == 1
    assert len(scenario.events(SellOrderCreatedEvent, merged_tp)) == 1
    assert merged_tp in scenario.active_order_ids
    assert parent_tp not in scenario.active_order_ids
    assert tiny_tp not in scenario.active_order_ids
    merged_request = scenario.strategy.order_requests[merged_tp]
    merged_order = parent._paper_trade_orders[merged_tp]
    expected_merged_amount = original_parent_remaining + original_tiny_remaining
    assert merged_request["price"] == original_parent_price
    assert merged_request["amount"] == expected_merged_amount
    assert merged_order.price == original_parent_price
    assert merged_order.amount == expected_merged_amount
    assert parent.amount_to_close == expected_merged_amount
    assert sum(
        lot.remaining_amount for lot in parent.merged_exit_lots.values()
    ) == original_parent_remaining + original_tiny_remaining
    assert parent.merged_exit_lots[parent.config.id].remaining_amount == original_parent_remaining
    assert parent.merged_exit_lots[source.config.id].remaining_amount == original_tiny_remaining
    assert sum(
        lot.entry_quote for lot in parent.merged_exit_lots.values()
    ) == original_entry_quote
    assert sum(
        lot.fees_quote for lot in parent.merged_exit_lots.values()
    ) == Decimal("0")
    assert parent.cum_fees_quote + source.cum_fees_quote == original_fees

    finalize = scenario.step(scenario.now + 1)
    assert len(finalize) == 1 and isinstance(finalize[0], FinalizeTinyMergeAction)
    scenario.execute(finalize)
    assert scenario.step(scenario.now + 1) == []

    assert source.status == RunnableStatus.TERMINATED
    assert source.close_type == CloseType.COMPLETED
    assert source._tiny_merge_finalized
    assert not source._tiny_merge_pending
    assert source._take_profit_limit_order is None
    assert parent._take_profit_limit_order.order_id == merged_tp
    assert parent._take_profit_limit_order.price == original_parent_price
    assert parent.cum_fees_quote + source.cum_fees_quote == original_fees
    assert scenario.controller._tiny_coordinator.state == TinyState.MERGED
    assert scenario.controller.recovery_state == "READY"
    assert {executor.config.id for executor in scenario.executors} == original_executor_ids
    assert len([executor for executor in scenario.executors if executor.config.tiny is not None]) == 2
    assert len(scenario.events(OrderFilledEvent)) == 2
    assert len(scenario.events(OrderCancelledEvent)) == 3
    assert len(scenario.events(SellOrderCompletedEvent)) == 0
    assert len(scenario.events(BuyOrderCreatedEvent)) == 2
    assert len(scenario.events(SellOrderCreatedEvent)) == 5

    await drive_real_next_cycle_after_merge(scenario, parent, source)


async def test_real_connector_sell_l1_tiny_merge_conserves_lots_fees_and_ready_checkpoint(
        tmp_path):
    scenario = ControlledPaperMergeScenario(tmp_path / "runtime")
    await scenario.bootstrap()
    parent = scenario.l1[TradeType.SELL]
    source = scenario.tiny[TradeType.SELL]
    opposite = scenario.tiny[TradeType.BUY]
    parent_entry = parent._open_order.order_id
    source_entry = source._open_order.order_id
    opposite_entry = opposite._open_order.order_id
    assert parent_entry.startswith("sell://")
    assert source_entry.startswith("sell://")
    assert opposite_entry.startswith("buy://")

    # A controlled BUY above both LIMIT prices fills the real SELL parent and
    # Tiny orders through CompositeOrderBook -> PaperTradeExchange listeners.
    await scenario.trade(TradeType.BUY, "102.1", trade_id="controlled-sell-l1-and-tiny")

    assert parent._paper_trade_orders[parent_entry].current_state == OrderState.FILLED
    assert source._paper_trade_orders[source_entry].current_state == OrderState.FILLED
    assert parent._paper_trade_orders[parent_entry].trade_type == TradeType.SELL
    assert source._paper_trade_orders[source_entry].trade_type == TradeType.SELL
    assert len(scenario.events(OrderFilledEvent, parent_entry)) == 1
    assert len(scenario.events(OrderFilledEvent, source_entry)) == 1
    assert scenario.events(OrderFilledEvent, parent_entry)[0].price == Decimal("102")
    assert scenario.events(OrderFilledEvent, source_entry)[0].price == Decimal("100.1")
    assert len(scenario.events(SellOrderCompletedEvent, parent_entry)) == 1
    assert len(scenario.events(SellOrderCompletedEvent, source_entry)) == 1
    assert opposite._paper_trade_orders[opposite_entry].current_state == OrderState.OPEN

    finish = scenario.step(scenario.now + 1)
    assert {type(action) for action in finish} == {FinishTinyEntryAction}
    assert {action.executor_id for action in finish} == {
        source.config.id, opposite.config.id
    }
    scenario.execute(finish)
    await flush_connector_events()

    assert opposite._paper_trade_orders[opposite_entry].current_state == OrderState.CANCELED
    assert len(scenario.events(OrderCancelledEvent, opposite_entry)) == 1
    assert opposite_entry not in scenario.active_order_ids

    # Filled SELL entries must produce real BUY LIMIT take-profits.
    await scenario.control_all()
    assert parent._take_profit_limit_order is not None
    assert source._take_profit_limit_order is not None
    parent_tp = parent._take_profit_limit_order.order_id
    tiny_tp = source._take_profit_limit_order.order_id
    assert parent_tp.startswith("buy://")
    assert tiny_tp.startswith("buy://")
    assert parent._paper_trade_orders[parent_tp].trade_type == TradeType.BUY
    assert source._paper_trade_orders[tiny_tp].trade_type == TradeType.BUY
    assert parent._paper_trade_orders[parent_tp].current_state == OrderState.OPEN
    assert source._paper_trade_orders[tiny_tp].current_state == OrderState.OPEN
    assert len(scenario.events(BuyOrderCreatedEvent, parent_tp)) == 1
    assert len(scenario.events(BuyOrderCreatedEvent, tiny_tp)) == 1
    assert {parent_tp, tiny_tp} <= scenario.active_order_ids
    assert opposite.status == RunnableStatus.TERMINATED
    assert opposite.close_type == CloseType.COMPLETED

    original_parent_price = scenario.strategy.order_requests[parent_tp]["price"]
    original_parent_remaining = parent.amount_to_close
    original_tiny_remaining = source.amount_to_close
    original_fees = parent.cum_fees_quote + source.cum_fees_quote
    original_entry_quote = parent.open_filled_amount_quote + source._tiny_filled_quote
    original_executor_ids = {executor.config.id for executor in scenario.executors}
    assert original_parent_price == Decimal("101.898")
    assert scenario.strategy.order_requests[tiny_tp]["price"] == Decimal("99.6996")
    assert original_parent_remaining > 0
    assert original_tiny_remaining > 0
    assert original_fees > 0
    assert Decimal("98") < scenario.strategy.order_requests[tiny_tp]["price"] < Decimal("102")

    # The initial band retains the BUY TP. Moving the next band's lower bound
    # above 99.6996 makes the Tiny TP outside and starts the mirror merge.
    assert scenario.step(scenario.now + 1) == []
    assert scenario.controller._tiny_coordinator.state == TinyState.TP_ACTIVE
    next_band = TinyBand(
        2, "l1-buy-2", "l1-sell-2", Decimal("99.8"), Decimal("102")
    )
    assert scenario.strategy.order_requests[tiny_tp]["price"] < next_band.buy_price
    prepare = scenario.step(scenario.now + 1, next_band)

    assert len(prepare) == 1 and isinstance(prepare[0], PrepareTinyMergeAction)
    assert prepare[0].executor_id == source.config.id
    assert scenario.controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING
    scenario.execute(prepare)
    await flush_connector_events()

    saved = scenario.store.load()
    saved_source = next(
        record for record in saved["executors"]
        if record["executor_id"] == source.config.id
    )
    assert saved["tiny_state"]["merge_dispatch"] == {
        "action": None, "finalize": None, "restore": None
    }
    assert saved_source["tiny_runtime"]["merge_id"] is None
    assert saved_source["tiny_runtime"]["merge_pending"] is False
    assert scenario.controller.recovery_state == "READY"
    assert source._tiny_merge_ready
    assert source._tiny_merge_reconciled
    assert source._tiny_merge_remaining_amount == original_tiny_remaining
    assert source._paper_trade_orders[tiny_tp].current_state == OrderState.CANCELED
    assert len(scenario.events(OrderCancelledEvent, tiny_tp)) == 1

    merge = scenario.step(scenario.now + 1)
    assert len(merge) == 1 and isinstance(merge[0], MergeTinyPositionAction)
    assert merge[0].executor_id == parent.config.id
    assert merge[0].source_executor_id == source.config.id
    merge_id = merge[0].merge_id
    scenario.execute(merge)
    await flush_connector_events()

    pre_merge_saved = scenario.store.load()
    pre_merge_source = next(
        record for record in pre_merge_saved["executors"]
        if record["executor_id"] == source.config.id
    )
    pre_merge_parent = next(
        record for record in pre_merge_saved["executors"]
        if record["executor_id"] == parent.config.id
    )
    assert pre_merge_saved["tiny_state"]["merge_id"] == merge_id
    assert pre_merge_saved["tiny_state"]["merge_dispatch"]["action"] is None
    assert pre_merge_source["tiny_runtime"]["merge_id"] == merge_id
    assert pre_merge_source["tiny_runtime"]["merge_ready"] is True
    assert pre_merge_parent["pending_l1_merge"] is None
    assert merge_id not in pre_merge_parent["applied_tiny_merge_ids"]
    assert scenario.controller._tiny_merge_action_sent == merge_id

    merged_tp = parent._take_profit_limit_order.order_id
    assert merged_tp.startswith("buy://")
    assert merged_tp != parent_tp
    assert parent._paper_trade_orders[parent_tp].current_state == OrderState.CANCELED
    assert parent._paper_trade_orders[merged_tp].current_state == OrderState.OPEN
    assert parent._paper_trade_orders[merged_tp].trade_type == TradeType.BUY
    assert len(scenario.events(OrderCancelledEvent, parent_tp)) == 1
    assert len(scenario.events(BuyOrderCreatedEvent, merged_tp)) == 1
    assert merged_tp in scenario.active_order_ids
    assert parent_tp not in scenario.active_order_ids
    assert tiny_tp not in scenario.active_order_ids
    merged_request = scenario.strategy.order_requests[merged_tp]
    merged_order = parent._paper_trade_orders[merged_tp]
    expected_merged_amount = original_parent_remaining + original_tiny_remaining
    assert merged_request["side"] == TradeType.BUY
    assert merged_request["price"] == original_parent_price
    assert merged_request["amount"] == expected_merged_amount
    assert merged_order.price == original_parent_price
    assert merged_order.amount == expected_merged_amount
    assert parent.amount_to_close == expected_merged_amount
    assert sum(
        lot.remaining_amount for lot in parent.merged_exit_lots.values()
    ) == expected_merged_amount
    assert parent.merged_exit_lots[parent.config.id].remaining_amount == original_parent_remaining
    assert parent.merged_exit_lots[source.config.id].remaining_amount == original_tiny_remaining
    assert all(lot.side == TradeType.SELL for lot in parent.merged_exit_lots.values())
    assert sum(
        lot.entry_quote for lot in parent.merged_exit_lots.values()
    ) == original_entry_quote
    assert sum(
        lot.fees_quote for lot in parent.merged_exit_lots.values()
    ) == Decimal("0")
    assert parent.cum_fees_quote + source.cum_fees_quote == original_fees

    finalize = scenario.step(scenario.now + 1)
    assert len(finalize) == 1 and isinstance(finalize[0], FinalizeTinyMergeAction)
    assert finalize[0].executor_id == source.config.id
    scenario.execute(finalize)
    assert scenario.step(scenario.now + 1) == []

    assert source.status == RunnableStatus.TERMINATED
    assert source.close_type == CloseType.COMPLETED
    assert source._tiny_merge_finalized
    assert not source._tiny_merge_pending
    assert source._take_profit_limit_order is None
    assert parent._take_profit_limit_order.order_id == merged_tp
    assert parent._take_profit_limit_order.price == original_parent_price
    assert parent.cum_fees_quote + source.cum_fees_quote == original_fees
    assert scenario.controller._tiny_coordinator.state == TinyState.MERGED
    assert scenario.controller.recovery_state == "READY"
    assert {executor.config.id for executor in scenario.executors} == original_executor_ids
    assert len([executor for executor in scenario.executors if executor.config.tiny is not None]) == 2
    assert len(scenario.events(OrderFilledEvent)) == 2
    assert len(scenario.events(OrderCancelledEvent)) == 3
    assert len(scenario.events(SellOrderCompletedEvent)) == 2
    assert len(scenario.events(BuyOrderCompletedEvent)) == 0
    assert {
        event.order_id for event in scenario.events(SellOrderCreatedEvent)
    } == {parent_entry, source_entry}
    assert {
        event.order_id for event in scenario.events(BuyOrderCreatedEvent)
    } == {
        scenario.l1[TradeType.BUY]._open_order.order_id,
        opposite_entry, parent_tp, tiny_tp, merged_tp,
    }

    await drive_real_next_cycle_after_merge(scenario, parent, source)


async def drive_real_next_cycle_after_merge(scenario, parent, source):
    """Continue Finalize through MERGED persistence and real next-cycle entries."""
    controller = scenario.controller
    coordinator = controller._tiny_coordinator
    merge_id = source._tiny_merge_id
    previous_cycle = source.config.tiny.cycle_id
    previous_requests = set(scenario.strategy.order_requests)

    # Finalize has stopped the source; the following controller step has already
    # called note_merged. Persist that exact MERGED state before the next cycle.
    assert source._tiny_merge_finalized
    assert coordinator.state == TinyState.MERGED
    controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    merged_saved = scenario.store.load()
    assert merged_saved["tiny_state"]["state"] == "MERGED"
    assert merge_id in merged_saved["tiny_state"]["applied_merge_ids"]
    merged_source = next(
        record for record in merged_saved["executors"]
        if record["executor_id"] == source.config.id
    )
    merged_parent = next(
        record for record in merged_saved["executors"]
        if record["executor_id"] == parent.config.id
    )
    assert merged_source["tiny_runtime"]["merge_finalized"] is True
    assert merge_id in merged_parent["applied_tiny_merge_ids"]
    assert controller.recovery_state == "READY"

    next_band = TinyBand(
        3, "l1-buy-3", "l1-sell-3", Decimal("98"), Decimal("102")
    )
    creates = scenario.step(coordinator.cooldown_until, next_band)

    assert len(creates) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in creates)
    assert coordinator.state == TinyState.ENTRY_ACTIVE
    assert coordinator.cycle_id != previous_cycle
    new_cycle = coordinator.cycle_id
    scenario.execute(creates)

    new_tiny = [
        executor for executor in scenario.executors
        if executor.config.tiny is not None
        and executor.config.tiny.cycle_id == new_cycle
    ]
    assert len(new_tiny) == 2
    assert all(executor._open_order is None for executor in new_tiny)
    assert controller.recovery_state == "READY"
    # The action-before persist can contain the first new executor before either
    # has placed an order; its config/runtime cycle must remain self-consistent.
    pre_entry_saved = scenario.store.load()
    assert pre_entry_saved["tiny_state"]["cycle_id"] == new_cycle
    pre_entry_current = [
        record for record in pre_entry_saved["executors"]
        if (record["executor_config"].get("tiny") or {}).get("cycle_id") == new_cycle
    ]
    assert len(pre_entry_current) == 1
    for record in pre_entry_saved["executors"]:
        config = record["executor_config"]
        if (config.get("tiny") or {}).get("cycle_id") == new_cycle:
            assert record["tiny_runtime"]["cycle_id"] == new_cycle
            assert record["open_order"] is None

    await scenario.control_all()

    assert controller.recovery_state == "READY"
    assert set(scenario.strategy.order_requests) - previous_requests == {
        executor._open_order.order_id for executor in new_tiny
    }
    for executor in new_tiny:
        order_id = executor._open_order.order_id
        order = executor._paper_trade_orders[order_id]
        event_type = (
            BuyOrderCreatedEvent if executor.config.side == TradeType.BUY
            else SellOrderCreatedEvent
        )
        assert order.current_state == OrderState.OPEN
        assert order.order_type == OrderType.LIMIT
        assert order.trade_type == executor.config.side
        assert len(scenario.events(event_type, order_id)) == 1
        assert order_id in scenario.active_order_ids

    controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    current_saved = scenario.store.load()
    current_records = [
        record for record in current_saved["executors"]
        if (record["executor_config"].get("tiny") or {}).get("cycle_id") == new_cycle
    ]
    assert len(current_records) == 2
    for record in current_records:
        assert record["tiny_runtime"]["cycle_id"] == new_cycle
        assert record["open_order"]["status"] == "OPEN"
        assert record["open_order"]["client_order_id"] in scenario.active_order_ids

    # Repeating control neither duplicates entries nor repeats the old merge.
    request_count = len(scenario.strategy.order_requests)
    await scenario.control_all()
    assert len(scenario.strategy.order_requests) == request_count
    assert len(parent._applied_tiny_merge_ids) == 1
    assert source._tiny_merge_finalized
    assert scenario.step(scenario.now + 1, next_band) == []
    assert controller.recovery_state == "READY"
