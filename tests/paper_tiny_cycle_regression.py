import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from controllers.generic.pmm_mister_tiny import TinyBand, TinyState
from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.events import (
    BuyOrderCreatedEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCreatedEvent,
)
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.controllers.executor_recovery import (
    ExecutorRecoveryStore,
    RecoveredOrderSnapshot,
)
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.position_executor.data_types import (
    PositionExecutorConfig,
    TripleBarrierConfig,
)
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.executors.position_executor.recovery import (
    ExecutorRuntimeRestorer,
    RecoveryBlocked,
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
from order_budget_executor_regression import make_executor
from tiny_executor_regression import (
    create_open_order,
    fill_entry,
    make_tiny_config,
    make_tiny_controller,
)
from tiny_recovery_regression import snapshots_for


class PaperTinyScenario:
    """Deterministic order-event transport around real Controller/Orchestrator/Executor code."""

    def __init__(self, tiny_side=TradeType.BUY, tiny_tp_outside_l1=False,
                 tiny_enabled=True, bootstrap=True):
        self.now = 100.0
        self.tiny_side = tiny_side
        self.order_sequence = 0
        self.order_requests = {}
        self.controller = make_tiny_controller(make_tiny_config(
            connector_name="binance_paper_trade",
            open_order_type=OrderType.LIMIT,
            take_profit_order_type=OrderType.LIMIT,
            tiny_order_type=OrderType.LIMIT,
            tiny_enabled=tiny_enabled,
            tiny_buy_amount_quote="100",
            tiny_sell_amount_quote="100",
            tiny_take_profit="0.03" if tiny_tp_outside_l1 else "0.004",
            tiny_cooldown_time=60,
            min_order_amount_quote="0",
        ))
        self.controller.market_data_provider.time.side_effect = lambda: self.now
        # Ordinary lifecycle scenarios run outside recovery; the harness owns snapshots explicitly.
        self.controller.recovery_state = "DISABLED"
        self.controller.persist_recovery_snapshots = MagicMock()
        self.controller._recovery_pending = {}

        self.strategy = MagicMock(spec=StrategyV2Base)
        connector = MagicMock(spec=PaperTradeExchange)
        connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
        connector.quantize_order_price.side_effect = lambda trading_pair, price: price
        connector.get_price_by_type.return_value = Decimal("100")
        self.strategy.connectors = {"binance_paper_trade": connector}
        self.strategy.controllers = {"bot-a": self.controller}
        type(self.strategy).current_timestamp = PropertyMock(side_effect=lambda: self.now)
        self.strategy.buy.side_effect = self._record_order_request
        self.strategy.sell.side_effect = self._record_order_request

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
        if bootstrap:
            self._create_l1_pair()
            if tiny_enabled:
                creates = self.step()
                assert len(creates) == 2
                assert all(isinstance(action, CreateExecutorAction) for action in creates)
                self.execute(creates)
                self.refresh()
                self.tiny = {executor.config.tiny.side: executor for executor in self.executors
                             if executor.config.tiny is not None}
                assert set(self.tiny) == {TradeType.BUY, TradeType.SELL}
                for executor in self.tiny.values():
                    executor.control_open_order()
                    self.acknowledge(executor, "open")

    def _record_order_request(self, *args, **kwargs):
        if args:
            names = ("connector_name", "trading_pair", "amount", "order_type", "price", "position_action")
            kwargs = {**dict(zip(names, args)), **kwargs}
        self.order_sequence += 1
        order_id = f"paper-{self.order_sequence}"
        self.order_requests[order_id] = kwargs
        return order_id

    @property
    def executors(self):
        return self.orchestrator.active_executors["bot-a"]

    def refresh(self):
        self.controller.executors_info = [executor.executor_info for executor in self.executors]

    def step(self, now=None, band=None):
        if now is not None:
            self.now = float(now)
        if band is not None:
            self.band = band
        self.refresh()
        return self.controller.tiny_actions_for_l1(
            self.band, Decimal("100"), self.now
        )

    def execute(self, actions):
        # Real action routing and executor construction; background scheduling is replaced by
        # explicit control_task calls so every event ordering remains deterministic.
        with patch.object(PositionExecutor, "get_trading_rules",
                          side_effect=AttributeError("deterministic trading rules")), \
                patch("hummingbot.strategy_v2.runnable_base.safe_ensure_future",
                      side_effect=lambda coroutine: coroutine.close()):
            self.orchestrator.execute_actions(actions)
        for executor in self.executors:
            if not isinstance(executor._sleep, AsyncMock):
                executor._sleep = AsyncMock()
        self.refresh()

    def _l1_config(self, side):
        executor_id = self.band.buy_executor_id if side == TradeType.BUY else self.band.sell_executor_id
        return PositionExecutorConfig(
            id=executor_id,
            timestamp=self.now,
            controller_id="bot-a",
            connector_name="binance_paper_trade",
            trading_pair="BTC-USDT",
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

    def _create_l1_pair(self):
        self.execute([
            CreateExecutorAction(controller_id="bot-a", executor_config=self._l1_config(side))
            for side in (TradeType.BUY, TradeType.SELL)
        ])
        self.l1 = {executor.config.side: executor for executor in self.executors
                   if executor.config.tiny is None}

    def tracked(self, executor, kind):
        return {
            "open": executor._open_order,
            "tp": executor._take_profit_limit_order,
        }[kind]

    def acknowledge(self, executor, kind):
        tracked = self.tracked(executor, kind)
        assert tracked is not None and tracked.order_id in self.order_requests
        order_id = tracked.order_id
        request = self.order_requests[order_id]
        trade_type = executor.config.side if kind == "open" else executor.close_order_side
        event_class = BuyOrderCreatedEvent if trade_type == TradeType.BUY else SellOrderCreatedEvent
        event = event_class(
            timestamp=self.now,
            type=request["order_type"],
            trading_pair=executor.config.trading_pair,
            amount=request["amount"],
            price=request["price"],
            order_id=order_id,
            creation_timestamp=self.now,
            exchange_order_id=f"exchange-{order_id}",
            position=(PositionAction.OPEN if kind == "open" else PositionAction.CLOSE).value,
        )
        executor.process_order_created_event(None, executor.connectors[executor.config.connector_name], event)
        self.refresh()
        return order_id

    def fill(self, executor, kind, amount=None, price=None, trade_id=None):
        tracked = self.tracked(executor, kind)
        assert tracked is not None and tracked.order is not None
        order_id = tracked.order_id
        request = self.order_requests[order_id]
        trade_type = executor.config.side if kind == "open" else executor.close_order_side
        fill_price = request["price"] if price is None else Decimal(price)
        event = OrderFilledEvent(
            timestamp=self.now,
            order_id=order_id,
            trading_pair=executor.config.trading_pair,
            trade_type=trade_type,
            order_type=request["order_type"],
            price=fill_price,
            amount=request["amount"] if amount is None else Decimal(amount),
            trade_fee=AddedToCostTradeFee(),
            exchange_trade_id=trade_id or f"fill-{order_id}",
            exchange_order_id=f"exchange-{order_id}",
            position=(PositionAction.OPEN if kind == "open" else PositionAction.CLOSE).value,
        )
        executor.process_order_filled_event(None, executor.connectors[executor.config.connector_name], event)
        self.refresh()

    def cancel(self, executor, kind):
        tracked = self.tracked(executor, kind)
        assert tracked is not None
        executor.process_order_canceled_event(
            None,
            executor.connectors[executor.config.connector_name],
            OrderCancelledEvent(timestamp=self.now, order_id=tracked.order_id),
        )
        self.refresh()

    def complete(self, executor, kind):
        tracked = self.tracked(executor, kind)
        assert tracked is not None
        executor.process_order_completed_event(None, executor.connectors[executor.config.connector_name], SimpleNamespace(
            timestamp=self.now,
            order_id=tracked.order_id,
            exchange_order_id=f"exchange-{tracked.order_id}",
            base_asset_amount=tracked.order.executed_amount_base,
        ))
        self.refresh()

    def finish_entries(self):
        actions = self.step(self.now + 1)
        assert {type(action) for action in actions} == {FinishTinyEntryAction}
        assert {action.executor_id for action in actions} == {e.config.id for e in self.tiny.values()}
        self.execute(actions)
        for executor in self.tiny.values():
            if executor._open_order is not None and executor._open_order.order.is_open:
                self.cancel(executor, "open")
        for executor in self.tiny.values():
            asyncio.run(executor.control_task())
            if executor._tiny_filled_amount > 0:
                tp_id = self.acknowledge(executor, "tp")
                assert executor._paper_trade_orders[tp_id].current_state == OrderState.OPEN
            else:
                assert executor.status == RunnableStatus.TERMINATED
                assert executor.close_type == CloseType.COMPLETED
        self.refresh()
        return actions

    def close_tp(self, executor):
        order_id = executor._take_profit_limit_order.order_id
        self.fill(executor, "tp", trade_id=f"close-{order_id}")
        self.complete(executor, "tp")
        asyncio.run(executor.control_task())
        assert executor._paper_trade_orders[order_id].current_state == OrderState.FILLED
        assert executor.status == RunnableStatus.TERMINATED
        assert executor.close_type == CloseType.TAKE_PROFIT

    def fill_parent_and_place_tp(self):
        parent = self.l1[self.tiny_side]
        parent.control_open_order()
        entry_id = self.acknowledge(parent, "open")
        self.fill(parent, "open", trade_id="l1-entry-fill")
        parent.place_take_profit_limit_order(
            amount=Decimal("0.8"), price=Decimal("110") if self.tiny_side == TradeType.BUY else Decimal("90")
        )
        tp_id = self.acknowledge(parent, "tp")
        assert entry_id != tp_id
        return parent, tp_id

    def run_merge_until_acknowledged(self):
        parent, original_parent_tp = self.fill_parent_and_place_tp()
        source = self.tiny[self.tiny_side]
        self.fill(source, "open", amount="0.04", trade_id="tiny-entry-fill")
        self.finish_entries()
        tiny_tp = source._take_profit_limit_order.order_id
        original_parent_price = self.order_requests[original_parent_tp]["price"]

        prepare = self.step(self.now + 1)
        assert len(prepare) == 1 and isinstance(prepare[0], PrepareTinyMergeAction)
        self.execute(prepare)
        assert source._paper_trade_orders[tiny_tp].current_state == OrderState.OPEN
        self.cancel(source, "tp")
        assert source._tiny_merge_ready
        assert source._tiny_merge_remaining_amount == Decimal("0.04")

        merge = self.step(self.now + 1)
        assert len(merge) == 1 and isinstance(merge[0], MergeTinyPositionAction)
        self.execute(merge)
        self.cancel(parent, "tp")
        merged_tp = parent._take_profit_limit_order.order_id
        assert merged_tp != original_parent_tp
        self.acknowledge(parent, "tp")
        return source, parent, tiny_tp, original_parent_tp, merged_tp, original_parent_price


def test_paper_tiny_buy_tp_waits_for_new_generation_and_cooldown():
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY)
    source = scenario.tiny[TradeType.BUY]
    scenario.fill(source, "open", amount="0.2", trade_id="buy-entry")
    scenario.finish_entries()
    tp_id = source._take_profit_limit_order.order_id
    tp_request = scenario.order_requests[tp_id]
    assert tp_request["amount"] == Decimal("0.2")
    assert tp_request["price"] == Decimal("99.9") * Decimal("1.004")
    assert tp_request["order_type"] == OrderType.LIMIT
    assert scenario.step(scenario.now + 1) == []
    assert scenario.controller._tiny_coordinator.state == TinyState.TP_ACTIVE

    scenario.close_tp(source)
    assert scenario.step(scenario.now + 1) == []
    coordinator = scenario.controller._tiny_coordinator
    assert coordinator.state == TinyState.TP_WAIT_REFRESH
    assert coordinator.cooldown_until == scenario.now + 60
    old_ids = set(scenario.order_requests)

    next_band = TinyBand(2, "l1-buy-2", "l1-sell-2", Decimal("98"), Decimal("102"))
    assert scenario.step(coordinator.cooldown_until - 0.01, next_band) == []
    assert set(scenario.order_requests) == old_ids
    created = scenario.step(coordinator.cooldown_until, next_band)
    assert len(created) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in created)
    scenario.execute(created)
    new_tiny = [executor for executor in scenario.executors
                if executor.config.tiny is not None and executor.config.tiny.parent_l1_generation == 2]
    assert len(new_tiny) == 2
    for executor in new_tiny:
        executor.control_open_order()
        order_id = scenario.acknowledge(executor, "open")
        assert order_id not in old_ids
        assert executor._paper_trade_orders[order_id].current_state == OrderState.OPEN


