from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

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


def attach_tiny(executor, parent_id="l1-1"):
    connector = executor.connectors[executor.config.connector_name]
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
    connector.quantize_order_price.side_effect = lambda trading_pair, price: price
    executor.config.tiny = TinyExecutionConfig(
        cycle_id="tiny-1",
        parent_l1_executor_id=parent_id,
        parent_l1_generation=1,
        side=TradeType.BUY,
    )
    return executor


def create_open_order(executor, amount=Decimal("1")):
    executor.place_open_order()
    executor.process_order_created_event(None, None, BuyOrderCreatedEvent(
        timestamp=100.0,
        type=OrderType.LIMIT,
        trading_pair="ETH-USDT",
        amount=amount,
        price=Decimal("100"),
        order_id="open-order",
        creation_timestamp=100.0,
        exchange_order_id="exchange-open-order",
        position=PositionAction.OPEN.value,
    ))


def fill_order(executor, order_id, amount, price, trade_id, side=TradeType.BUY, timestamp=101.0,
               trade_fee=None):
    executor.process_order_filled_event(None, None, OrderFilledEvent(
        timestamp=timestamp,
        order_id=order_id,
        trading_pair="ETH-USDT",
        trade_type=side,
        order_type=OrderType.LIMIT,
        price=Decimal(price),
        amount=Decimal(amount),
        trade_fee=trade_fee or AddedToCostTradeFee(),
        exchange_trade_id=trade_id,
        exchange_order_id=f"exchange-{order_id}",
        position=PositionAction.OPEN.value if side == TradeType.BUY else PositionAction.CLOSE.value,
    ))


def create_tp_order(executor, order_id="tp-order", amount=Decimal("1"), price=Decimal("110")):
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


def cancel_order(executor, order_id):
    executor.process_order_canceled_event(None, None, OrderCancelledEvent(
        timestamp=102.0,
        order_id=order_id,
    ))


def complete_order(executor, order_id, amount):
    executor.process_order_completed_event(None, None, SimpleNamespace(
        timestamp=103.0,
        order_id=order_id,
        exchange_order_id=f"exchange-{order_id}",
        base_asset_amount=Decimal(amount),
    ))


def make_l1_with_tp(fill="1", tp_amount="1"):
    executor = make_executor(id="l1-1")
    connector = executor.connectors[executor.config.connector_name]
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
    connector.quantize_order_price.side_effect = lambda trading_pair, price: price
    executor._strategy.sell.side_effect = ["tp-order", "merged-tp", "unused-tp"]
    executor._status = RunnableStatus.RUNNING
    create_open_order(executor)
    fill_order(executor, "open-order", fill, "100", "entry-fill")
    executor.place_take_profit_limit_order(Decimal(tp_amount), Decimal("110"))
    create_tp_order(executor, amount=Decimal(tp_amount))
    executor._strategy.cancel.reset_mock()
    return executor


def make_tiny_with_tp(entry="0.6", tp_price="105"):
    executor = attach_tiny(make_executor(id="tiny-source"))
    executor._strategy.sell.side_effect = ["tp-order", "restored-tp", "unused-tp"]
    executor._status = RunnableStatus.RUNNING
    create_open_order(executor)
    fill_order(executor, "open-order", entry, "100", "tiny-entry-fill")
    executor.finish_tiny_entry("tiny-1")
    executor.place_take_profit_limit_order(Decimal(entry), Decimal(tp_price))
    create_tp_order(executor, amount=Decimal(entry), price=Decimal(tp_price))
    executor._strategy.cancel.reset_mock()
    return executor


def merge(l1, amount="0.08", cost="8", merge_id="merge-1"):
    return l1.merge_tiny_position(
        merge_id=merge_id,
        cycle_id="tiny-1",
        source_executor_id="tiny-source",
        remaining_amount=Decimal(amount),
        cost_quote=Decimal(cost),
    )


def test_merge_uses_current_remaining_and_keeps_exact_l1_price_after_cancel():
    l1 = make_l1_with_tp()
    fill_order(l1, "tp-order", "0.2", "110", "l1-partial", TradeType.SELL)

    assert merge(l1)
    assert l1._pending_l1_merge.price == Decimal("110")
    assert l1._pending_l1_merge.amount == Decimal("0.08")
    assert l1._strategy.sell.call_count == 1
    l1._strategy.cancel.assert_called_once_with(
        connector_name="binance_paper_trade", trading_pair="ETH-USDT", order_id="tp-order"
    )

    cancel_order(l1, "tp-order")

    assert l1._strategy.sell.call_count == 2
    replacement = l1._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.88")
    assert replacement[4] == Decimal("110")
    assert l1._take_profit_limit_order.order_id == "merged-tp"
    assert l1.amount_to_close == Decimal("0.88")


def test_l1_fill_during_merge_cancellation_is_not_allocated_to_tiny():
    l1 = make_l1_with_tp()
    assert merge(l1)
    fill_order(l1, "tp-order", "0.2", "110", "cancel-race-fill", TradeType.SELL)

    cancel_order(l1, "tp-order")

    replacement = l1._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.88")
    l1_lot = l1.merged_exit_lots["l1-1"]
    tiny_lot = l1.merged_exit_lots["tiny-source"]
    assert l1_lot.exited_amount == Decimal("0.2")
    assert l1_lot.exit_quote == Decimal("22")
    assert tiny_lot.exited_amount == Decimal("0")
    assert tiny_lot.remaining_amount == Decimal("0.08")


def test_duplicate_merge_pending_or_applied_never_cancels_or_adds_amount():
    l1 = make_l1_with_tp()
    assert merge(l1)
    assert not merge(l1)
    l1._strategy.cancel.assert_called_once()
    cancel_order(l1, "tp-order")
    create_tp_order(l1, "merged-tp", Decimal("1.08"), Decimal("110"))
    amount = l1.amount_to_close
    cancel_count = l1._strategy.cancel.call_count
    sell_count = l1._strategy.sell.call_count

    assert not merge(l1)
    assert l1.amount_to_close == amount
    assert l1._strategy.cancel.call_count == cancel_count
    assert l1._strategy.sell.call_count == sell_count


