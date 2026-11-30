import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.events import (
    BuyOrderCreatedEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCreatedEvent,
)
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExecutionConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType
from order_budget_executor_regression import make_executor


def attach_tiny(executor):
    executor.config.tiny = TinyExecutionConfig(
        cycle_id="tiny-1",
        parent_l1_executor_id="l1-1",
        parent_l1_generation=1,
        side=TradeType.BUY,
    )
    connector = executor.connectors[executor.config.connector_name]
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
    connector.quantize_order_price.side_effect = lambda trading_pair, price: price
    return executor


def create_open_order(executor):
    executor.place_open_order()
    executor.process_order_created_event(None, None, BuyOrderCreatedEvent(
        timestamp=100.0,
        type=OrderType.LIMIT,
        trading_pair="ETH-USDT",
        amount=Decimal("1"),
        price=Decimal("100"),
        order_id="open-order",
        creation_timestamp=100.0,
        exchange_order_id="exchange-open-order",
        position=PositionAction.OPEN.value,
    ))


def fill_entry(executor, amount, price, trade_id):
    event = OrderFilledEvent(
        timestamp=100.0,
        order_id="open-order",
        trading_pair="ETH-USDT",
        trade_type=TradeType.BUY,
        order_type=OrderType.LIMIT,
        price=Decimal(price),
        amount=Decimal(amount),
        trade_fee=AddedToCostTradeFee(),
        exchange_trade_id=trade_id,
        exchange_order_id="exchange-open-order",
        position=PositionAction.OPEN.value,
    )
    executor.process_order_filled_event(None, None, event)


def make_orchestrator(active_executors):
    orchestrator = object.__new__(ExecutorOrchestrator)
    orchestrator._persist_recovery_snapshots = MagicMock()
    orchestrator.cached_performance = {controller_id: MagicMock() for controller_id in active_executors}
    orchestrator.active_executors = active_executors
    orchestrator.positions_held = {controller_id: [] for controller_id in active_executors}
    orchestrator.logger = MagicMock(return_value=MagicMock())
    orchestrator.create_executor = MagicMock()
    return orchestrator


def test_partial_entry_preserves_actual_fill_ledger_and_deduplicates_trade_ids():
    executor = attach_tiny(make_executor())
    create_open_order(executor)
    fill_entry(executor, "0.4", "99", "fill-1")
    fill_entry(executor, "0.2", "101", "fill-2")
    fill_entry(executor, "0.4", "99", "fill-1")

    assert executor.finish_tiny_entry("tiny-1")

    assert executor._tiny_filled_amount == Decimal("0.6")
    assert executor._tiny_filled_quote == Decimal("59.8")
    custom_info = executor.get_custom_info()
    assert custom_info["tiny_entry_finished"] is True
    assert custom_info["tiny_filled_amount"] == Decimal("0.6")
    assert custom_info["tiny_cost_quote"] == Decimal("59.8")


def test_finish_entry_cancels_remaining_without_market_close_or_reentry():
    executor = attach_tiny(make_executor())
    executor._status = RunnableStatus.RUNNING
    create_open_order(executor)
    fill_entry(executor, "0.4", "99", "fill-1")
    executor._strategy.buy.reset_mock()

    assert executor.finish_tiny_entry("tiny-1")
    assert executor.finish_tiny_entry("tiny-1")
    executor.control_open_order()

    executor._strategy.cancel.assert_called_once_with(
        connector_name="binance_paper_trade",
        trading_pair="ETH-USDT",
        order_id="open-order",
    )
    executor._strategy.buy.assert_not_called()
    executor._strategy.sell.assert_not_called()
    assert executor._close_order is None
    assert executor.close_type != CloseType.POSITION_HOLD
    assert executor.status == RunnableStatus.RUNNING


def test_finish_entry_rejects_wrong_cycle_and_non_tiny_executor():
    executor = attach_tiny(make_executor())
    create_open_order(executor)

    assert not executor.finish_tiny_entry("other-cycle")
    assert not executor._tiny_entry_finished
    executor._strategy.cancel.assert_not_called()

    ordinary_executor = make_executor()
    assert not ordinary_executor.finish_tiny_entry("tiny-1")
    assert not ordinary_executor._tiny_entry_finished


def test_zero_fill_finishes_as_completed_without_position_hold():
    executor = attach_tiny(make_executor())
    executor._sleep = AsyncMock()

    assert executor.finish_tiny_entry("tiny-1")
    executor.control_open_order()
    asyncio.run(executor.control_shutdown_process())

    assert executor._tiny_entry_finished
    assert executor._tiny_filled_amount == Decimal("0")
    assert executor.close_type == CloseType.COMPLETED
    assert executor.status == RunnableStatus.TERMINATED
    assert executor.close_type != CloseType.POSITION_HOLD
    executor._strategy.buy.assert_not_called()
    executor._strategy.sell.assert_not_called()