def test_paper_tiny_sell_mirrors_tp_side_price_and_cooldown():
    scenario = PaperTinyScenario(tiny_side=TradeType.SELL)
    source = scenario.tiny[TradeType.SELL]
    scenario.fill(source, "open", amount="0.3", trade_id="sell-entry")
    scenario.finish_entries()
    tp_id = source._take_profit_limit_order.order_id
    request = scenario.order_requests[tp_id]
    assert source._paper_trade_orders[tp_id].trade_type == TradeType.BUY
    assert request["amount"] == Decimal("0.3")
    assert request["price"] == Decimal("100.1") * Decimal("0.996")

    scenario.close_tp(source)
    scenario.step(scenario.now + 1)
    coordinator = scenario.controller._tiny_coordinator
    assert coordinator.state == TinyState.TP_WAIT_REFRESH
    next_band = TinyBand(2, "l1-buy-2", "l1-sell-2", Decimal("98"), Decimal("102"))
    assert scenario.step(coordinator.cooldown_until - 0.01, next_band) == []
    assert len(scenario.step(coordinator.cooldown_until, next_band)) == 2


def test_paper_tp_inside_l1_is_retained_with_same_order_id():
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY)
    scenario.fill_parent_and_place_tp()
    source = scenario.tiny[TradeType.BUY]
    scenario.fill(source, "open", amount="0.2", trade_id="retained-entry")
    scenario.finish_entries()
    tp_id = source._take_profit_limit_order.order_id
    assert Decimal("98") < scenario.order_requests[tp_id]["price"] < Decimal("102")
    scenario.strategy.cancel.reset_mock()

    assert scenario.step(scenario.now + 1) == []

    assert scenario.controller._tiny_coordinator.state == TinyState.TP_ACTIVE
    assert source._take_profit_limit_order.order_id == tp_id
    assert source._paper_trade_orders[tp_id].current_state == OrderState.OPEN
    scenario.strategy.cancel.assert_not_called()