@pytest.mark.parametrize("amount,cost", [("0", "8"), ("-0.1", "8"), ("0.1", "-1")])
def test_invalid_merge_amount_or_cost_does_not_mutate_l1(amount, cost):
    l1 = make_l1_with_tp()
    original_tp = l1._take_profit_limit_order

    assert not merge(l1, amount=amount, cost=cost)
    assert l1._take_profit_limit_order is original_tp
    assert l1._pending_l1_merge is None
    assert l1.merged_exit_lots == {}
    l1._strategy.cancel.assert_not_called()


def test_closed_l1_tp_rejects_merge_without_mutation():
    l1 = make_l1_with_tp()
    fill_order(l1, "tp-order", "1", "110", "l1-full", TradeType.SELL)
    complete_order(l1, "tp-order", "1")
    original_close = l1._close_order

    assert not merge(l1)
    assert l1._close_order is original_close
    assert l1._pending_l1_merge is None
    assert l1.merged_exit_lots == {}
    l1._strategy.cancel.assert_not_called()


def test_unknown_merged_tp_creation_requires_reconciliation_and_no_blind_retry():
    l1 = make_l1_with_tp()
    l1._strategy.sell.side_effect = [RuntimeError("unknown order result")]
    assert merge(l1)

    cancel_order(l1, "tp-order")

    assert l1._tiny_merge_reconciliation_required
    assert l1._pending_l1_merge is not None
    assert l1._take_profit_limit_order is None
    assert l1._strategy.sell.call_count == 2
    l1.control_take_profit()
    assert l1._strategy.sell.call_count == 2
    assert sum(lot.remaining_amount for lot in l1.merged_exit_lots.values()) == Decimal("1.08")


def test_virtual_lot_allocation_conserves_base_quote_and_fees_exactly():
    from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExitLot, allocate_exit_fill

    lots = {
        "l1": TinyExitLot(
            lot_id="l1", cycle_id=None, entry_quote=Decimal("80"), remaining_amount=Decimal("0.8")
        ),
        "tiny-1": TinyExitLot(
            lot_id="tiny-1", cycle_id="tiny-1", entry_quote=Decimal("7.92"),
            remaining_amount=Decimal("0.08"),
        ),
        "closed": TinyExitLot(
            lot_id="closed", cycle_id="old", entry_quote=Decimal("1"), remaining_amount=Decimal("0")
        ),
    }

    allocate_exit_fill(lots, Decimal("0.44"), Decimal("48.4"), Decimal("0.01"))

    assert sum(lot.remaining_amount for lot in lots.values()) == Decimal("0.44")
    assert sum(lot.exited_amount for lot in lots.values()) == Decimal("0.44")
    assert sum(lot.exit_quote for lot in lots.values()) == Decimal("48.4")
    assert sum(lot.fees_quote for lot in lots.values()) == Decimal("0.01")
    assert lots["l1"].remaining_amount == Decimal("0.40")
    assert lots["tiny-1"].remaining_amount == Decimal("0.04")
    assert lots["l1"].exit_quote == Decimal("44.0")
    assert lots["tiny-1"].exit_quote == Decimal("4.4")
    assert lots["closed"].exit_quote == Decimal("0")


@pytest.mark.parametrize("amount", ["-0.01", "0.89"])
def test_invalid_virtual_fill_is_atomic(amount):
    from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExitLot, allocate_exit_fill

    lots = {
        "l1": TinyExitLot(lot_id="l1", cycle_id=None, entry_quote=Decimal("80"), remaining_amount=Decimal("0.8")),
        "tiny": TinyExitLot(lot_id="tiny", cycle_id="tiny-1", entry_quote=Decimal("8"), remaining_amount=Decimal("0.08")),
    }
    before = [lot.model_copy(deep=True) for lot in lots.values()]

    with pytest.raises(ValueError):
        allocate_exit_fill(lots, Decimal(amount), Decimal("1"), Decimal("0.01"))
    assert list(lots.values()) == before


def test_merged_tp_fill_allocates_actual_event_once_and_preserves_l1_accounting():
    l1 = make_l1_with_tp()
    fill_order(l1, "tp-order", "0.2", "110", "before-merge", TradeType.SELL)
    assert merge(l1)
    cancel_order(l1, "tp-order")
    create_tp_order(l1, "merged-tp", Decimal("0.88"), Decimal("110"))

    fill_order(l1, "merged-tp", "0.44", "110", "merged-fill", TradeType.SELL)
    fill_order(l1, "merged-tp", "0.44", "110", "merged-fill", TradeType.SELL)

    assert l1.amount_to_close == Decimal("0.44")
    assert l1.merged_exit_lots["l1-1"].exited_amount == Decimal("0.6")
    assert l1.merged_exit_lots["tiny-source"].exited_amount == Decimal("0.04")
    assert l1.close_filled_amount == Decimal("0.6")
    assert l1.close_filled_amount_quote == Decimal("66")
    assert l1.merged_exit_lots["tiny-source"].exit_quote == Decimal("4.4")
    assert l1.merged_exit_lots["tiny-source"].realized_pnl_quote == Decimal("0.4")


