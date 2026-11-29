import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.events import BuyOrderCreatedEvent, OrderFilledEvent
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