def test_paper_outside_tp_does_not_merge_when_parent_never_filled():
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY, tiny_tp_outside_l1=True)
    source = scenario.tiny[TradeType.BUY]
    scenario.fill(source, "open", amount="0.04", trade_id="unfilled-parent-entry")
    scenario.finish_entries()
    tp_id = source._take_profit_limit_order.order_id
    assert scenario.order_requests[tp_id]["price"] > Decimal("102")
    scenario.strategy.cancel.reset_mock()

    assert scenario.step(scenario.now + 1) == []

    assert scenario.controller._tiny_coordinator.state == TinyState.TP_ACTIVE
    assert source._take_profit_limit_order.order_id == tp_id
    assert source._paper_trade_orders[tp_id].current_state == OrderState.OPEN
    scenario.strategy.cancel.assert_not_called()
    assert scenario.l1[TradeType.BUY]._take_profit_limit_order is None


def test_paper_dual_exit_waits_for_both_actual_tp_orders():
    scenario = PaperTinyScenario()
    buy = scenario.tiny[TradeType.BUY]
    sell = scenario.tiny[TradeType.SELL]
    scenario.fill(buy, "open", amount="0.2", trade_id="dual-buy-entry")
    scenario.fill(sell, "open", amount="0.3", trade_id="dual-sell-entry")
    scenario.finish_entries()
    buy_tp = buy._take_profit_limit_order.order_id
    sell_tp = sell._take_profit_limit_order.order_id
    assert buy_tp != sell_tp
    assert scenario.order_requests[buy_tp]["amount"] == Decimal("0.2")
    assert scenario.order_requests[sell_tp]["amount"] == Decimal("0.3")
    assert scenario.step(scenario.now + 1) == []
    assert scenario.controller._tiny_coordinator.state == TinyState.DUAL_EXIT

    scenario.close_tp(buy)
    assert scenario.step(scenario.now + 1) == []
    assert scenario.controller._tiny_coordinator.state == TinyState.DUAL_EXIT
    assert sell._paper_trade_orders[sell_tp].current_state == OrderState.OPEN

    scenario.close_tp(sell)
    assert scenario.step(scenario.now + 1) == []
    assert scenario.controller._tiny_coordinator.state == TinyState.TP_WAIT_REFRESH
    assert buy.close_filled_amount == Decimal("0.2")
    assert sell.close_filled_amount == Decimal("0.3")


def test_paper_merge_preserves_l1_price_and_exact_remaining_conservation():
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY, tiny_tp_outside_l1=True)
    source, parent, tiny_tp, original_tp, merged_tp, original_price = scenario.run_merge_until_acknowledged()
    merged_request = scenario.order_requests[merged_tp]
    assert original_price == Decimal("110")
    assert merged_request["price"] == original_price
    assert merged_request["amount"] == Decimal("0.84")
    assert parent._paper_trade_orders[original_tp].current_state == OrderState.CANCELED
    assert source._paper_trade_orders[tiny_tp].current_state == OrderState.CANCELED
    assert parent._paper_trade_orders[merged_tp].current_state == OrderState.OPEN

    finalize = scenario.step(scenario.now + 1)
    assert finalize == [FinalizeTinyMergeAction(
        controller_id="bot-a", executor_id=source.config.id,
        cycle_id=source.config.tiny.cycle_id, merge_id=scenario.controller._tiny_coordinator.merge_id,
    )]
    scenario.execute(finalize)
    assert source.status == RunnableStatus.TERMINATED
    assert source.close_type == CloseType.COMPLETED
    assert source._take_profit_limit_order is None
    assert parent._take_profit_limit_order.order_id == merged_tp
    assert parent.amount_to_close == Decimal("0.84")
    assert sum(lot.remaining_amount for lot in parent.merged_exit_lots.values()) == Decimal("0.84")
    assert parent.merged_exit_lots[parent.config.id].remaining_amount == Decimal("0.8")
    assert parent.merged_exit_lots[source.config.id].remaining_amount == Decimal("0.04")
    scenario.step(scenario.now + 1)
    assert scenario.controller._tiny_coordinator.state == TinyState.MERGED