def test_prepare_tiny_merge_waits_for_terminal_cancel_and_reconciles_actual_remaining_once():
    tiny = make_tiny_with_tp()
    fill_order(tiny, "tp-order", "0.2", "105", "tiny-tp-fill-1", TradeType.SELL)

    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    assert tiny._tiny_merge_pending
    assert not tiny.get_custom_info()["tiny_merge_ready"]
    fill_order(tiny, "tp-order", "0.1", "105", "tiny-tp-fill-2", TradeType.SELL)
    fill_order(tiny, "tp-order", "0.1", "105", "tiny-tp-fill-2", TradeType.SELL)

    cancel_order(tiny, "tp-order")

    info = tiny.get_custom_info()
    assert info["tiny_merge_ready"] is True
    assert info["tiny_merge_remaining_amount"] == Decimal("0.3")
    assert info["tiny_merge_cost_basis"] == Decimal("30")
    assert info["tiny_merge_cost_quote"] == Decimal("30")
    assert info["tiny_merge_fill_checkpoint"] == ["tiny-tp-fill-1", "tiny-tp-fill-2"]
    assert info["tiny_merge_take_profit_price"] == Decimal("105")
    assert tiny._strategy.sell.call_count == 1
    tiny.control_barriers()
    assert tiny._strategy.sell.call_count == 1
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    tiny._strategy.cancel.assert_called_once()


def test_prepare_tiny_merge_rejects_wrong_cycle_or_merge_id_without_mutation():
    tiny = make_tiny_with_tp()
    original_tp = tiny._take_profit_limit_order

    assert not tiny.prepare_tiny_merge("other-cycle", "merge-1")
    assert tiny._take_profit_limit_order is original_tp
    tiny._strategy.cancel.assert_not_called()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    assert not tiny.prepare_tiny_merge("tiny-1", "other-merge")
    tiny._strategy.cancel.assert_called_once()


def test_tiny_tp_fully_filled_during_prepare_publishes_completed_never_ready():
    tiny = make_tiny_with_tp()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")

    fill_order(tiny, "tp-order", "0.6", "105", "tiny-full", TradeType.SELL)
    complete_order(tiny, "tp-order", "0.6")

    info = tiny.get_custom_info()
    assert info["tiny_merge_ready"] is False
    assert info["tiny_merge_completed"] is True
    assert info["tiny_merge_remaining_amount"] == Decimal("0")
    assert tiny.close_type == CloseType.TAKE_PROFIT
    assert not info["tiny_merge_finalized"]


def test_restore_tiny_exit_uses_actual_remaining_and_original_tp_price():
    tiny = make_tiny_with_tp()
    fill_order(tiny, "tp-order", "0.2", "105", "tiny-partial", TradeType.SELL)
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")

    assert tiny.restore_tiny_exit("tiny-1")

    restored = tiny._strategy.sell.call_args_list[-1].args
    assert restored[2] == Decimal("0.4")
    assert restored[4] == Decimal("105")
    assert tiny._take_profit_limit_order.order_id == "restored-tp"
    assert not tiny._tiny_merge_pending
    assert not tiny._tiny_merge_ready


def test_restore_rejects_wrong_cycle_or_existing_open_tp_without_replacement():
    tiny = make_tiny_with_tp()
    original_tp = tiny._take_profit_limit_order
    assert not tiny.restore_tiny_exit("other-cycle")
    assert tiny._take_profit_limit_order is original_tp
    assert tiny._strategy.sell.call_count == 1

    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    assert not tiny.restore_tiny_exit("other-cycle")
    assert tiny._take_profit_limit_order is original_tp
    assert tiny._strategy.sell.call_count == 1


def test_finalize_is_target_aware_and_waits_for_acknowledged_open_merged_tp():
    from hummingbot.strategy_v2.models.executor_actions import FinalizeTinyMergeAction

    tiny = make_tiny_with_tp()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    l1 = make_l1_with_tp()
    orchestrator = make_orchestrator([tiny, l1])
    action = FinalizeTinyMergeAction(
        controller_id="bot-a", executor_id=tiny.config.id, cycle_id="tiny-1", merge_id="merge-1"
    )

    assert not tiny.finalize_tiny_merge("other-cycle", "merge-1")
    assert not tiny.finalize_tiny_merge("tiny-1", "other-merge")
    orchestrator.execute_action(action)  # parent has not accepted the merge
    assert tiny.status == RunnableStatus.RUNNING
    assert not tiny._tiny_merge_finalized

    assert merge(l1, amount="0.6", cost="60")
    cancel_order(l1, "tp-order")
    orchestrator.execute_action(action)  # accepted, but replacement is not acknowledged/open yet
    assert tiny.status == RunnableStatus.RUNNING
    assert not tiny._tiny_merge_finalized

    create_tp_order(l1, "merged-tp", Decimal("1.6"), Decimal("110"))
    orchestrator.execute_action(action)
    orchestrator.execute_action(action)  # repeated acknowledgement is idempotent

    assert tiny.status == RunnableStatus.TERMINATED
    assert tiny.close_type == CloseType.COMPLETED
    assert tiny.close_type != CloseType.POSITION_HOLD
    assert tiny._close_order is None
    assert tiny.get_custom_info()["tiny_merge_finalized"] is True
    assert not tiny.restore_tiny_exit("tiny-1")
    assert tiny._strategy.sell.call_count == 1
    assert tiny._strategy.buy.call_count == 1


def make_orchestrator(executors):
    orchestrator = object.__new__(ExecutorOrchestrator)
    orchestrator._persist_recovery_snapshots = MagicMock()
    orchestrator.active_executors = {"bot-a": executors}
    orchestrator.cached_performance = {"bot-a": MagicMock()}
    orchestrator.positions_held = {"bot-a": []}
    return orchestrator


