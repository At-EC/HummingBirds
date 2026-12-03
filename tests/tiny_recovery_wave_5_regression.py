import asyncio
import json
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from hummingbot.connector.exchange.paper_trade.paper_order_recovery import PaperOrderRecoveryAdapter
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.strategy_v2.controllers.executor_recovery import (
    ExecutorRecoveryStore,
    validate_recovery_payload,
)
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


def test_wave_5_late_baseline_fill_snapshot_conserves_totals_across_saves(tmp_path):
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
    order.update_with_trade_update = detailed_update
    fill_order(restored, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    cancel_order(restored, "tp-order")

    expected = (Decimal("0.3"), Decimal("30.03"), Decimal("0.03003"))
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected
    assert restored.amount_to_close == Decimal("0.3")

    store = ExecutorRecoveryStore("bot-a", tmp_path / "store")
    saved_record = ExecutorRuntimeRestorer.snapshot(restored)
    validate_recovery_payload(payload_for(saved_record))
    store.save(payload_for(saved_record))

    history = saved_record["tiny_historical_exit_orders"][0]
    assert history["original_amount"] == "0.6"
    assert history["filled_amount"] == "0.3"
    assert history["executed_amount_quote"] == "30.03"
    assert history["fees_quote"] == "0.03003"
    assert [fill["trade_id"] for fill in history["fills"]] == ["aggregate-new"]
    assert history["aggregate_baseline"]["trade_ids"] == ["legacy-fill"]

    restarted = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restarted, store.load()["executors"][0], {})
    assert restarted._current_l1_exit_totals(
        fill_events=restarted._tiny_exit_fill_events
    ) == expected
    assert restarted.amount_to_close == Decimal("0.3")

    second_record = ExecutorRuntimeRestorer.snapshot(restarted)
    assert second_record["tiny_historical_exit_orders"] == saved_record["tiny_historical_exit_orders"]
    validate_recovery_payload(payload_for(second_record))
    store.save(payload_for(second_record))


async def test_wave_5_current_tp_late_baseline_fill_uses_shared_conservation(tmp_path):
    original = make_tiny_with_tp(tp_price="100.100")
    cancel_entry(original)
    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(original, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    record = strip_to_legacy(original.snapshot_recovery_state(), preserve_fees=True, keep_marker=True)
    record["take_profit_order"]["fees_quote"] = "0.02002"
    restored = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))

    # The baseline trade arrives later as details while the current TP remains active.
    fill_order(restored, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    assert restored._take_profit_limit_order is not None
    expected = (Decimal("0.2"), Decimal("20.02"), Decimal("0.02002"))
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected
    assert restored.amount_to_close == Decimal("0.4")

    current_record = ExecutorRuntimeRestorer.snapshot(restored)
    store = ExecutorRecoveryStore("bot-a", tmp_path / "store")
    store.save(payload_for(current_record))
    db_path = tmp_path / "paper.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE OrderStatus (order_id TEXT, status TEXT, timestamp REAL)")
        connection.execute("CREATE TABLE TradeFill (order_id TEXT, exchange_trade_id TEXT)")
        connection.executemany(
            "INSERT INTO OrderStatus (order_id, status, timestamp) VALUES (?, ?, ?)",
            [("tp-order", "SellOrderCreated", 1000), ("tp-order", "OrderFilled", 1001)],
        )
        connection.execute(
            "INSERT INTO TradeFill (order_id, exchange_trade_id) VALUES (?, ?)",
            ("tp-order", "legacy-fill"),
        )
    adapter = PaperOrderRecoveryAdapter(store.load(), db_path)
    snapshot = await adapter.fetch_order_snapshot("tp-order")

    restarted = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restarted, store.load()["executors"][0], {"tp-order": snapshot})

    current_tp = current_record["take_profit_order"]
    assert current_tp["original_amount"] == "0.6"
    assert current_tp["filled_amount"] == "0.2"
    assert current_tp["executed_amount_quote"] == "20.02"
    assert current_tp["fees_quote"] == "0.02002"
    assert current_tp["fills"] == []
    assert current_tp["fill_checkpoint"]["trade_ids"] == ["legacy-fill"]
    assert current_tp["aggregate_baseline"]["trade_ids"] == ["legacy-fill"]
    assert restarted.amount_to_close == Decimal("0.4")

    saved_record = ExecutorRuntimeRestorer.snapshot(restarted)
    validate_recovery_payload(payload_for(saved_record))
    store.save(payload_for(saved_record))
    history = saved_record["tiny_historical_exit_orders"]
    assert len(history) == 1
    assert history[0]["filled_amount"] == "0.2"
    assert history[0]["executed_amount_quote"] == "20.02"
    assert history[0]["fees_quote"] == "0.02002"
    assert history[0]["fill_checkpoint"]["trade_ids"] == ["legacy-fill"]

    second_restart = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(second_restart, store.load()["executors"][0], {})
    assert second_restart.amount_to_close == Decimal("0.4")
    second_record = ExecutorRuntimeRestorer.snapshot(second_restart)
    assert second_record["tiny_historical_exit_orders"] == history
    validate_recovery_payload(payload_for(second_record))
    store.save(payload_for(second_record))