def test_paper_merge_in_progress_restart_finalizes_without_duplicate_order():
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY, tiny_tp_outside_l1=True)
    source, parent, _, _, merged_tp, original_price = scenario.run_merge_until_acknowledged()
    records = {executor.config.id: executor.snapshot_recovery_state() for executor in (source, parent)}
    configs = {executor.config.id: executor.config for executor in (source, parent)}
    tiny_state = scenario.controller.snapshot_tiny_state()

    restarted = PaperTinyScenario(
        tiny_side=TradeType.BUY, tiny_tp_outside_l1=True, bootstrap=False
    )
    restarted.order_sequence = 1000
    restarted.controller.restore_tiny_state(tiny_state)
    restarted.band = scenario.band
    for executor_id in (source.config.id, parent.config.id):
        with patch.object(PositionExecutor, "get_trading_rules",
                          side_effect=AttributeError("deterministic trading rules")):
            restored = PositionExecutor(restarted.strategy, configs[executor_id])
        restored._sleep = AsyncMock()
        restored.restore_recovery_state(records[executor_id], snapshots_for(records[executor_id]))
        restarted.orchestrator.active_executors["bot-a"].append(restored)
    restarted.refresh()
    restored_source = next(e for e in restarted.executors if e.config.id == source.config.id)
    restored_parent = next(e for e in restarted.executors if e.config.id == parent.config.id)
    assert restored_parent._take_profit_limit_order.order_id == merged_tp
    assert restored_parent._take_profit_limit_order.order.current_state == OrderState.OPEN
    assert restored_parent.amount_to_close == Decimal("0.84")
    request_count = len(restarted.order_requests)

    finalize = restarted.step(restarted.now + 1)
    assert len(finalize) == 1 and isinstance(finalize[0], FinalizeTinyMergeAction)
    restarted.execute(finalize)
    restarted.step(restarted.now + 1)

    assert restored_source.status == RunnableStatus.TERMINATED
    assert restored_source.close_type == CloseType.COMPLETED
    assert restarted.controller._tiny_coordinator.state == TinyState.MERGED
    assert restored_parent._take_profit_limit_order.order_id == merged_tp
    assert restored_parent._take_profit_limit_order.price == original_price
    assert restored_parent.amount_to_close == Decimal("0.84")
    assert len(restarted.order_requests) == request_count
    restarted.strategy.sell.assert_not_called()
    restarted.strategy.buy.assert_not_called()


def test_paper_disabled_tiny_preserves_l1_baseline_without_tiny_orders():
    scenario = PaperTinyScenario(tiny_enabled=False)
    assert scenario.step() == []
    assert scenario.controller._tiny_coordinator.state == TinyState.WAIT_L1
    assert len(scenario.executors) == 2
    assert all(executor.config.tiny is None for executor in scenario.executors)

    for executor in scenario.executors:
        executor.control_open_order()
        order_id = scenario.acknowledge(executor, "open")
        assert executor._paper_trade_orders[order_id].current_state == OrderState.OPEN
        assert scenario.order_requests[order_id]["amount"] == Decimal("0.8")
    assert len(scenario.order_requests) == 2
    assert not any(executor.config.tiny is not None for executor in scenario.executors)


def recovered_snapshot_with_status(snapshot, status):
    return RecoveredOrderSnapshot(**{**snapshot.__dict__, "status": status})


def paper_restore_case(open_status="OPEN", open_filled="0", tiny=False,
                       entry_net_filled="1", tp_status="OPEN", tp_filled="0"):
    if tiny:
        scenario = PaperTinyScenario(tiny_side=TradeType.BUY)
        original = scenario.tiny[TradeType.BUY]
        scenario.fill(original, "open", amount=entry_net_filled, trade_id="recovery-entry")
        scenario.finish_entries()
        if Decimal(tp_filled) > 0:
            scenario.fill(original, "tp", amount=tp_filled, trade_id="recovery-tp-fill")
    else:
        original = make_executor()
        create_open_order(original)
        if Decimal(open_filled) > 0:
            fill_entry(original, open_filled, "100", "recovery-entry")

    record = original.snapshot_recovery_state()
    snapshots = snapshots_for(record)
    if not tiny:
        order_id = record["open_order"]["client_order_id"]
        snapshots[order_id] = recovered_snapshot_with_status(snapshots[order_id], open_status)
    else:
        order_id = record["take_profit_order"]["client_order_id"]
        snapshots[order_id] = recovered_snapshot_with_status(snapshots[order_id], tp_status)

    restored = make_executor(id=original.config.id)
    restored.config = original.config
    restored._sleep = AsyncMock()
    connector = restored.connectors[restored.config.connector_name]
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
    connector.quantize_order_price.side_effect = lambda trading_pair, price: price
    connector.get_price_by_type.return_value = Decimal("100")
    restored._strategy.sell.return_value = "renewed-tp"
    return restored, record, snapshots


def test_paper_cancelled_unfilled_entry_can_be_recreated():
    executor, record, snapshots = paper_restore_case(open_status="CANCELED", open_filled="0")

    ExecutorRuntimeRestorer.restore(executor, record, snapshots)

    assert executor._open_order is None
    executor._strategy.buy.assert_not_called()
    executor.control_open_order()
    assert executor._open_order is not None
    executor._strategy.buy.assert_called_once()


def test_paper_cancelled_partial_entry_is_not_recreated():
    executor, record, snapshots = paper_restore_case(open_status="CANCELED", open_filled="0.4")

    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    executor.control_open_order()

    assert executor._open_order is not None
    assert executor._open_order.executed_amount_base == Decimal("0.4")
    executor._strategy.buy.assert_not_called()


def test_paper_cancelled_tiny_tp_renews_only_remaining_amount():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )

    ExecutorRuntimeRestorer.restore(executor, record, snapshots)

    assert executor._take_profit_limit_order is None
    assert executor._failed_orders[-1].executed_amount_base == Decimal("0.25")
    assert executor._failed_orders[-1].order.order_fills["recovery-tp-fill"].fill_base_amount == Decimal("0.25")
    assert executor.amount_to_close == Decimal("0.75")
    assert executor.status == RunnableStatus.RUNNING
    executor._strategy.sell.assert_not_called()

    executor.control_take_profit()

    tracked = executor._take_profit_limit_order
    assert tracked is not None
    sell_call = executor._strategy.sell.call_args
    request = dict(zip(
        ("connector_name", "trading_pair", "amount", "order_type", "price", "position_action"),
        sell_call.args,
    ), **sell_call.kwargs)
    assert request["amount"] == Decimal("0.75")
    executor.process_order_created_event(None, executor.connectors[executor.config.connector_name],
                                         SellOrderCreatedEvent(
        timestamp=100.0,
        type=request["order_type"],
        trading_pair=executor.config.trading_pair,
        amount=request["amount"],
        price=request["price"],
        order_id=tracked.order_id,
        creation_timestamp=100.0,
        exchange_order_id="exchange-renewed-tp",
        position=PositionAction.CLOSE.value,
    ))
    assert tracked.order.amount == Decimal("0.75")
    executor._strategy.sell.assert_called_once()


def test_paper_cancelled_tiny_tp_rejects_broken_fill_conservation():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    record["take_profit_order"]["aggregate_baseline"] = {
        "filled_base": "0.1",
        "filled_quote": "10",
        "fees_quote": "0",
        "trade_ids": [],
    }

    with pytest.raises(RecoveryBlocked, match="conservation"):
        ExecutorRuntimeRestorer.restore(executor, record, snapshots)