def test_finish_action_routes_to_exact_position_executor():
    from hummingbot.strategy_v2.models.executor_actions import FinishTinyEntryAction

    target = attach_tiny(make_executor(id="target"))
    target.finish_tiny_entry = MagicMock(return_value=True)
    other = attach_tiny(make_executor(id="other"))
    other.finish_tiny_entry = MagicMock(return_value=True)
    orchestrator = make_orchestrator({"bot-a": [other, target], "bot-b": [other]})

    orchestrator.execute_action(FinishTinyEntryAction(
        controller_id="bot-a", executor_id="target", cycle_id="tiny-1"
    ))

    target.finish_tiny_entry.assert_called_once_with("tiny-1")
    other.finish_tiny_entry.assert_not_called()


@pytest.mark.parametrize("controller_id,executor_id", [
    ("bot-a", "missing"),
    ("wrong-controller", "executor-1"),
])
def test_finish_action_rejects_missing_executor_without_creating_replacement(controller_id, executor_id):
    from hummingbot.strategy_v2.models.executor_actions import FinishTinyEntryAction

    executor = attach_tiny(make_executor())
    executor.finish_tiny_entry = MagicMock(return_value=True)
    orchestrator = make_orchestrator({"bot-a": [executor]})

    with pytest.raises(ValueError):
        orchestrator.execute_action(FinishTinyEntryAction(
            controller_id=controller_id, executor_id=executor_id, cycle_id="tiny-1"
        ))

    executor.finish_tiny_entry.assert_not_called()
    orchestrator.create_executor.assert_not_called()


def test_finish_action_rejects_wrong_executor_type():
    from hummingbot.strategy_v2.models.executor_actions import FinishTinyEntryAction

    other_executor = MagicMock()
    other_executor.config.id = "executor-1"
    orchestrator = make_orchestrator({"bot-a": [other_executor]})

    with pytest.raises(ValueError):
        orchestrator.execute_action(FinishTinyEntryAction(
            controller_id="bot-a", executor_id="executor-1", cycle_id="tiny-1"
        ))

    orchestrator.create_executor.assert_not_called()


def cancel_entry(executor):
    executor.process_order_canceled_event(None, None, OrderCancelledEvent(
        timestamp=101.0,
        order_id="open-order",
    ))


def assert_limit_tp(executor, amount, price):
    executor._strategy.sell.assert_called_once()
    order = executor._strategy.sell.call_args.args
    assert order[2] == Decimal(amount)
    assert order[3] == OrderType.LIMIT
    assert order[4] == price
    assert executor._take_profit_limit_order.order_id == "tp-order"
    assert executor._close_order is None


def test_partial_fill_cancellation_preserves_actual_amount_and_average_cost_tp():
    executor = attach_tiny(make_executor())
    executor._status = RunnableStatus.RUNNING
    create_open_order(executor)
    fill_entry(executor, "0.4", "90", "fill-1")
    fill_entry(executor, "0.2", "110", "fill-2")

    assert executor.finish_tiny_entry("tiny-1")
    cancel_entry(executor)

    average_cost = Decimal("58") / Decimal("0.6")
    assert executor.open_filled_amount == Decimal("0.6")
    assert executor.amount_to_close == Decimal("0.6")
    assert executor.entry_price == average_cost

    executor.control_barriers()

    assert_limit_tp(executor, "0.6", average_cost * Decimal("1.001"))


def test_zero_fill_finish_late_fill_before_cancellation_uses_tiny_tp_not_market_close():
    executor = attach_tiny(make_executor())
    executor._status = RunnableStatus.RUNNING
    executor._sleep = AsyncMock()
    create_open_order(executor)

    assert executor.finish_tiny_entry("tiny-1")
    fill_entry(executor, "0.25", "80", "late-fill")
    asyncio.run(executor.control_task())
    cancel_entry(executor)
    executor.control_barriers()

    assert executor._tiny_filled_amount == Decimal("0.25")
    assert executor.open_filled_amount == Decimal("0.25")
    assert executor.status == RunnableStatus.RUNNING
    assert executor.close_type != CloseType.COMPLETED
    assert_limit_tp(executor, "0.25", Decimal("80") * Decimal("1.001"))


def test_fill_after_cancellation_state_update_is_accounted_once_and_gets_tiny_tp():
    executor = attach_tiny(make_executor())
    executor._status = RunnableStatus.RUNNING
    create_open_order(executor)
    fill_entry(executor, "0.2", "90", "fill-before-cancel")

    assert executor.finish_tiny_entry("tiny-1")
    cancel_entry(executor)
    fill_entry(executor, "0.3", "110", "fill-after-cancel")
    fill_entry(executor, "0.3", "110", "fill-after-cancel")

    assert executor._tiny_filled_amount == Decimal("0.5")
    assert executor._tiny_filled_quote == Decimal("51")
    assert executor.open_filled_amount == Decimal("0.5")

    executor.control_barriers()

    average_cost = Decimal("51") / Decimal("0.5")
    assert_limit_tp(executor, "0.5", average_cost * Decimal("1.001"))