def test_orchestrator_routes_merge_actions_and_validates_source_cycle_and_parent():
    from hummingbot.strategy_v2.models.executor_actions import (
        FinalizeTinyMergeAction,
        MergeTinyPositionAction,
        PrepareTinyMergeAction,
        RestoreTinyExitAction,
    )

    tiny = make_tiny_with_tp()
    l1 = make_l1_with_tp()
    tiny.prepare_tiny_merge = MagicMock(return_value=True)
    tiny.finalize_tiny_merge = MagicMock(return_value=True)
    tiny.restore_tiny_exit = MagicMock(return_value=True)
    l1.merge_tiny_position = MagicMock(return_value=True)
    orchestrator = make_orchestrator([tiny, l1])

    orchestrator.execute_action(PrepareTinyMergeAction(
        controller_id="bot-a", executor_id=tiny.config.id, cycle_id="tiny-1", merge_id="merge-1"
    ))
    tiny.prepare_tiny_merge.assert_called_once_with("tiny-1", "merge-1")

    action = MergeTinyPositionAction(
        controller_id="bot-a", executor_id=l1.config.id, source_executor_id=tiny.config.id,
        cycle_id="tiny-1", merge_id="merge-1", remaining_amount=Decimal("0.4"), cost_quote=Decimal("40"),
    )
    orchestrator.execute_action(action)
    l1.merge_tiny_position.assert_not_called()  # source has not published a ready receipt

    tiny._tiny_merge_ready = True
    tiny._tiny_merge_id = "merge-1"
    tiny._tiny_merge_reconciled = True
    tiny._tiny_merge_remaining_amount = Decimal("0.4")
    tiny._tiny_merge_cost_basis = Decimal("40")
    orchestrator.execute_action(action)
    l1.merge_tiny_position.assert_called_once_with(
        merge_id="merge-1", cycle_id="tiny-1", source_executor_id=tiny.config.id,
        remaining_amount=Decimal("0.4"), cost_quote=Decimal("40"),
    )

    orchestrator.execute_action(FinalizeTinyMergeAction(
        controller_id="bot-a", executor_id=tiny.config.id, cycle_id="tiny-1", merge_id="merge-1"
    ))
    tiny.finalize_tiny_merge.assert_called_once_with("tiny-1", "merge-1", l1)
    orchestrator.execute_action(RestoreTinyExitAction(
        controller_id="bot-a", executor_id=tiny.config.id, cycle_id="tiny-1"
    ))
    tiny.restore_tiny_exit.assert_called_once_with("tiny-1")

    l1.merge_tiny_position.reset_mock()
    orchestrator.execute_action(MergeTinyPositionAction(
        controller_id="bot-a", executor_id=l1.config.id, source_executor_id=tiny.config.id,
        cycle_id="wrong-cycle", merge_id="merge-2", remaining_amount=Decimal("0.4"), cost_quote=Decimal("40"),
    ))
    l1.merge_tiny_position.assert_not_called()


def test_tiny_sell_lot_exposes_short_side_realized_pnl():
    from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExitLot

    lot = TinyExitLot(
        lot_id="tiny-sell", cycle_id="tiny-sell-1", side=TradeType.SELL,
        entry_quote=Decimal("60"), remaining_amount=Decimal("0.2"),
        exited_amount=Decimal("0.4"), exit_quote=Decimal("44"), fees_quote=Decimal("0.1"),
    )

    assert lot.realized_pnl_quote == Decimal("-4.1")


def test_brief_merge_contract_accepts_just_placed_tp_and_uses_its_remaining_amount():
    l1 = make_executor(id="l1-1")
    l1.place_take_profit_limit_order(Decimal("0.8"), Decimal("110"))

    assert merge(l1)
    assert l1._pending_l1_merge.price == Decimal("110")
    assert l1._pending_l1_merge.amount == Decimal("0.08")

    cancel_order(l1, "tp-order")
    replacement = l1._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.88")
    assert replacement[4] == Decimal("110")


@pytest.mark.parametrize("remaining,cost", [("0.61", "60"), ("0.6", "61")])
def test_merge_rejects_mismatched_source_receipt_quantities(remaining, cost):
    from hummingbot.strategy_v2.models.executor_actions import MergeTinyPositionAction

    tiny = make_tiny_with_tp()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    l1 = make_l1_with_tp()
    original_tp = l1._take_profit_limit_order
    orchestrator = make_orchestrator([tiny, l1])

    orchestrator.execute_action(MergeTinyPositionAction(
        controller_id="bot-a", executor_id=l1.config.id, source_executor_id=tiny.config.id,
        cycle_id="tiny-1", merge_id="merge-1",
        remaining_amount=Decimal(remaining), cost_quote=Decimal(cost),
    ))

    assert l1._take_profit_limit_order is original_tp
    assert l1._pending_l1_merge is None
    assert l1._applied_tiny_merge_ids == set()
    l1._strategy.cancel.assert_not_called()


def test_successful_merge_restore_is_rejected_without_extra_tiny_order():
    from hummingbot.strategy_v2.models.executor_actions import RestoreTinyExitAction

    tiny = make_tiny_with_tp()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    l1 = make_l1_with_tp()
    assert merge(l1, amount="0.6", cost="60")
    cancel_order(l1, "tp-order")
    create_tp_order(l1, "merged-tp", Decimal("1.6"), Decimal("110"))
    orchestrator = make_orchestrator([tiny, l1])

    orchestrator.execute_action(RestoreTinyExitAction(
        controller_id="bot-a", executor_id=tiny.config.id, cycle_id="tiny-1"
    ))

    assert tiny._take_profit_limit_order is None
    assert tiny._strategy.sell.call_count == 1
    assert not tiny._tiny_merge_restored


def test_historical_partial_canceled_l1_tp_fill_is_included_before_merge():
    l1 = make_l1_with_tp()
    fill_order(
        l1, "tp-order", "0.2", "110", "historical-partial", TradeType.SELL,
        trade_fee=AddedToCostTradeFee(percent=Decimal("0.001")),
    )
    cancel_order(l1, "tp-order")
    l1.place_take_profit_limit_order(Decimal("0.8"), Decimal("110"))
    create_tp_order(l1, "merged-tp", Decimal("0.8"), Decimal("110"))

    assert merge(l1)
    cancel_order(l1, "merged-tp")

    replacement = l1._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.88")
    assert replacement[4] == Decimal("110")
    l1_lot = l1.merged_exit_lots["l1-1"]
    assert l1_lot.exited_amount == Decimal("0.2")
    assert l1_lot.exit_quote == Decimal("22")
    assert l1_lot.fees_quote == Decimal("0.022")