@pytest.mark.parametrize("guard", ["merge_pending", "reconciliation_required"])
def test_paper_cancelled_tiny_tp_does_not_renew_when_merge_guarded(guard):
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    if guard == "merge_pending":
        record["tiny_runtime"].update({
            "merge_pending": True,
            "merge_id": "merge-1",
            "merge_order_id": record["take_profit_order"]["client_order_id"],
        })
    else:
        record["tiny_runtime"]["reconciliation_required"] = True
        record["tiny_merge_reconciliation_required"] = True

    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    executor.control_barriers()

    assert executor._take_profit_limit_order is None
    assert executor._failed_orders == []
    executor._strategy.sell.assert_not_called()


def test_paper_filled_tiny_tp_does_not_enter_cancelled_renewal():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="FILLED", tp_filled="1"
    )

    ExecutorRuntimeRestorer.restore(executor, record, snapshots)

    assert executor._take_profit_limit_order is None
    assert executor._close_order.executed_amount_base == Decimal("1")
    assert executor.close_type == CloseType.TAKE_PROFIT
    assert executor.status == RunnableStatus.SHUTTING_DOWN
    assert executor._failed_orders == []
    executor._strategy.sell.assert_not_called()


def test_real_binance_cancelled_tiny_tp_remains_position_hold():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    executor.config = executor.config.model_copy(update={"connector_name": "binance"})
    record["executor_config"]["connector_name"] = "binance"

    ExecutorRuntimeRestorer.restore(executor, record, snapshots)

    assert executor._take_profit_limit_order is None
    assert executor.close_type == CloseType.POSITION_HOLD
    assert executor.status == RunnableStatus.SHUTTING_DOWN
    assert executor._failed_orders == []
    executor._strategy.sell.assert_not_called()


def test_paper_started_executor_stays_blocked_until_all_recoveries_succeed():
    _, first_record, first_snapshots = paper_restore_case(
        open_status="CANCELED", open_filled="0"
    )
    _, second_record, second_snapshots = paper_restore_case(
        open_status="CANCELED", open_filled="0"
    )
    first_record["executor_id"] = "paper-first"
    first_record["executor_config"]["id"] = "paper-first"
    second_record["executor_config"]["id"] = "paper-second"
    # The real restorer rejects the second executor after the first has already started.
    second_record["executor_id"] = "paper-second-mismatch"

    scenario = PaperTinyScenario(bootstrap=False)
    controller = scenario.controller
    controller.recovery_state = "RESTORING"
    controller._recovery_pending = {
        "paper-first": {"record": first_record, "snapshots": first_snapshots},
        "paper-second": {"record": second_record, "snapshots": second_snapshots},
    }
    actions = [
        CreateExecutorAction(
            controller_id="bot-a",
            executor_config=PositionExecutorConfig(**record["executor_config"]),
        )
        for record in (first_record, second_record)
    ]

    scenario.execute(actions)

    assert controller.recovery_state == "BLOCKED"
    assert len(scenario.executors) == 1
    started = scenario.executors[0]
    assert started.config.id == "paper-first"
    assert started.status == RunnableStatus.RUNNING
    assert started._open_order is None
    scenario.strategy.buy.reset_mock()
    scenario.strategy.sell.reset_mock()

    asyncio.run(started.control_task())

    scenario.strategy.buy.assert_not_called()
    scenario.strategy.sell.assert_not_called()
    assert started._open_order is None

    controller.recovery_state = "READY"
    asyncio.run(started.control_task())

    scenario.strategy.buy.assert_called_once()
    scenario.strategy.sell.assert_not_called()
    assert started._open_order is not None


async def run_control_loop_for_one_tick(executor, coroutine):
    async def stop_after_tick(_):
        executor.terminated.set()

    with patch("hummingbot.strategy_v2.executors.executor_base.asyncio.sleep",
               side_effect=stop_after_tick):
        await coroutine


async def run_real_start_for_one_tick(executor):
    executor._strategy.controllers = {
        executor.config.controller_id: SimpleNamespace(recovery_state="READY")
    }
    executor.validate_sufficient_balance = AsyncMock()
    scheduled = []
    with patch("hummingbot.strategy_v2.runnable_base.safe_ensure_future",
               side_effect=scheduled.append):
        executor.start()

    assert len(scheduled) == 1
    await run_control_loop_for_one_tick(executor, scheduled[0])


def test_paper_recovered_running_tp_start_schedules_control_loop():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    assert executor.status == RunnableStatus.RUNNING

    asyncio.run(run_real_start_for_one_tick(executor))

    assert executor.status == RunnableStatus.RUNNING
    assert executor._paper_recovery_resume_status is None
    executor._strategy.sell.assert_called_once()
    assert executor._strategy.sell.call_args.args[2] == Decimal("0.75")


def test_paper_recovered_shutting_down_tp_start_runs_shutdown():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="FILLED", tp_filled="1"
    )
    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    assert executor.status == RunnableStatus.SHUTTING_DOWN

    asyncio.run(run_real_start_for_one_tick(executor))

    assert executor.status == RunnableStatus.TERMINATED
    assert executor.close_type == CloseType.TAKE_PROFIT
    assert executor._paper_recovery_resume_status is None
    executor._strategy.sell.assert_not_called()
    executor._strategy.buy.assert_not_called()


def test_paper_recovered_start_is_idempotent_before_and_after_on_start():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    executor._strategy.controllers = {
        executor.config.controller_id: SimpleNamespace(recovery_state="READY")
    }
    executor.validate_sufficient_balance = AsyncMock()

    async def scenario():
        scheduled = []
        consumed = False
        try:
            with patch("hummingbot.strategy_v2.runnable_base.safe_ensure_future",
                       side_effect=scheduled.append):
                executor.start()
                executor.start()
            assert len(scheduled) == 1

            await run_control_loop_for_one_tick(executor, scheduled[0])
            consumed = True
            with patch("hummingbot.strategy_v2.runnable_base.safe_ensure_future",
                       side_effect=scheduled.append):
                executor.start()
            assert len(scheduled) == 1
        finally:
            if not consumed:
                for coroutine in scheduled:
                    coroutine.close()

    asyncio.run(scenario())

    assert executor.status == RunnableStatus.RUNNING
    assert executor._paper_recovery_resume_status is None
    executor._strategy.sell.assert_called_once()