def test_genuine_zero_fill_terminal_cancellation_completes_without_position_hold():
    executor = attach_tiny(make_executor())
    executor._status = RunnableStatus.RUNNING
    executor._sleep = AsyncMock()
    create_open_order(executor)

    assert executor.finish_tiny_entry("tiny-1")
    assert executor.status == RunnableStatus.RUNNING
    assert executor.close_type != CloseType.COMPLETED

    cancel_entry(executor)

    assert executor.status == RunnableStatus.SHUTTING_DOWN
    assert executor.close_type == CloseType.COMPLETED
    asyncio.run(executor.control_shutdown_process())
    assert executor.status == RunnableStatus.TERMINATED
    assert executor.close_type != CloseType.POSITION_HOLD
    executor._strategy.sell.assert_not_called()


def create_tp_order(executor, order_id, amount, price):
    executor.process_order_created_event(None, None, SellOrderCreatedEvent(
        timestamp=101.0,
        type=OrderType.LIMIT,
        trading_pair="ETH-USDT",
        amount=amount,
        price=price,
        order_id=order_id,
        creation_timestamp=101.0,
        exchange_order_id=f"exchange-{order_id}",
        position=PositionAction.CLOSE.value,
    ))


def test_final_review_late_fill_tp_renewal_waits_for_terminal_cancel_and_latest_fills():
    from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard
    OrderBudgetGuard.reset()
    executor = attach_tiny(make_executor())
    executor._status = RunnableStatus.RUNNING
    executor._strategy.sell.side_effect = ["tp-order", "tp-order-2"]
    create_open_order(executor)

    assert executor.finish_tiny_entry("tiny-1")
    fill_entry(executor, "0.2", "80", "first-late-fill")
    executor.control_barriers()
    create_tp_order(executor, "tp-order", Decimal("0.2"), Decimal("80.080"))
    assert executor._take_profit_limit_order.is_open

    cancel_entry(executor)
    fill_entry(executor, "0.3", "100", "second-late-fill")
    fill_entry(executor, "0.3", "100", "second-late-fill")
    executor.control_barriers()

    executor._strategy.cancel.assert_any_call(
        connector_name="binance_paper_trade",
        trading_pair="ETH-USDT",
        order_id="tp-order",
    )
    assert executor._strategy.sell.call_count == 1
    assert executor._take_profit_limit_order.order_id == "tp-order"

    executor.process_order_filled_event(None, None, OrderFilledEvent(
        timestamp=103.0, order_id="tp-order", trading_pair="ETH-USDT",
        trade_type=TradeType.SELL, order_type=OrderType.LIMIT,
        price=Decimal("80.080"), amount=Decimal("0.1"),
        trade_fee=AddedToCostTradeFee(), exchange_trade_id="tp-cancel-race-fill",
        exchange_order_id="exchange-tp-order", position=PositionAction.CLOSE.value,
    ))
    fill_entry(executor, "0.1", "120", "third-late-fill")
    executor.control_barriers()
    executor.control_barriers()
    assert executor._strategy.cancel.call_count == 2  # entry cancellation plus one TP cancellation
    assert executor._strategy.sell.call_count == 1

    executor.process_order_canceled_event(None, None, OrderCancelledEvent(
        timestamp=104.0, order_id="tp-order"
    ))

    final_average_cost = Decimal("58") / Decimal("0.6")
    final_tp_price = final_average_cost * Decimal("1.001")
    assert executor._strategy.sell.call_count == 2
    assert executor._take_profit_limit_order.order_id == "tp-order-2"
    replacement = executor._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.5")
    assert replacement[4] == final_tp_price

    create_tp_order(executor, "tp-order-2", Decimal("0.5"), final_tp_price)
    assert executor._take_profit_limit_order.is_open
    assert executor.open_filled_amount == Decimal("0.6")
    assert executor._tiny_filled_quote == Decimal("58")
    assert executor.entry_price == final_average_cost

    cancel_count = executor._strategy.cancel.call_count
    sell_count = executor._strategy.sell.call_count
    executor.control_barriers()
    assert executor._strategy.cancel.call_count == cancel_count
    assert executor._strategy.sell.call_count == sell_count
    assert executor._take_profit_limit_order.order_id == "tp-order-2"
    assert executor._close_order is None
    for call in executor._strategy.sell.call_args_list:
        assert call.args[3] == OrderType.LIMIT


# Task 4: controller creation, L1 pairing, and standard-level isolation.
from types import SimpleNamespace