def test_restore_then_second_prepare_publishes_new_actual_ready_receipt():
    tiny = make_tiny_with_tp()
    fill_order(tiny, "tp-order", "0.2", "105", "first-attempt-partial", TradeType.SELL)
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    assert tiny._tiny_merge_remaining_amount == Decimal("0.4")
    assert tiny.restore_tiny_exit("tiny-1")
    create_tp_order(tiny, "restored-tp", Decimal("0.4"), Decimal("105"))

    assert tiny.prepare_tiny_merge("tiny-1", "merge-2")
    assert not tiny._tiny_merge_reconciled
    cancel_order(tiny, "restored-tp")

    info = tiny.get_custom_info()
    assert info["tiny_merge_id"] == "merge-2"
    assert info["tiny_merge_ready"] is True
    assert info["tiny_merge_completed"] is False
    assert info["tiny_merge_remaining_amount"] == Decimal("0.4")
    assert info["tiny_merge_cost_basis"] == Decimal("40")
    assert info["tiny_merge_fill_checkpoint"] == ["first-attempt-partial"]


# Task 6: controller-owned merge sequencing and fallback.
from controllers.generic.pmm_mister_tiny import TinyCoordinator, TinyState
from hummingbot.strategy_v2.models.executor_actions import (
    FinalizeTinyMergeAction,
    MergeTinyPositionAction,
    RestoreTinyExitAction,
)
from tiny_executor_regression import make_tiny_controller


def make_merge_ready_controller(parent_closed=False, parent_missing=False):
    controller = make_tiny_controller()
    coordinator = TinyCoordinator()
    coordinator.state = TinyState.MERGE_CANCELLING
    coordinator.cycle_id = "tiny-1"
    coordinator.merge_id = "merge-1"
    coordinator.merge_source_executor_id = "tiny-source"
    controller._tiny_coordinator = coordinator
    tiny = SimpleNamespace(id="tiny-source", custom_info={
        "tiny_merge_ready": True,
        "tiny_merge_remaining_amount": "0.08",
        "tiny_merge_cost_quote": "7.92",
    })
    parent = None if parent_missing else SimpleNamespace(
        id="l1-parent",
        custom_info={"close_type": "TAKE_PROFIT" if parent_closed else None},
    )
    controller._tiny_executor_by_id = MagicMock(return_value=tiny)
    controller._tiny_parent_l1_executor = MagicMock(return_value=parent)
    return controller, tiny, parent


def test_merge_waits_for_tiny_cancel_checkpoint():
    controller = make_tiny_controller()
    controller._tiny_coordinator = TinyCoordinator()
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.merge_source_executor_id = "missing"
    controller._tiny_executor_by_id = MagicMock(return_value=SimpleNamespace(
        id="missing", custom_info={"tiny_merge_ready": False}
    ))

    assert controller.tiny_merge_actions() == []


def test_ready_checkpoint_targets_correct_parent_l1():
    controller, _, _ = make_merge_ready_controller()

    actions = controller.tiny_merge_actions()

    assert len(actions) == 1
    action = actions[0]
    assert isinstance(action, MergeTinyPositionAction)
    assert action.executor_id == "l1-parent"
    assert action.source_executor_id == "tiny-source"
    assert action.remaining_amount == Decimal("0.08")
    assert action.cost_quote == Decimal("7.92")


def test_l1_filled_before_merge_restores_original_tiny_tp():
    controller, _, _ = make_merge_ready_controller(parent_closed=True)

    actions = controller.tiny_merge_actions()

    assert len(actions) == 1
    assert isinstance(actions[0], RestoreTinyExitAction)
    assert actions[0].executor_id == "tiny-source"
    assert actions[0].cycle_id == "tiny-1"


def test_missing_l1_before_merge_restores_without_market_close():
    controller, _, _ = make_merge_ready_controller(parent_missing=True)

    actions = controller.tiny_merge_actions()

    assert actions == [RestoreTinyExitAction(
        controller_id="bot-a", executor_id="tiny-source", cycle_id="tiny-1"
    )]


def test_merge_decision_prepares_one_stable_source_checkpoint():
    from hummingbot.strategy_v2.models.executor_actions import PrepareTinyMergeAction
    from tiny_executor_regression import l1_band, standard_info, tiny_info

    controller = make_tiny_controller()
    band = l1_band(generation=2)
    config = controller.build_tiny_executor_config(TradeType.BUY, band, Decimal("700"))
    tiny = tiny_info(config, filled="0.2", entry_finished=True, tp_open=True, tp_price="710")
    parent = standard_info("l1-buy", TradeType.BUY, trading=True)
    controller.executors_info = [tiny, parent]

    actions = controller.tiny_actions_for_l1(band, Decimal("700"), 100.0)

    assert len(actions) == 1
    assert isinstance(actions[0], PrepareTinyMergeAction)
    assert actions[0].executor_id == tiny.id
    assert actions[0].cycle_id == config.tiny.cycle_id
    merge_id = actions[0].merge_id
    assert merge_id
    assert controller._tiny_coordinator.merge_source_executor_id == tiny.id
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 101.0) == []
    assert controller._tiny_coordinator.merge_id == merge_id