def test_paper_recovery_resume_does_not_revive_terminated_on_start():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    executor._strategy.controllers = {
        executor.config.controller_id: SimpleNamespace(recovery_state="READY")
    }

    async def terminate_during_balance_check():
        executor.close_type = CloseType.INSUFFICIENT_BALANCE
        executor.stop()

    executor.validate_sufficient_balance = AsyncMock(side_effect=terminate_during_balance_check)

    async def scenario():
        scheduled = []
        with patch("hummingbot.strategy_v2.runnable_base.safe_ensure_future",
                   side_effect=scheduled.append):
            executor.start()
        assert len(scheduled) == 1
        await run_control_loop_for_one_tick(executor, scheduled[0])

    asyncio.run(scenario())

    assert executor.status == RunnableStatus.TERMINATED
    assert executor.close_type == CloseType.INSUFFICIENT_BALANCE
    assert executor.terminated.is_set()
    assert executor._paper_recovery_resume_status is None
    executor._strategy.sell.assert_not_called()
    executor._strategy.buy.assert_not_called()


def test_ready_prepare_merge_persists_pre_dispatch_checkpoint_before_action(tmp_path):
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY, tiny_tp_outside_l1=True)
    controller = scenario.controller
    controller.recovery_state = "READY"
    del controller.persist_recovery_snapshots
    store = ExecutorRecoveryStore("bot-a", tmp_path / "runtime")
    controller._recovery_coordinator = SimpleNamespace(store=store)
    controller._recovery_last_snapshots = None

    parent, _ = scenario.fill_parent_and_place_tp()
    source = scenario.tiny[TradeType.BUY]
    scenario.fill(source, "open", amount="0.04", trade_id="pre-dispatch-entry")
    scenario.finish_entries()
    prepare = scenario.step(scenario.now + 1)

    assert len(prepare) == 1 and isinstance(prepare[0], PrepareTinyMergeAction)
    assert controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING
    assert controller._tiny_merge_action_sent is None
    assert source._tiny_merge_id is None
    assert not source._tiny_merge_pending
    assert parent._pending_l1_merge is None
    assert not parent._applied_tiny_merge_ids

    scenario.execute(prepare)

    assert controller.recovery_state == "READY"
    assert source._tiny_merge_pending
    assert source._tiny_merge_id == prepare[0].merge_id
    saved = store.load()
    assert saved["tiny_state"]["merge_dispatch"]["action"] is None
    saved_source = next(
        record for record in saved["executors"] if record["executor_id"] == source.config.id
    )
    assert saved_source["tiny_runtime"]["merge_id"] is None
    assert saved_source["tiny_runtime"]["merge_pending"] is False


def test_pre_dispatch_restart_renews_tp_and_restarts_exact_merge(tmp_path):
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY, tiny_tp_outside_l1=True)
    controller = scenario.controller
    controller.recovery_state = "READY"
    del controller.persist_recovery_snapshots
    store = ExecutorRecoveryStore("bot-a", tmp_path / "runtime")
    controller._recovery_coordinator = SimpleNamespace(store=store)
    controller._recovery_last_snapshots = None
    scenario.fill_parent_and_place_tp()
    original_source = scenario.tiny[TradeType.BUY]
    scenario.fill(original_source, "open", amount="0.04", trade_id="pre-dispatch-restart-entry")
    scenario.finish_entries()
    original_prepare = scenario.step(scenario.now + 1)
    assert len(original_prepare) == 1 and isinstance(original_prepare[0], PrepareTinyMergeAction)
    old_merge_id = original_prepare[0].merge_id
    controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    saved = store.load()

    restarted = PaperTinyScenario(
        tiny_side=TradeType.BUY, tiny_tp_outside_l1=True, bootstrap=False
    )
    restarted.order_sequence = 1000
    restarted.band = scenario.band
    restarted.controller.restore_tiny_state(saved["tiny_state"], saved["executors"])
    records = {
        record["executor_id"]: record
        for record in saved["executors"]
        if record["executor_id"] in {original_source.config.id, scenario.l1[TradeType.BUY].config.id}
    }
    pending = {}
    for executor_id, record in records.items():
        snapshots = snapshots_for(record)
        if executor_id == original_source.config.id:
            tp_id = record["take_profit_order"]["client_order_id"]
            snapshots[tp_id] = recovered_snapshot_with_status(snapshots[tp_id], "CANCELED")
        pending[executor_id] = {"record": record, "snapshots": snapshots}
    restarted.controller.recovery_state = "RESTORING"
    restarted.controller._recovery_pending = pending
    restarted.execute([
        CreateExecutorAction(
            controller_id="bot-a",
            executor_config=PositionExecutorConfig(**record["executor_config"]),
        )
        for record in records.values()
    ])

    assert restarted.controller.recovery_state == "READY"
    source = next(e for e in restarted.executors if e.config.id == original_source.config.id)
    parent = next(e for e in restarted.executors if e.config.id == scenario.l1[TradeType.BUY].config.id)
    old_tp_id = records[source.config.id]["take_profit_order"]["client_order_id"]
    asyncio.run(source.control_task())
    renewed_tp_id = restarted.acknowledge(source, "tp")
    assert renewed_tp_id != old_tp_id
    assert source.amount_to_close == Decimal("0.04")

    prepare = restarted.step(restarted.now + 1)

    assert restarted.controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING
    assert restarted.controller._tiny_coordinator.state != TinyState.RECONCILE
    assert len(prepare) == 1 and isinstance(prepare[0], PrepareTinyMergeAction)
    assert prepare[0].merge_id != old_merge_id
    assert prepare[0].cycle_id == original_prepare[0].cycle_id
    assert not any(isinstance(action, CreateExecutorAction) for action in prepare)
    assert len(restarted.executors) == 2

    restarted.execute(prepare)
    assert source._tiny_merge_pending
    restarted.cancel(source, "tp")
    assert source._tiny_merge_ready
    merge = restarted.step(restarted.now + 1)
    assert len(merge) == 1 and isinstance(merge[0], MergeTinyPositionAction)
    restarted.execute(merge)
    restarted.cancel(parent, "tp")
    restarted.acknowledge(parent, "tp")
    finalize = restarted.step(restarted.now + 1)
    assert len(finalize) == 1 and isinstance(finalize[0], FinalizeTinyMergeAction)
    restarted.execute(finalize)
    assert restarted.step(restarted.now + 1) == []

    new_merge_id = prepare[0].merge_id
    assert source.status == RunnableStatus.TERMINATED
    assert source.close_type == CloseType.COMPLETED
    assert parent.amount_to_close == Decimal("0.84")
    assert parent.merged_exit_lots[parent.config.id].remaining_amount == Decimal("0.8")
    assert parent.merged_exit_lots[source.config.id].remaining_amount == Decimal("0.04")
    assert new_merge_id in parent._applied_tiny_merge_ids
    assert old_merge_id not in parent._applied_tiny_merge_ids
    assert old_merge_id not in restarted.controller._tiny_coordinator.applied_merge_ids