from controllers.generic.pmm_mister_tiny import TinyBand, TinyCoordinator, TinyState
from hummingbot.strategy_v2.executors.position_executor.data_types import (
    PositionExecutorConfig,
    TripleBarrierConfig,
)
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction
from order_budget_controller_regression import make_config, make_controller


def make_tiny_config(**overrides):
    values = {
        "connector_name": "binance",
        "open_order_type": OrderType.LIMIT_MAKER,
        "take_profit_order_type": OrderType.LIMIT_MAKER,
        "tiny_order_type": OrderType.LIMIT_MAKER,
        "tiny_enabled": True,
        "buy_spreads": [0.0028],
        "sell_spreads": [0.0028],
        "tiny_buy_spread": "0.001",
        "tiny_sell_spread": "0.001",
        "tiny_buy_amount_quote": "10",
        "tiny_sell_amount_quote": "12",
        "tiny_take_profit": "0.004",
        "tiny_cooldown_time": 60,
    }
    values.update(overrides)
    return make_config(**values)


def make_tiny_controller(config=None):
    controller = make_controller(config or make_tiny_config())
    controller._tiny_coordinator = TinyCoordinator()
    controller._tiny_band = None
    controller._tiny_l1_generation = 0
    controller._tiny_l1_pairs = {}
    controller._tiny_parent_fills = set()
    controller.logger = MagicMock(return_value=MagicMock())
    connector = controller.market_data_provider.get_connector.return_value
    connector.quantize_order_price.side_effect = lambda trading_pair, price: price
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
    return controller


def l1_band(generation=1, buy_id="l1-buy", sell_id="l1-sell"):
    return TinyBand(
        generation=generation,
        buy_executor_id=buy_id,
        sell_executor_id=sell_id,
        buy_price=Decimal("698"),
        sell_price=Decimal("702"),
    )


def tiny_info(config, filled="0", entry_finished=False, active=True,
              tp_open=False, tp_price=None, remaining=None, close_filled="0"):
    filled = Decimal(filled)
    remaining = filled if remaining is None else Decimal(remaining)
    tiny = config.tiny
    return SimpleNamespace(
        id=config.id,
        timestamp=100.0,
        config=config,
        is_active=active,
        is_trading=filled > 0,
        is_done=not active,
        filled_amount_quote=filled * config.entry_price,
        custom_info={
            "tiny_managed": True,
            "level_id": config.level_id,
            "tiny_entry_finished": entry_finished,
            "tiny_filled_amount": filled,
            "tiny_cost_quote": filled * config.entry_price,
            "open_filled_amount": filled,
            "remaining_position_amount": remaining,
            "close_filled_amount": Decimal(close_filled),
            "close_filled_amount_quote": Decimal(close_filled) * config.entry_price,
            "take_profit_order_open": tp_open,
            "take_profit_order_price": str(tp_price) if tp_price is not None else None,
            "open_order_last_update": 100.0 if filled > 0 else None,
            "side": tiny.side,
        },
    )


def standard_info(executor_id="l1-buy", side=TradeType.BUY, price="698",
                  active=True, trading=False, timestamp=100.0):
    level_id = "buy_0" if side == TradeType.BUY else "sell_0"
    config = SimpleNamespace(
        id=executor_id,
        side=side,
        level_id=level_id,
        entry_price=Decimal(price),
        tiny=None,
    )
    return SimpleNamespace(
        id=executor_id,
        timestamp=timestamp,
        config=config,
        is_active=active,
        is_trading=trading,
        is_done=not active,
        filled_amount_quote=Decimal("10") if trading else Decimal("0"),
        custom_info={
            "tiny_managed": False,
            "level_id": level_id,
            "open_order_last_update": 100.0 if trading else None,
        },
    )


def test_tiny_config_uses_independent_amount_tp_and_parent_metadata():
    controller = make_tiny_controller()
    band = l1_band()

    buy = controller.build_tiny_executor_config(TradeType.BUY, band, Decimal("700"))
    sell = controller.build_tiny_executor_config(TradeType.SELL, band, Decimal("700"))

    assert buy.amount == Decimal("10") / Decimal("699.300")
    assert sell.amount == Decimal("12") / Decimal("700.700")
    assert buy.triple_barrier_config.take_profit == Decimal("0.004")
    assert buy.triple_barrier_config.time_limit is None
    assert buy.triple_barrier_config.loss_exit is None
    assert buy.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER
    assert buy.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER
    assert buy.tiny.parent_l1_executor_id == "l1-buy"
    assert sell.tiny.parent_l1_executor_id == "l1-sell"
    assert buy.tiny.parent_l1_generation == sell.tiny.parent_l1_generation == 1
    assert buy.tiny.cycle_id == sell.tiny.cycle_id == controller._tiny_coordinator.cycle_id