def test_finalize_waits_for_open_l1_receipt_then_notes_exactly_once():
    controller, tiny, parent = make_merge_ready_controller()
    parent.custom_info.update(applied_tiny_merge_ids=[], take_profit_order_open=False)

    assert isinstance(controller.tiny_merge_actions()[0], MergeTinyPositionAction)

    parent.custom_info["applied_tiny_merge_ids"] = ["merge-1"]
    assert controller.tiny_merge_actions() == []

    parent.custom_info["take_profit_order_open"] = True
    finalize = controller.tiny_merge_actions()
    assert finalize == [FinalizeTinyMergeAction(
        controller_id="bot-a", executor_id="tiny-source", cycle_id="tiny-1", merge_id="merge-1"
    )]
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING
    assert controller._tiny_coordinator.cooldown_until == 0

    tiny.custom_info.update(tiny_merge_ready=False, tiny_merge_finalized=True)
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.MERGED
    assert controller._tiny_coordinator.applied_merge_ids == {"merge-1"}
    assert controller._tiny_coordinator.cooldown_until == 160.0
    snapshot = vars(controller._tiny_coordinator).copy()
    snapshot["applied_merge_ids"] = controller._tiny_coordinator.applied_merge_ids.copy()
    assert controller.tiny_merge_actions() == []
    assert vars(controller._tiny_coordinator) == snapshot


def test_final_review_tiny_tp_completed_during_cancel_uses_tp_close_not_merge():
    controller, tiny, _ = make_merge_ready_controller()
    tiny.custom_info.update(tiny_merge_ready=False, tiny_merge_completed=True)

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.TP_WAIT_REFRESH
    assert controller._tiny_coordinator.applied_merge_ids == set()
    assert controller._tiny_coordinator.cooldown_until == 160.0


def test_restored_tiny_checkpoint_resumes_original_tp_lifecycle():
    controller, tiny, _ = make_merge_ready_controller()
    tiny.custom_info.update(tiny_merge_ready=False, tiny_merge_restored=True)

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.TP_ACTIVE
    assert controller._tiny_coordinator.cooldown_until == 0