def test_prepared_but_not_dispatched_restart_preserves_merge_identity(tmp_path):
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY, tiny_tp_outside_l1=True)
    controller = scenario.controller
    controller.recovery_state = "READY"
    del controller.persist_recovery_snapshots
    store = ExecutorRecoveryStore("bot-a", tmp_path / "runtime")
    controller._recovery_coordinator = SimpleNamespace(store=store)
    controller._recovery_last_snapshots = None
    scenario.fill_parent_and_place_tp()
    original_source = scenario.tiny[TradeType.BUY]
    scenario.fill(original_source, "open", amount="0.04", trade_id="prepared-restart-entry")
    scenario.finish_entries()
    prepare = scenario.step(scenario.now + 1)
    merge_id = prepare[0].merge_id
    scenario.execute(prepare)
    assert original_source._tiny_merge_pending
    scenario.cancel(original_source, "tp")
    assert original_source._tiny_merge_ready
    assert controller._tiny_merge_action_sent is None
    controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    saved = store.load()
    assert saved["tiny_state"]["merge_dispatch"] == {
        "action": None, "finalize": None, "restore": None
    }

    restarted = PaperTinyScenario(
        tiny_side=TradeType.BUY, tiny_tp_outside_l1=True, bootstrap=False
    )
    restarted.order_sequence = 2000
    restarted.band = scenario.band
    restarted.controller.restore_tiny_state(saved["tiny_state"], saved["executors"])
    records = {
        record["executor_id"]: record
        for record in saved["executors"]
        if record["executor_id"] in {original_source.config.id, scenario.l1[TradeType.BUY].config.id}
    }
    restarted.controller.recovery_state = "RESTORING"
    restarted.controller._recovery_pending = {
        executor_id: {"record": record, "snapshots": snapshots_for(record)}
        for executor_id, record in records.items()
    }
    restarted.execute([
        CreateExecutorAction(
            controller_id="bot-a",
            executor_config=PositionExecutorConfig(**record["executor_config"]),
        )
        for record in records.values()
    ])

    coordinator = restarted.controller._tiny_coordinator
    assert coordinator.state == TinyState.MERGE_CANCELLING
    assert coordinator.merge_id == merge_id
    assert coordinator.merge_source_executor_id == original_source.config.id
    source = next(e for e in restarted.executors if e.config.id == original_source.config.id)
    parent = next(e for e in restarted.executors if e.config.id == scenario.l1[TradeType.BUY].config.id)

    merge = restarted.step(restarted.now + 1)

    assert len(merge) == 1 and isinstance(merge[0], MergeTinyPositionAction)
    assert merge[0].merge_id == merge_id
    restarted.execute(merge)
    restarted.cancel(parent, "tp")
    restarted.acknowledge(parent, "tp")
    finalize = restarted.step(restarted.now + 1)
    assert len(finalize) == 1 and isinstance(finalize[0], FinalizeTinyMergeAction)
    assert finalize[0].merge_id == merge_id
    restarted.execute(finalize)
    assert restarted.step(restarted.now + 1) == []
    assert source.status == RunnableStatus.TERMINATED
    assert parent.amount_to_close == Decimal("0.84")
    assert merge_id in parent._applied_tiny_merge_ids
    assert len(restarted.executors) == 2


def ready_completed_cycle_handoff(tmp_path, fill_amount="0.2"):
    scenario = PaperTinyScenario(tiny_side=TradeType.BUY)
    controller = scenario.controller
    controller.recovery_state = "READY"
    del controller.persist_recovery_snapshots
    store = ExecutorRecoveryStore("bot-a", tmp_path / "runtime")
    controller._recovery_coordinator = SimpleNamespace(store=store)
    controller._recovery_last_snapshots = None

    source = scenario.tiny[TradeType.BUY]
    scenario.fill(source, "open", amount=fill_amount, trade_id="handoff-old-entry")
    scenario.finish_entries()
    scenario.close_tp(source)
    assert scenario.step(scenario.now + 1) == []
    coordinator = controller._tiny_coordinator
    assert coordinator.state == TinyState.TP_WAIT_REFRESH
    old_cycle = coordinator.cycle_id
    next_band = TinyBand(
        2, "l1-buy-2", "l1-sell-2", Decimal("98"), Decimal("102")
    )
    creates = scenario.step(coordinator.cooldown_until, next_band)
    assert len(creates) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in creates)
    assert coordinator.state == TinyState.ENTRY_ACTIVE
    assert coordinator.cycle_id != old_cycle
    assert all(
        executor.config.tiny.cycle_id == old_cycle
        for executor in scenario.executors if executor.config.tiny is not None
    )
    return scenario, creates, next_band, old_cycle


def test_ready_persist_allows_retired_cycle_before_new_create(tmp_path):
    scenario, creates, _, old_cycle = ready_completed_cycle_handoff(tmp_path)
    previous_order_requests = set(scenario.order_requests)

    scenario.execute(creates)

    controller = scenario.controller
    coordinator = controller._tiny_coordinator
    assert controller.recovery_state == "READY"
    new_tiny = [
        executor for executor in scenario.executors
        if executor.config.tiny is not None
        and executor.config.tiny.parent_l1_generation == 2
    ]
    assert len(new_tiny) == 2
    assert all(executor.config.tiny.cycle_id == coordinator.cycle_id for executor in new_tiny)
    assert set(scenario.order_requests) == previous_order_requests

    # Persist once more after both Create actions so the final mixed-cycle
    # snapshot contains both new executors without changing production ordering.
    controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    saved = controller._recovery_coordinator.store.load()
    saved_tiny = [
        record for record in saved["executors"]
        if record["executor_config"].get("tiny") is not None
    ]
    assert len(saved_tiny) == 4
    assert {record["executor_config"]["tiny"]["cycle_id"] for record in saved_tiny} == {
        old_cycle, coordinator.cycle_id
    }
    assert saved["tiny_state"]["state"] == "ENTRY_ACTIVE"
    assert saved["tiny_state"]["cycle_id"] == coordinator.cycle_id


