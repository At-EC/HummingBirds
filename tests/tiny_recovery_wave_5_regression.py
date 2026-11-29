import asyncio
import json
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.strategy_v2.controllers.executor_recovery import ExecutorRecoveryStore
from hummingbot.strategy_v2.controllers.recovery_coordinator import RecoveryCoordinator
from hummingbot.strategy_v2.executors.position_executor.recovery import ExecutorRuntimeRestorer
from tiny_executor_regression import cancel_entry
from tiny_merge_regression import cancel_order, create_tp_order, fill_order, make_tiny_with_tp
from tiny_recovery_regression import snapshots_for
from tiny_recovery_wave_3_regression import payload_for, restored_tiny
from tiny_recovery_wave_4_regression import strip_to_legacy


def blocked_coordinator_for(record):
    directory = tempfile.TemporaryDirectory()
    store = ExecutorRecoveryStore("bot-a", Path(directory.name))
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(json.dumps(payload_for(record)), encoding="utf-8")
    adapter = MagicMock()
    snapshots = snapshots_for(record)
    adapter.fetch_order_snapshot = AsyncMock(side_effect=lambda order_id: snapshots[order_id])
    adapter.fetch_open_order_ids = AsyncMock(return_value=set(snapshots))
    coordinator = RecoveryCoordinator(store, lambda: adapter, ExecutorRuntimeRestorer)
    return directory, coordinator


def test_wave_5_ordinary_legacy_cancel_replacement_without_merge_metadata_blocks():
    original = make_tiny_with_tp()
    cancel_entry(original)
    fill_order(original, "tp-order", "0.2", "105", "ordinary-old-fill", TradeType.SELL)
    cancel_order(original, "tp-order")
    original.place_take_profit_limit_order(amount=Decimal("0.4"), price=Decimal("105"))
    create_tp_order(original, "restored-tp", Decimal("0.4"), Decimal("105"))
    record = strip_to_legacy(original.snapshot_recovery_state())
    runtime = record["tiny_runtime"]
    assert runtime["merge_order_id"] is None
    assert runtime["fill_checkpoint"] == []
    restored = restored_tiny(original)
    directory, coordinator = blocked_coordinator_for(record)
    try:
        asyncio.run(coordinator.reconcile([restored]))
    finally:
        directory.cleanup()

    assert coordinator.state == "BLOCKED"
    assert "history" in coordinator.diagnostics()["error"].lower()
    restored._strategy.buy.assert_not_called()
    restored._strategy.sell.assert_not_called()
    restored._strategy.cancel.assert_not_called()


def test_wave_5_aggregate_delta_and_later_baseline_details_are_exact_and_stable():
    original = make_tiny_with_tp(tp_price="100.100")
    cancel_entry(original)
    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(original, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    record = original.snapshot_recovery_state()
    record["take_profit_order"]["fees_quote"] = str(
        original._take_profit_limit_order.cum_fees_quote
    )
    record = strip_to_legacy(record, preserve_fees=True, keep_marker=True)
    restored = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))
    order = restored._take_profit_limit_order.order
    detailed_update = order.update_with_trade_update
    aggregate_trade_ids = set()

    def aggregate_update(update):
        if update.trade_id in aggregate_trade_ids:
            return
        aggregate_trade_ids.add(update.trade_id)
        order.executed_amount_base += update.fill_base_amount
        order.executed_amount_quote += update.fill_quote_amount

    order.update_with_trade_update = aggregate_update
    fill_order(restored, "tp-order", "0.1", "100.1", "aggregate-new", TradeType.SELL, trade_fee=fee)
    fill_order(restored, "tp-order", "0.1", "100.1", "aggregate-new", TradeType.SELL, trade_fee=fee)

    expected = (Decimal("0.3"), Decimal("30.03"), Decimal("0.03003"))
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected
    assert restored.amount_to_close == Decimal("0.3")

    order.update_with_trade_update = detailed_update
    fill_order(restored, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected
    assert restored.amount_to_close == Decimal("0.3")

    restored._strategy.sell.side_effect = ["right-sized-replacement"]
    restored.control_barriers()
    restored._strategy.cancel.assert_called_once_with(
        connector_name="binance_paper_trade", trading_pair="ETH-USDT", order_id="tp-order"
    )
    restored._strategy.sell.assert_not_called()
    cancel_order(restored, "tp-order")
    replacement = restored._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.3")
    assert replacement[4] == Decimal("100.1")
    create_tp_order(restored, "right-sized-replacement", Decimal("0.3"), Decimal("100.1"))
    cancel_count = restored._strategy.cancel.call_count
    sell_count = restored._strategy.sell.call_count
    restored.control_barriers()
    restored.control_barriers()
    assert restored._strategy.cancel.call_count == cancel_count
    assert restored._strategy.sell.call_count == sell_count
