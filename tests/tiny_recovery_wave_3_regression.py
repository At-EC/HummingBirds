import asyncio
import json
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from executor_recovery_store_regression import valid_payload
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.strategy_v2.controllers.executor_recovery import ExecutorRecoveryStore
from hummingbot.strategy_v2.controllers.recovery_coordinator import RecoveryCoordinator
from hummingbot.strategy_v2.executors.position_executor.recovery import (
    ExecutorRuntimeRestorer,
    RecoveryBlocked,
)
from tiny_executor_regression import cancel_entry
from tiny_merge_regression import (
    cancel_order,
    create_tp_order,
    fill_order,
    make_l1_with_tp,
    make_tiny_with_tp,
)
from tiny_recovery_regression import restored_executor, snapshots_for


def payload_for(record):
    payload = valid_payload()
    payload.update({
        "connector_name": "binance_paper_trade",
        "trading_pair": "ETH-USDT",
        "executors": [record],
    })
    return payload


def remove_wave_3_fields(record):
    record.pop("tiny_historical_exit_orders", None)
    record.pop("tiny_exit_history_version", None)
    record.pop("tiny_exit_history_complete", None)
    for field in ("open_order", "take_profit_order", "close_order"):
        order = record.get(field)
        if order is not None:
            order.pop("fills", None)
            order.pop("aggregate_baseline", None)
            order.pop("fees_quote", None)
    return record


def restored_tiny(original):
    restored = restored_executor(original)
    connector = restored.connectors[restored.config.connector_name]
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: amount
    connector.quantize_order_price.side_effect = lambda trading_pair, price: price
    return restored


def coordinator_for(payload, snapshots):
    directory = tempfile.TemporaryDirectory()
    store = ExecutorRecoveryStore("bot-a", Path(directory.name))
    store.save(payload_for(payload))
    adapter = MagicMock()
    adapter.fetch_order_snapshot = AsyncMock(side_effect=lambda order_id: snapshots[order_id])
    adapter.fetch_open_order_ids = AsyncMock(return_value=set(snapshots))
    coordinator = RecoveryCoordinator(store, lambda: adapter, ExecutorRuntimeRestorer)
    return directory, coordinator, adapter


def test_wave_3_terminal_tiny_entry_with_active_tp_restores_complete_marked_snapshot():
    original = make_tiny_with_tp()
    cancel_entry(original)
    record = original.snapshot_recovery_state()
    assert record["tiny_exit_history_version"] == 1
    assert record["tiny_exit_history_complete"] is True
    assert record["open_order"] is None
    assert record["tiny_runtime"]["entry_terminal"] is True
    assert record["tiny_runtime"]["filled_amount"] == "0.6"
    snapshots = snapshots_for(record)
    restored = restored_tiny(original)
    directory, coordinator, adapter = coordinator_for(record, snapshots)
    try:
        asyncio.run(coordinator.reconcile([restored]))
    finally:
        directory.cleanup()

    assert coordinator.state == "READY"
    assert restored._open_order is None
    assert restored._tiny_entry_terminal is True
    assert restored._tiny_entry_finished is True
    assert restored._tiny_filled_amount == Decimal("0.6")
    assert restored._take_profit_limit_order.order_id == "tp-order"
    assert restored.amount_to_close == Decimal("0.6")
    adapter.fetch_order_snapshot.assert_called_once_with("tp-order")
    restored.control_open_order()
    restored._strategy.buy.assert_not_called()
    restored._strategy.sell.assert_not_called()
    restored._strategy.cancel.assert_not_called()


def historical_replacement_record():
    original = make_tiny_with_tp(tp_price="100.100")
    cancel_entry(original)
    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(original, "tp-order", "0.2", "100.1", "historical-fill", TradeType.SELL, trade_fee=fee)
    fill_order(original, "tp-order", "0.2", "100.1", "historical-fill", TradeType.SELL, trade_fee=fee)
    assert original.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(original, "tp-order")
    cancel_order(original, "tp-order")
    assert original.restore_tiny_exit("tiny-1")
    create_tp_order(original, "restored-tp", Decimal("0.4"), Decimal("100.1"))
    return original