def test_restored_tiny_does_not_immediately_prepare_same_merge_again():
    from tiny_executor_regression import l1_band, standard_info, tiny_info

    controller = make_tiny_controller()
    band = l1_band()
    config = controller.build_tiny_executor_config(TradeType.BUY, band, Decimal("700"))
    tiny = tiny_info(config, filled="0.2", entry_finished=True, tp_open=True, tp_price="710")
    tiny.custom_info.update(tiny_merge_restored=True, tiny_merge_ready=False)
    parent = standard_info("l1-buy", TradeType.BUY, trading=True)
    controller.executors_info = [tiny, parent]
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.cycle_id = config.tiny.cycle_id
    controller._tiny_coordinator.merge_id = "merge-1"
    controller._tiny_coordinator.merge_source_executor_id = tiny.id

    assert controller.tiny_actions_for_l1(band, Decimal("700"), 100.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_ACTIVE
    assert controller.tiny_actions_for_l1(band, Decimal("700"), 101.0) == []
    assert controller._tiny_coordinator.state == TinyState.TP_ACTIVE


def test_done_parent_without_close_type_restores_before_merge():
    controller, _, parent = make_merge_ready_controller()
    parent.is_done = True
    parent.is_active = False
    parent.custom_info.update(
        take_profit_order_open=False, remaining_position_amount=Decimal("0")
    )

    actions = controller.tiny_merge_actions()

    assert len(actions) == 1
    assert isinstance(actions[0], RestoreTinyExitAction)


@pytest.mark.parametrize("failure", [
    "missing_source", "source_unknown", "parent_unknown", "stale_merge", "stale_cycle",
    "stale_pending", "invalid_amount",
])
def test_unknown_missing_or_stale_merge_checkpoint_enters_reconcile(failure):
    controller, tiny, parent = make_merge_ready_controller()
    if failure == "missing_source":
        controller._tiny_executor_by_id = MagicMock(return_value=None)
    elif failure == "source_unknown":
        tiny.custom_info["tiny_merge_reconciliation_required"] = True
    elif failure == "parent_unknown":
        parent.custom_info["tiny_merge_reconciliation_required"] = True
    elif failure == "stale_merge":
        tiny.custom_info["tiny_merge_id"] = "other-merge"
    elif failure == "stale_cycle":
        tiny.custom_info["tiny_cycle_id"] = "other-cycle"
    elif failure == "stale_pending":
        tiny.custom_info["tiny_merge_pending"] = False
    else:
        tiny.custom_info["tiny_merge_remaining_amount"] = "-0.08"

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE


def test_reconcile_suppresses_new_tiny_entries_without_touching_l1_tp():
    from tiny_executor_regression import l1_band, standard_info

    controller = make_tiny_controller()
    controller._tiny_coordinator.state = TinyState.RECONCILE
    parent = standard_info("l1-buy", TradeType.BUY, trading=True)
    parent.custom_info.update(take_profit_order_open=True, take_profit_order_price="705")
    controller.executors_info = [parent]

    assert controller.tiny_actions_for_l1(l1_band(), Decimal("700"), 100.0) == []
    assert parent.custom_info["take_profit_order_open"] is True
    assert parent.custom_info["take_profit_order_price"] == "705"


def test_real_parent_lookup_uses_configured_l1_id_and_direction():
    from tiny_executor_regression import l1_band, standard_info, tiny_info

    controller = make_tiny_controller()
    band = l1_band()
    config = controller.build_tiny_executor_config(TradeType.BUY, band, Decimal("700"))
    tiny = tiny_info(config, filled="0.2", entry_finished=True)
    tiny.custom_info.update(
        tiny_merge_ready=True,
        tiny_merge_remaining_amount=Decimal("0.08"),
        tiny_merge_cost_quote=Decimal("7.92"),
    )
    parent = standard_info("l1-buy", TradeType.SELL, trading=True)
    parent.custom_info.update(close_type=None, take_profit_order_open=True)
    controller.executors_info = [tiny, parent, standard_info("other-l1", TradeType.BUY)]
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.cycle_id = config.tiny.cycle_id
    controller._tiny_coordinator.merge_id = "merge-1"
    controller._tiny_coordinator.merge_source_executor_id = tiny.id

    actions = controller.tiny_merge_actions()
    assert isinstance(actions[0], RestoreTinyExitAction)
    assert actions[0].executor_id == tiny.id

    parent.config.side = TradeType.BUY
    assert controller.tiny_merge_actions()[0].executor_id == "l1-buy"


def test_parent_lost_after_merge_action_reconciles_instead_of_restoring():
    controller, _, _ = make_merge_ready_controller()
    assert isinstance(controller.tiny_merge_actions()[0], MergeTinyPositionAction)

    controller._tiny_parent_l1_executor = MagicMock(return_value=None)
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE


def test_applied_merge_with_done_parent_reconciles_without_finalize_or_restore():
    controller, _, parent = make_merge_ready_controller()
    parent.is_done = True
    parent.is_active = False
    parent.custom_info.update(
        applied_tiny_merge_ids=["merge-1"],
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
    )

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE


def make_acknowledged_merged_l1():
    l1 = make_l1_with_tp()
    assert merge(l1)
    cancel_order(l1, "tp-order")
    create_tp_order(l1, "merged-tp", Decimal("1.08"), Decimal("110"))
    return l1


def test_merged_l1_exposes_total_remaining_and_unchanged_original_tp():
    l1 = make_acknowledged_merged_l1()

    info = l1.get_custom_info()
    assert l1.amount_to_close == Decimal("1.08")
    assert l1.config.triple_barrier_config.take_profit == Decimal("0.001")
    assert l1._take_profit_limit_order.price == Decimal("110")
    assert info["merged_tiny_remaining_amount"] == Decimal("0.08")
    assert info["merged_tiny_cycle_ids"] == ["tiny-1"]
    assert info["applied_tiny_merge_ids"] == ["merge-1"]


def test_merged_early_stop_closes_total_and_allocates_fill_to_virtual_lots():
    import asyncio

    l1 = make_acknowledged_merged_l1()
    l1.early_stop()
    asyncio.run(l1.control_close_order())

    close = l1._strategy.sell.call_args_list[-1].args
    assert close[2] == Decimal("1.08")
    assert close[3] == OrderType.MARKET
    fill_order(l1, "unused-tp", "0.54", "109", "early-stop-fill", TradeType.SELL)

    assert l1.amount_to_close == Decimal("0.54")
    assert l1.merged_exit_lots["l1-1"].exited_amount == Decimal("0.50")
    assert l1.merged_exit_lots["tiny-source"].exited_amount == Decimal("0.04")
    assert l1.merged_exit_lots["tiny-source"].remaining_amount == Decimal("0.04")


def test_merged_loss_exit_uses_total_and_proportionally_updates_tiny_lot():
    from unittest.mock import patch

    from hummingbot.strategy_v2.executors.position_executor.loss_exit import LossExitState

    l1 = make_acknowledged_merged_l1()
    l1._loss_exit = MagicMock()
    l1._loss_exit.state = LossExitState.ACTIVATING
    l1._loss_exit_activated = True
    l1._strategy.sell.side_effect = ["loss-exit"]
    with patch.object(PositionExecutor, "_get_loss_exit_price", return_value=Decimal("90")):
        l1._place_loss_exit_order()

    loss_exit = l1._strategy.sell.call_args_list[-1].args
    assert loss_exit[2] == Decimal("1.08")
    assert loss_exit[4] == Decimal("90")
    fill_order(l1, "loss-exit", "0.54", "90", "loss-exit-fill", TradeType.SELL)
    assert l1.amount_to_close == Decimal("0.54")
    assert l1.merged_exit_lots["tiny-source"].exited_amount == Decimal("0.04")


def test_merged_position_hold_cancels_only_l1_tp_and_keeps_total_without_market_close():
    import asyncio
    from unittest.mock import AsyncMock

    l1 = make_acknowledged_merged_l1()
    l1._sleep = AsyncMock()
    l1._strategy.cancel.reset_mock()
    sell_count = l1._strategy.sell.call_count

    l1.early_stop(keep_position=True)
    asyncio.run(l1.control_shutdown_process())

    assert l1.close_type == CloseType.POSITION_HOLD
    assert l1.amount_to_close == Decimal("1.08")
    assert l1._close_order is None
    assert l1._strategy.sell.call_count == sell_count
    assert l1._strategy.cancel.call_count == 2
    l1._strategy.cancel.assert_any_call(
        connector_name="binance_paper_trade", trading_pair="ETH-USDT", order_id="merged-tp"
    )

    from hummingbot.strategy_v2.executors.executor_orchestrator import PositionHold

    complete_order(l1, "open-order", "1")
    cancel_order(l1, "merged-tp")
    asyncio.run(l1.control_shutdown_process())
    held = PositionHold("binance_paper_trade", "ETH-USDT", TradeType.BUY)
    held.add_orders_from_executor(SimpleNamespace(
        id=l1.config.id, config=l1.config,
        custom_info={"held_position_orders": l1._held_position_orders},
    ))
    assert held.net_amount_base == Decimal("1.08")
    assert held.buy_amount_base == Decimal("1.08")
    assert held.sell_amount_base == Decimal("0")


def test_merged_position_hold_does_not_double_count_combined_exit_fills():
    from hummingbot.strategy_v2.executors.executor_orchestrator import PositionHold

    l1 = make_acknowledged_merged_l1()
    fill_order(l1, "merged-tp", "0.54", "110", "combined-exit", TradeType.SELL)
    l1._held_position_orders = l1._collect_held_position_orders()

    held = PositionHold("binance_paper_trade", "ETH-USDT", TradeType.BUY)
    held.add_orders_from_executor(SimpleNamespace(
        id=l1.config.id, config=l1.config,
        custom_info={"held_position_orders": l1._held_position_orders},
    ))

    assert l1.amount_to_close == Decimal("0.54")
    assert held.net_amount_base == Decimal("0.54")
    assert held.buy_amount_base == Decimal("1.08")
    assert held.sell_amount_base == Decimal("0.54")


def test_effectivization_targets_only_merged_l1_with_position_hold():
    from tiny_executor_regression import standard_info

    controller = make_tiny_controller()
    merged_l1 = standard_info("l1-parent", TradeType.BUY, trading=True)
    merged_l1.custom_info.update(
        merged_tiny_remaining_amount=Decimal("0.08"),
        merged_tiny_cycle_ids=["tiny-1"],
        remaining_position_amount=Decimal("1.08"),
    )
    controller.processed_data = {
        "executors_to_refresh": [], "executors_to_effectivize": [merged_l1],
    }

    actions = controller.stop_actions_proposal()

    assert len(actions) == 1
    assert actions[0].executor_id == "l1-parent"
    assert actions[0].keep_position is True


# Task 6 review: conflicting receipts and bounded dispatch.
@pytest.mark.parametrize("field,value", [
    ("merge_id", "other-merge"),
    ("cycle_id", "other-cycle"),
    ("source_executor_id", "other-source"),
])
def test_conflicting_parent_pending_receipt_enters_reconcile_without_touching_tp(field, value):
    controller, _, parent = make_merge_ready_controller()
    pending = {
        "merge_id": "merge-1", "cycle_id": "tiny-1", "source_executor_id": "tiny-source",
    }
    pending[field] = value
    parent.custom_info.update(
        pending_l1_merge=pending,
        take_profit_order_open=True,
        take_profit_order_price="110",
    )

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE
    assert parent.custom_info["take_profit_order_open"] is True
    assert parent.custom_info["take_profit_order_price"] == "110"
    assert parent.custom_info["pending_l1_merge"] == pending


def test_matching_parent_pending_receipt_waits_without_duplicate_dispatch():
    controller, _, parent = make_merge_ready_controller()
    parent.custom_info["pending_l1_merge"] = {
        "merge_id": "merge-1", "cycle_id": "tiny-1", "source_executor_id": "tiny-source",
    }

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING


def test_no_receipt_loop_dispatches_once_then_valid_receipt_finalizes():
    controller, _, parent = make_merge_ready_controller()
    parent.custom_info.update(applied_tiny_merge_ids=[], take_profit_order_open=False)

    first = controller.tiny_merge_actions()
    assert len(first) == 1
    assert isinstance(first[0], MergeTinyPositionAction)
    assert controller.tiny_merge_actions() == []
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING

    parent.custom_info.update(
        applied_tiny_merge_ids=["merge-1"], take_profit_order_open=True,
    )
    actions = controller.tiny_merge_actions()
    assert actions == [FinalizeTinyMergeAction(
        controller_id="bot-a", executor_id="tiny-source", cycle_id="tiny-1", merge_id="merge-1"
    )]


def test_legitimate_new_merge_id_resets_dispatch_tracking():
    controller, tiny, _ = make_merge_ready_controller()

    assert isinstance(controller.tiny_merge_actions()[0], MergeTinyPositionAction)
    assert controller.tiny_merge_actions() == []

    controller._tiny_coordinator.merge_id = "merge-2"
    tiny.custom_info["tiny_merge_id"] = "merge-2"
    actions = controller.tiny_merge_actions()
    assert len(actions) == 1
    assert isinstance(actions[0], MergeTinyPositionAction)
    assert actions[0].merge_id == "merge-2"


@pytest.mark.parametrize("rejection", [
    {"tiny_merge_rejected_merge_id": "merge-1"},
    {"tiny_merge_rejected": True},
])
def test_explicitly_rejected_dispatch_enters_reconcile(rejection):
    controller, _, parent = make_merge_ready_controller()
    parent.custom_info["take_profit_order_open"] = True
    assert isinstance(controller.tiny_merge_actions()[0], MergeTinyPositionAction)

    parent.custom_info.update(rejection)
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE
    assert parent.custom_info["take_profit_order_open"] is True


def make_custom_info_parent_controller(tiny_side=TradeType.BUY, parent_side=TradeType.BUY):
    from tiny_executor_regression import standard_info

    controller = make_tiny_controller()
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.cycle_id = "tiny-1"
    controller._tiny_coordinator.merge_id = "merge-1"
    controller._tiny_coordinator.merge_source_executor_id = "tiny-source"
    info = {
        "tiny_managed": True,
        "tiny_parent_l1_executor_id": "l1-parent",
        "tiny_merge_ready": True,
        "tiny_merge_pending": True,
        "tiny_merge_remaining_amount": Decimal("0.08"),
        "tiny_merge_cost_quote": Decimal("7.92"),
    }
    if tiny_side is not None:
        info["tiny_side"] = tiny_side
    tiny = SimpleNamespace(
        id="tiny-source", config=SimpleNamespace(tiny=None), custom_info=info,
    )
    parent = standard_info("l1-parent", parent_side or TradeType.BUY, trading=True)
    parent.config.side = parent_side
    parent.custom_info.update(close_type=None, take_profit_order_open=True)
    if parent_side is not None:
        parent.custom_info["side"] = parent_side
    controller.executors_info = [tiny, parent]
    return controller, tiny, parent


@pytest.mark.parametrize("tiny_side,parent_side", [
    (TradeType.SELL, TradeType.BUY),
    (None, TradeType.BUY),
    (TradeType.BUY, None),
])
def test_custom_info_parent_fallback_requires_exact_direction(tiny_side, parent_side):
    controller, _, parent = make_custom_info_parent_controller(tiny_side, parent_side)

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE
    assert parent.custom_info["take_profit_order_open"] is True


def test_custom_info_parent_fallback_rejects_conflicting_side_metadata():
    controller, _, parent = make_custom_info_parent_controller(TradeType.BUY, TradeType.BUY)
    parent.custom_info["side"] = TradeType.SELL

    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE


def test_custom_info_parent_fallback_accepts_matching_direction():
    controller, _, _ = make_custom_info_parent_controller(TradeType.BUY, TradeType.BUY)

    actions = controller.tiny_merge_actions()

    assert len(actions) == 1
    assert isinstance(actions[0], MergeTinyPositionAction)
    assert actions[0].executor_id == "l1-parent"