def test_tiny_config_quantizes_price_and_amount_through_actual_connector():
    controller = make_tiny_controller()
    connector = controller.market_data_provider.get_connector.return_value
    connector.quantize_order_price.side_effect = lambda trading_pair, price: Decimal("699.30")
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: Decimal("0.014")

    config = controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700"))

    assert config.entry_price == Decimal("699.30")
    assert config.amount == Decimal("0.014")
    connector.quantize_order_price.assert_called_once_with("BTC-USDT", Decimal("699.300"))
    connector.quantize_order_amount.assert_called_once()


@pytest.mark.parametrize("quantized_price", ["698", "702", "697.9", "702.1"])
def test_tiny_config_rejects_quantized_price_outside_strict_l1_band(quantized_price):
    controller = make_tiny_controller()
    connector = controller.market_data_provider.get_connector.return_value
    connector.quantize_order_price.side_effect = lambda trading_pair, price: Decimal(quantized_price)

    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None


def test_tiny_config_rechecks_quantized_min_notional_and_zero_amount():
    controller = make_tiny_controller(make_tiny_config(min_order_amount_quote="10"))
    connector = controller.market_data_provider.get_connector.return_value
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: Decimal("0.014")
    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None

    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: Decimal("0")
    controller.config.min_order_amount_quote = Decimal("0")
    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None


def test_tiny_disabled_or_quantization_failure_does_not_block_standard_l1():
    controller = make_tiny_controller(make_tiny_config(tiny_enabled=False))
    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None

    controller = make_tiny_controller()
    controller.market_data_provider.get_connector.return_value.quantize_order_price.side_effect = ValueError("bad price")
    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None
    assert controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")) is not None


def test_tiny_custom_info_exposes_immutable_metadata_for_level_isolation():
    executor = attach_tiny(make_executor())
    info = executor.get_custom_info()
    assert info["tiny_managed"] is True
    assert info["tiny_cycle_id"] == "tiny-1"
    assert info["tiny_parent_l1_executor_id"] == "l1-1"
    assert info["tiny_l1_generation"] == 1
    assert info["tiny_side"] == TradeType.BUY


def test_standard_executor_filters_and_all_level_lifecycle_paths_exclude_tiny():
    from controllers.generic.pmm_mister import standard_executor_info, tiny_executor_info

    ordinary = standard_info(timestamp=0)
    tiny = standard_info(executor_id="tiny-buy", timestamp=0)
    tiny.custom_info["tiny_managed"] = True
    ordinary_filled = standard_info(executor_id="l1-filled", trading=True)
    tiny_filled = standard_info(executor_id="tiny-filled", trading=True)
    tiny_filled.custom_info["tiny_managed"] = True

    assert standard_executor_info(ordinary)
    assert not standard_executor_info(tiny)
    assert tiny_executor_info(tiny)
    assert not tiny_executor_info(ordinary)

    controller = make_tiny_controller()
    controller.executors_info = [ordinary, tiny, ordinary_filled, tiny_filled]
    controller.processed_data = {
        "reference_price": Decimal("700"),
        "current_base_pct": Decimal("0.5"),
    }
    controller._compute_executor_analysis()

    analysis = controller.processed_data["levels_analysis"]["buy_0"]
    assert analysis["total_active"] == 2
    assert analysis["active_not_trading"] == [ordinary]
    assert analysis["active_trading"] == [ordinary_filled]
    assert controller.processed_data["executors_to_refresh"] == [ordinary]
    assert controller.processed_data["executors_to_effectivize"] == []  # fill age is below the configured limit
    hanging = controller.processed_data["effectivization_tracking"]["hanging_executors"]
    assert [item["executor_id"] for item in hanging] == ["l1-filled"]


def test_tiny_tp_is_excluded_from_standard_tp_distance_filter():
    controller = make_tiny_controller(make_tiny_config(tp_order_distance_tolerance_pct="0.01"))
    ordinary = standard_info()
    ordinary.custom_info.update(take_profit_order_open=True, take_profit_order_price="705")
    tiny = standard_info(executor_id="tiny-buy")
    tiny.custom_info.update(
        tiny_managed=True,
        take_profit_order_open=True,
        take_profit_order_price="706",
    )
    controller.executors_info = [ordinary, tiny]
    assert controller._get_open_tp_prices() == [Decimal("705")]


def test_any_fill_finishes_both_entry_executors():
    controller = make_tiny_controller()
    actions = controller.finish_tiny_pair("tiny-1", "tiny-buy", "tiny-sell")
    assert {(a.executor_id, a.cycle_id) for a in actions} == {
        ("tiny-buy", "tiny-1"), ("tiny-sell", "tiny-1")
    }