def test_wave_3_historical_tiny_tp_fills_restore_exactly_without_oversized_renewal():
    original = historical_replacement_record()
    expected_totals = original._current_l1_exit_totals(
        fill_events=original._tiny_exit_fill_events
    )
    assert expected_totals[0] == Decimal("0.2")
    assert expected_totals[1] == Decimal("20.02")
    assert expected_totals[2] == Decimal("0.02002")
    record = original.snapshot_recovery_state()

    history = record["tiny_historical_exit_orders"]
    assert len(history) == 1
    assert history[0]["record_kind"] == "tiny_historical_exit"
    assert history[0]["client_order_id"] == "tp-order"
    assert history[0]["original_amount"] == "0.6"
    assert history[0]["filled_amount"] == "0.2"
    assert history[0]["executed_amount_quote"] == "20.02"
    assert history[0]["fees_quote"] == "0.02002"
    assert [fill["trade_id"] for fill in history[0]["fills"]] == ["historical-fill"]
    from hummingbot.strategy_v2.controllers.executor_recovery import validate_recovery_payload
    validate_recovery_payload(payload_for(record))

    restored = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))

    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected_totals
    assert restored.amount_to_close == Decimal("0.4")
    assert restored._tiny_merge_cost_basis == original._tiny_merge_cost_basis
    assert restored._take_profit_limit_order.order_id == "restored-tp"
    assert restored._take_profit_limit_order.order.amount == Decimal("0.4")
    assert restored._open_order is None

    restored.control_barriers()
    restored._strategy.sell.assert_not_called()
    restored._strategy.buy.assert_not_called()
    restored._strategy.cancel.assert_not_called()

    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(restored, "tp-order", "0.2", "100.1", "historical-fill", TradeType.SELL, trade_fee=fee)
    cancel_order(restored, "tp-order")
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected_totals
    assert restored.amount_to_close == Decimal("0.4")


def test_wave_3_ambiguous_old_history_blocks_instead_of_inventing_fills():
    original = historical_replacement_record()
    record = remove_wave_3_fields(original.snapshot_recovery_state())
    assert record["tiny_runtime"]["fill_checkpoint"] == ["historical-fill"]
    payload = payload_for(record)
    restored = restored_tiny(original)

    with tempfile.TemporaryDirectory() as directory:
        store = ExecutorRecoveryStore("bot-a", Path(directory))
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store.path.write_text(json.dumps(payload), encoding="utf-8")
        adapter = MagicMock()
        adapter.fetch_order_snapshot = AsyncMock(
            side_effect=lambda order_id: snapshots_for(record)[order_id]
        )
        adapter.fetch_open_order_ids = AsyncMock(return_value={"restored-tp"})
        coordinator = RecoveryCoordinator(store, lambda: adapter, ExecutorRuntimeRestorer)
        asyncio.run(coordinator.reconcile([restored]))

    assert coordinator.state == "BLOCKED"
    assert "history" in coordinator.diagnostics()["error"].lower()
    restored._strategy.sell.assert_not_called()
    restored._strategy.buy.assert_not_called()
    restored._strategy.cancel.assert_not_called()


def test_wave_3_duplicate_historical_trade_checkpoint_is_rejected():
    record = historical_replacement_record().snapshot_recovery_state()
    fill = record["tiny_historical_exit_orders"][0]["fills"][0]
    record["tiny_historical_exit_orders"][0]["fills"].append(fill.copy())
    from hummingbot.strategy_v2.controllers.executor_recovery import validate_recovery_payload
    with pytest.raises(ValueError, match="duplicate.*trade"):
        validate_recovery_payload(payload_for(record))


def test_wave_3_non_tiny_missing_open_with_tp_remains_blocked():
    ordinary = make_l1_with_tp()
    record = ordinary.snapshot_recovery_state()
    record["open_order"] = None
    restored = restored_executor(ordinary)

    with pytest.raises(RecoveryBlocked, match="Open order snapshot is missing"):
        ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))