def test_entry_active_crash_without_new_executors_retries_same_band(tmp_path):
    scenario, _, band, old_cycle = ready_completed_cycle_handoff(tmp_path)
    controller = scenario.controller
    coordinator = controller._tiny_coordinator
    crashed_cycle = coordinator.cycle_id
    controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    saved = controller._recovery_coordinator.store.load()
    assert saved["tiny_state"]["state"] == "ENTRY_ACTIVE"
    assert saved["tiny_state"]["not_before_generation"] == band.generation
    assert all(
        record["executor_config"]["tiny"]["cycle_id"] == old_cycle
        for record in saved["executors"]
        if record["executor_config"].get("tiny") is not None
    )

    restarted = PaperTinyScenario(tiny_side=TradeType.BUY, bootstrap=False)
    restarted.band = band
    restarted.now = saved["updated_at"]
    restarted.controller.restore_tiny_state(saved["tiny_state"], saved["executors"])
    restarted.controller.recovery_state = "READY"
    restored = restarted.controller._tiny_coordinator

    assert restored.state == TinyState.TP_WAIT_REFRESH
    assert restored.not_before_generation == band.generation - 1
    retry = restarted.step(restarted.now, band)

    assert len(retry) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in retry)
    assert restored.cycle_id != crashed_cycle
    assert restored.state == TinyState.ENTRY_ACTIVE
    restarted.execute(retry)
    assert len(restarted.executors) == 2
    assert all(
        executor.config.tiny.parent_l1_generation == band.generation
        for executor in restarted.executors
    )

    # Creation and repeated control are idempotent: exactly two entry requests,
    # never a duplicate from the crashed, unstarted cycle.
    for executor in restarted.executors:
        executor.control_open_order()
    assert len(restarted.order_requests) == 2
    for executor in restarted.executors:
        executor.control_open_order()
    assert len(restarted.order_requests) == 2
    assert restarted.controller.recovery_state == "READY"


def test_entry_active_restore_does_not_retry_with_unfinished_old_tiny():
    from tiny_recovery_regression import (
        mark_payload_as_new_entry_cycle, pre_dispatch_merge_payload,
    )

    payload = pre_dispatch_merge_payload()
    payload = mark_payload_as_new_entry_cycle(payload)
    controller = make_tiny_controller()

    controller.restore_tiny_state(payload["tiny_state"], payload["executors"])

    coordinator = controller._tiny_coordinator
    assert coordinator.state == TinyState.ENTRY_ACTIVE
    assert coordinator.not_before_generation == payload["tiny_state"]["generation"]


def test_entry_active_crash_restore_still_blocks_untracked_open_orders(tmp_path):
    from hummingbot.strategy_v2.controllers.recovery_coordinator import RecoveryCoordinator

    scenario, _, _, _ = ready_completed_cycle_handoff(tmp_path)
    scenario.controller.persist_recovery_snapshots([
        executor.snapshot_recovery_state() for executor in scenario.executors
    ])
    store = scenario.controller._recovery_coordinator.store
    saved = store.load()

    async def fetch_snapshot(order_id):
        for record in saved["executors"]:
            snapshots = snapshots_for(record)
            if order_id in snapshots:
                return snapshots[order_id]
        raise AssertionError(order_id)

    adapter = MagicMock()
    adapter.fetch_order_snapshot = AsyncMock(side_effect=fetch_snapshot)
    adapter.fetch_open_order_ids = AsyncMock(return_value={"untracked-open-order"})
    restarted = PaperTinyScenario(tiny_side=TradeType.BUY, bootstrap=False)
    restarted.controller._recovery_coordinator = RecoveryCoordinator(
        store, lambda: adapter, ExecutorRuntimeRestorer
    )
    restarted.controller._recovery_actions = []
    restarted.controller.recovery_state = "RECONCILING"

    asyncio.run(restarted.controller._prepare_recovery_actions())

    assert restarted.controller.recovery_state == "BLOCKED"
    assert restarted.controller._recovery_pending == {}
    assert restarted.controller._recovery_actions == []
    assert restarted.order_requests == {}


def close_only_handoff_payload(tmp_path):
    scenario, creates, band, old_cycle = ready_completed_cycle_handoff(
        tmp_path, fill_amount="0.008"
    )
    records = [executor.snapshot_recovery_state() for executor in scenario.executors]
    retired = next(
        record for record in records
        if record.get("tiny_runtime") is not None
        and Decimal(record["tiny_runtime"]["filled_amount"]) == Decimal("0.008")
    )
    assert retired["tiny_runtime"]["entry_finished"] is True
    assert retired["tiny_runtime"]["entry_terminal"] is True
    assert retired["tiny_runtime"]["merge_finalized"] is False
    retired["close_order"] = retired["take_profit_order"]
    retired["take_profit_order"] = None
    retired["open_order"] = None
    assert retired["close_order"]["status"] == "FILLED"
    payload = {
        "schema_version": 1,
        "controller_id": scenario.controller.config.id,
        "connector_name": scenario.controller.config.connector_name,
        "trading_pair": scenario.controller.config.trading_pair,
        "updated_at": scenario.now,
        "executors": records,
        "tiny_state": scenario.controller.snapshot_tiny_state(),
    }
    return payload, scenario, creates, band, old_cycle


def test_close_only_real_tiny_retirement_persists_and_retries_pre_create(tmp_path):
    payload, scenario, creates, band, _ = close_only_handoff_payload(tmp_path)
    controller = scenario.controller

    # This is the observed production shape: actual entry, no open/TP record,
    # and exactly one FILLED close_order from the completed previous cycle.
    controller.persist_recovery_snapshots(payload["executors"])

    assert controller.recovery_state == "READY"
    crashed = controller._recovery_coordinator.store.load()
    assert crashed["tiny_state"]["state"] == "ENTRY_ACTIVE"
    scenario.execute(creates)
    assert controller.recovery_state == "READY"
    assert len([
        executor for executor in scenario.executors
        if executor.config.tiny is not None
        and executor.config.tiny.parent_l1_generation == band.generation
    ]) == 2

    restarted = PaperTinyScenario(tiny_side=TradeType.BUY, bootstrap=False)
    restarted.band = band
    restarted.now = crashed["updated_at"]
    restarted.controller.restore_tiny_state(crashed["tiny_state"], crashed["executors"])
    restarted.controller.recovery_state = "READY"
    restored = restarted.controller._tiny_coordinator
    assert restored.state == TinyState.TP_WAIT_REFRESH
    assert restored.not_before_generation == band.generation - 1

    retry = restarted.step(restarted.now, band)
    assert len(retry) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in retry)
    restarted.execute(retry)
    assert len(restarted.executors) == 2
    for executor in restarted.executors:
        executor.control_open_order()
    assert len(restarted.order_requests) == 2
    for executor in restarted.executors:
        executor.control_open_order()
    assert len(restarted.order_requests) == 2
    assert restarted.controller.recovery_state == "READY"