def test_one_l1_quote_batch_shares_generation_and_single_refresh_keeps_opposite_id():
    controller = make_tiny_controller()

    def create(executor_id, side, price):
        config = PositionExecutorConfig(
            id=executor_id,
            controller_id="bot-a",
            connector_name="binance_paper_trade",
            trading_pair="BTC-USDT",
            side=side,
            entry_price=Decimal(price),
            amount=Decimal("1"),
            level_id="buy_0" if side == TradeType.BUY else "sell_0",
        )
        return CreateExecutorAction(controller_id="bot-a", executor_config=config)

    buy = create("l1-buy-1", TradeType.BUY, "698")
    sell = create("l1-sell-1", TradeType.SELL, "702")
    first = controller._tiny_band_for_l1([buy, sell], set())
    assert first == l1_band(1, "l1-buy-1", "l1-sell-1")

    controller.executors_info = [standard_info("l1-sell-1", TradeType.SELL, "702")]
    buy_two = create("l1-buy-2", TradeType.BUY, "697")
    second = controller._tiny_band_for_l1([buy_two], set())
    assert second == TinyBand(2, "l1-buy-2", "l1-sell-1", Decimal("697"), Decimal("702"))
    assert controller._tiny_band_for_l1([buy_two], set()).generation == 2


def test_single_side_refresh_finishes_only_its_unfilled_tiny_and_recreates_without_cooldown():
    controller = make_tiny_controller()
    first_band = l1_band(1, "l1-buy-1", "l1-sell-1")
    created = controller.tiny_actions_for_l1(first_band, Decimal("700"), 100.0)
    assert len(created) == 2
    buy_config = next(a.executor_config for a in created if a.executor_config.side == TradeType.BUY)
    sell_config = next(a.executor_config for a in created if a.executor_config.side == TradeType.SELL)
    buy = tiny_info(buy_config)
    sell = tiny_info(sell_config)
    controller.executors_info = [buy, sell]

    second_band = l1_band(2, "l1-buy-2", "l1-sell-1")
    follow = controller.tiny_actions_for_l1(second_band, Decimal("700"), 101.0)
    assert [action.executor_id for action in follow] == [buy.id]
    assert controller._tiny_coordinator.cooldown_until == 0

    buy.is_active = False
    buy.is_done = True
    buy.custom_info["tiny_entry_finished"] = True
    assert controller.tiny_actions_for_l1(second_band, Decimal("700"), 101.0) == []

    third_band = l1_band(3, "l1-buy-2", "l1-sell-3")
    follow = controller.tiny_actions_for_l1(third_band, Decimal("700"), 102.0)
    assert [action.executor_id for action in follow] == [sell.id]

    sell.is_active = False
    sell.is_done = True
    sell.custom_info["tiny_entry_finished"] = True
    recreated = controller.tiny_actions_for_l1(third_band, Decimal("700"), 102.0)
    assert len(recreated) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in recreated)
    assert controller._tiny_coordinator.cooldown_until == 0


def prepare_finished_pair(controller, created, buy_fill, sell_fill):
    configs = {a.executor_config.side: a.executor_config for a in created}
    buy = tiny_info(configs[TradeType.BUY], filled=buy_fill, entry_finished=True)
    sell = tiny_info(configs[TradeType.SELL], filled=sell_fill, entry_finished=True)
    controller.executors_info = [buy, sell]
    return buy, sell


def test_first_fill_finishes_pair_and_tp_close_applies_cooldown_and_generation_gates():
    controller = make_tiny_controller()
    band = l1_band(1)
    created = controller.tiny_actions_for_l1(band, Decimal("700"), 100.0)
    configs = {a.executor_config.side: a.executor_config for a in created}
    controller.executors_info = [
        tiny_info(configs[TradeType.BUY], filled="0.2"),
        tiny_info(configs[TradeType.SELL]),
    ]

    finish = controller.tiny_actions_for_l1(band, Decimal("700"), 101.0)
    assert len(finish) == 2
    assert controller._tiny_coordinator.state == TinyState.ENTRY_CLOSING

    buy, sell = prepare_finished_pair(controller, created, "0.2", "0")
    buy.custom_info.update(take_profit_order_open=True, take_profit_order_price="706")
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 102.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_ACTIVE

    buy.is_active = False
    buy.is_done = True
    buy.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        close_filled_amount=Decimal("0.2"),
    )
    sell.is_active = False
    sell.is_done = True
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 103.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_WAIT_REFRESH
    assert controller._tiny_coordinator.cooldown_until == 163.0

    later_band = l1_band(2, "l1-buy-2", "l1-sell-2")
    assert controller.tiny_actions_for_l1(later_band, Decimal("700"), 162.0) == []
    recreated = controller.tiny_actions_for_l1(later_band, Decimal("700"), 163.0)
    assert len(recreated) == 2