async def test_wave_5_current_tp_late_fill_does_not_invent_filled_status(tmp_path):
    original = make_tiny_with_tp(entry="0.3", tp_price="100.100")
    cancel_entry(original)
    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(original, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    record = strip_to_legacy(original.snapshot_recovery_state(), preserve_fees=True, keep_marker=True)
    record["take_profit_order"]["fees_quote"] = "0.02002"
    restored = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))

    order = restored._take_profit_limit_order.order
    assert order.amount == Decimal("0.3")
    fill_order(restored, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    assert order.is_filled
    assert order.current_state != OrderState.FILLED
    assert restored._take_profit_limit_order is not None
    assert restored.amount_to_close == Decimal("0.1")

    current_record = ExecutorRuntimeRestorer.snapshot(restored)
    store = ExecutorRecoveryStore("bot-a", tmp_path / "store")
    store.save(payload_for(current_record))
    db_path = tmp_path / "paper.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE OrderStatus (order_id TEXT, status TEXT, timestamp REAL)")
        connection.execute("CREATE TABLE TradeFill (order_id TEXT, exchange_trade_id TEXT)")
        connection.executemany(
            "INSERT INTO OrderStatus (order_id, status, timestamp) VALUES (?, ?, ?)",
            [("tp-order", "SellOrderCreated", 1000), ("tp-order", "OrderFilled", 1001)],
        )
        connection.execute(
            "INSERT INTO TradeFill (order_id, exchange_trade_id) VALUES (?, ?)",
            ("tp-order", "legacy-fill"),
        )
    adapter = PaperOrderRecoveryAdapter(store.load(), db_path)
    snapshot = await adapter.fetch_order_snapshot("tp-order")

    restarted = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restarted, store.load()["executors"][0], {"tp-order": snapshot})

    current_tp = current_record["take_profit_order"]
    assert current_tp["original_amount"] == "0.3"
    assert current_tp["filled_amount"] == "0.2"
    assert current_tp["executed_amount_quote"] == "20.02"
    assert current_tp["fees_quote"] == "0.02002"
    assert current_tp["status"] == "PARTIALLY_FILLED"
    assert current_tp["fills"] == []
    assert current_tp["fill_checkpoint"]["trade_ids"] == ["legacy-fill"]
    assert restarted.amount_to_close == Decimal("0.1")

    saved_record = ExecutorRuntimeRestorer.snapshot(restarted)
    validate_recovery_payload(payload_for(saved_record))
    store.save(payload_for(saved_record))
    history = saved_record["tiny_historical_exit_orders"]
    assert len(history) == 1
    assert history[0]["status"] == "CANCELED"
    assert history[0]["filled_amount"] == "0.2"

    second_restart = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(second_restart, store.load()["executors"][0], {})
    assert second_restart.amount_to_close == Decimal("0.1")
    second_record = ExecutorRuntimeRestorer.snapshot(second_restart)
    assert second_record["tiny_historical_exit_orders"] == history
    validate_recovery_payload(payload_for(second_record))
    store.save(payload_for(second_record))