def test_dual_fill_race_keeps_dual_exit_until_both_tps_finish():
    controller = make_tiny_controller()
    band = l1_band(1)
    created = controller.tiny_actions_for_l1(band, Decimal("700"), 100.0)
    configs = {a.executor_config.side: a.executor_config for a in created}
    controller.executors_info = [
        tiny_info(configs[TradeType.BUY], filled="0.2"),
        tiny_info(configs[TradeType.SELL], filled="0.3"),
    ]

    finish = controller.tiny_actions_for_l1(band, Decimal("700"), 101.0)
    assert len(finish) == 2
    assert controller._tiny_coordinator.state == TinyState.DUAL_EXIT

    buy, sell = prepare_finished_pair(controller, created, "0.2", "0.3")
    buy.custom_info.update(take_profit_order_open=True, take_profit_order_price="706")
    sell.custom_info.update(take_profit_order_open=True, take_profit_order_price="697")
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 102.0) == []
    assert controller._tiny_coordinator.state == TinyState.DUAL_EXIT

    buy.is_active = False
    buy.is_done = True
    buy.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        close_filled_amount=Decimal("0.2"),
    )
    assert controller.tiny_actions_for_l1(l1_band(2, "b2", "s2"), Decimal("700"), 200.0) == []
    assert controller._tiny_coordinator.state == TinyState.DUAL_EXIT

    sell.is_active = False
    sell.is_done = True
    sell.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        close_filled_amount=Decimal("0.3"),
    )
    later_band = l1_band(3, "b3", "s3")
    assert controller.tiny_actions_for_l1(later_band, Decimal("700"), 200.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_WAIT_REFRESH
    assert controller._tiny_coordinator.cooldown_until == 260.0
    assert controller.tiny_actions_for_l1(l1_band(4, "b4", "s4"), Decimal("700"), 259.0) == []
    assert len(controller.tiny_actions_for_l1(l1_band(5, "b5", "s5"), Decimal("700"), 260.0)) == 2


def test_unexpected_connector_error_skips_only_tiny_config():
    controller = make_tiny_controller()
    controller.market_data_provider.get_connector.return_value.quantize_order_amount.side_effect = RuntimeError(
        "connector unavailable"
    )
    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None
    assert controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")) is not None


def test_l1_create_actions_precede_tiny_pair_in_same_generation():
    controller = make_tiny_controller()
    controller.processed_data = {"reference_price": Decimal("700")}

    def l1_action(executor_id, side, price):
        config = PositionExecutorConfig(
            id=executor_id,
            controller_id="bot-a",
            connector_name="binance_paper_trade",
            trading_pair="BTC-USDT",
            side=side,
            entry_price=Decimal(price),
            amount=Decimal("1"),
            level_id="buy_0" if side == TradeType.BUY else "sell_0",
        )
        return CreateExecutorAction(controller_id="bot-a", executor_config=config)

    l1_actions = [
        l1_action("l1-buy-1", TradeType.BUY, "698"),
        l1_action("l1-sell-1", TradeType.SELL, "702"),
    ]
    actions = controller._with_tiny_actions(list(l1_actions))
    assert actions[:2] == l1_actions
    assert len(actions) == 4
    tiny_configs = [action.executor_config for action in actions[2:]]
    assert {config.tiny.side for config in tiny_configs} == {TradeType.BUY, TradeType.SELL}
    assert {config.tiny.parent_l1_generation for config in tiny_configs} == {1}


def test_tiny_exposure_remains_in_risk_positions():
    from hummingbot.strategy_v2.executors.data_types import PositionSummary

    controller = make_tiny_controller()
    controller.processed_data = {}
    position = PositionSummary(
        connector_name="binance_paper_trade",
        trading_pair="BTC-USDT",
        volume_traded_quote=Decimal("10"),
        side=TradeType.BUY,
        amount=Decimal("0.02"),
        breakeven_price=Decimal("699.3"),
        unrealized_pnl_quote=Decimal("0.1"),
        realized_pnl_quote=Decimal("0"),
        cum_fees_quote=Decimal("0"),
    )
    controller.positions_held = [position]
    assert controller.get_positions_for_risk() == [position]


# Review: existing Tiny lifecycles must not depend on a complete unfilled L1 band.
from hummingbot.strategy_v2.models.executor_actions import FinishTinyEntryAction


def review_l1_action(executor_id, side, price):
    config = PositionExecutorConfig(
        id=executor_id,
        controller_id="bot-a",
        connector_name="binance_paper_trade",
        trading_pair="BTC-USDT",
        side=side,
        entry_price=Decimal(price),
        amount=Decimal("1"),
        level_id="buy_0" if side == TradeType.BUY else "sell_0",
    )
    return CreateExecutorAction(controller_id="bot-a", executor_config=config)


@pytest.mark.parametrize("parent_present", [True, False])
def test_missing_or_filled_l1_parent_does_not_stop_first_fill_pair_finish(parent_present):
    controller = make_tiny_controller()
    band = l1_band(1)
    created = controller.tiny_actions_for_l1(band, Decimal("700"), 100.0)
    configs = {action.executor_config.side: action.executor_config for action in created}
    buy = tiny_info(configs[TradeType.BUY], filled="0.2")
    sell = tiny_info(configs[TradeType.SELL])
    controller.executors_info = [buy, sell]
    if parent_present:
        controller.executors_info.append(standard_info("l1-buy", TradeType.BUY, trading=True))
    controller.processed_data = {"reference_price": Decimal("700")}

    actions = controller._with_tiny_actions([])

    finish = [action for action in actions if isinstance(action, FinishTinyEntryAction)]
    assert {action.executor_id for action in finish} == {buy.id, sell.id}
    assert not any(isinstance(action, CreateExecutorAction) for action in actions)
    assert controller._tiny_coordinator.state == TinyState.ENTRY_CLOSING
    if parent_present:
        assert "l1-buy" in controller._tiny_parent_fills


def test_one_sided_tiny_follow_continues_while_opposite_l1_is_trading():
    controller = make_tiny_controller()
    created = controller.tiny_actions_for_l1(
        l1_band(1, "l1-buy-1", "l1-sell-1"), Decimal("700"), 100.0
    )
    configs = {action.executor_config.side: action.executor_config for action in created}
    buy = tiny_info(configs[TradeType.BUY])
    sell = tiny_info(configs[TradeType.SELL])
    sell_parent = standard_info("l1-sell-1", TradeType.SELL, "702", trading=True)
    controller.executors_info = [buy, sell, sell_parent]
    controller.processed_data = {"reference_price": Decimal("700")}
    replacement = review_l1_action("l1-buy-2", TradeType.BUY, "697")

    actions = controller._with_tiny_actions([replacement])

    finish = [action for action in actions if isinstance(action, FinishTinyEntryAction)]
    assert [action.executor_id for action in finish] == [buy.id]
    assert sell.id not in {action.executor_id for action in finish}
    creates = [action for action in actions if isinstance(action, CreateExecutorAction)]
    assert creates == [replacement]


def test_late_opposite_fill_moves_tp_active_to_dual_exit_and_blocks_new_entries():
    controller = make_tiny_controller()
    band = l1_band(1)
    created = controller.tiny_actions_for_l1(band, Decimal("700"), 100.0)
    configs = {action.executor_config.side: action.executor_config for action in created}
    controller.executors_info = [
        tiny_info(configs[TradeType.BUY], filled="0.2"),
        tiny_info(configs[TradeType.SELL]),
    ]
    controller.tiny_actions_for_l1(band, Decimal("700"), 101.0)
    buy, sell = prepare_finished_pair(controller, created, "0.2", "0")
    buy.custom_info.update(take_profit_order_open=True, take_profit_order_price="706")
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 102.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_ACTIVE

    sell.is_trading = True
    sell.custom_info.update(
        tiny_filled_amount=Decimal("0.3"),
        tiny_cost_quote=Decimal("210.21"),
        open_filled_amount=Decimal("0.3"),
        remaining_position_amount=Decimal("0.3"),
    )
    actions = controller.tiny_actions_for_l1(band, Decimal("700"), 103.0)
    assert not any(isinstance(action, CreateExecutorAction) for action in actions)
    assert controller._tiny_coordinator.state == TinyState.DUAL_EXIT

    buy.is_active = False
    buy.is_done = True
    buy.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        close_filled_amount=Decimal("0.2"),
    )
    sell.custom_info.update(take_profit_order_open=True, take_profit_order_price="697")
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 104.0) == []
    assert controller._tiny_coordinator.state == TinyState.DUAL_EXIT

    sell.is_active = False
    sell.is_done = True
    sell.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        close_filled_amount=Decimal("0.3"),
    )
    controller._tiny_parent_fills.update({"l1-buy", "l1-sell", "unrelated-parent"})
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 105.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_WAIT_REFRESH
    assert controller._tiny_parent_fills == {"unrelated-parent"}

    controller.processed_data = {"reference_price": Decimal("700")}
    actions = controller._with_tiny_actions([])
    assert not any(isinstance(action, CreateExecutorAction) for action in actions)


def test_no_l1_without_existing_tiny_remains_noop_and_new_complete_band_still_creates():
    controller = make_tiny_controller()
    controller.processed_data = {"reference_price": Decimal("700")}
    assert controller._with_tiny_actions([]) == []
    assert controller._tiny_coordinator.state == TinyState.WAIT_L1
    assert controller._tiny_l1_generation == 0

    created = controller.tiny_actions_for_l1(l1_band(1), Decimal("700"), 100.0)
    assert len(created) == 2
    assert all(isinstance(action, CreateExecutorAction) for action in created)
