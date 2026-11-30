import asyncio
import json
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from hummingbot.connector.exchange.paper_trade.paper_order_recovery import PaperOrderRecoveryAdapter
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.strategy_v2.controllers.executor_recovery import (
    ExecutorRecoveryStore,
    validate_recovery_payload,
)
from hummingbot.strategy_v2.controllers.recovery_coordinator import RecoveryCoordinator
from hummingbot.strategy_v2.executors.position_executor.recovery import ExecutorRuntimeRestorer
from tiny_executor_regression import cancel_entry
from tiny_merge_regression import cancel_order, fill_order, make_tiny_with_tp
from tiny_recovery_regression import snapshots_for
from tiny_recovery_wave_3_regression import (
    historical_replacement_record,
    payload_for,
    restored_tiny,
)
from tiny_recovery_wave_3_regression import coordinator_for


def strip_to_legacy(record, preserve_fees=False, keep_marker=False):
    if not keep_marker:
        record.pop("tiny_historical_exit_orders", None)
        record.pop("tiny_exit_history_version", None)
        record.pop("tiny_exit_history_complete", None)
    for field in ("open_order", "take_profit_order", "close_order"):
        order = record.get(field)
        if order is not None:
            order.pop("fills", None)
            order.pop("aggregate_baseline", None)
            if not preserve_fees:
                order.pop("fees_quote", None)
    return record


def test_wave_4_new_snapshot_marks_history_complete_with_version():
    record = historical_replacement_record().snapshot_recovery_state()

    assert record["tiny_exit_history_version"] == 1
    assert record["tiny_exit_history_complete"] is True
    assert record["tiny_historical_exit_orders"][0]["fills"][0]["trade_id"] == "historical-fill"


def test_wave_4_legacy_history_without_checkpoint_or_typed_records_blocks():
    original = historical_replacement_record()
    record = strip_to_legacy(original.snapshot_recovery_state())
    record["tiny_runtime"]["fill_checkpoint"] = []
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


def test_wave_5_unmarked_current_only_legacy_tp_blocks_conservatively():
    original = make_tiny_with_tp()
    cancel_entry(original)
    fill_order(original, "tp-order", "0.2", "105", "current-only-fill", TradeType.SELL)
    record = strip_to_legacy(original.snapshot_recovery_state())
    restored = restored_tiny(original)

    with tempfile.TemporaryDirectory() as directory:
        store = ExecutorRecoveryStore("bot-a", Path(directory))
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store.path.write_text(json.dumps(payload_for(record)), encoding="utf-8")
        adapter = MagicMock()
        adapter.fetch_order_snapshot = AsyncMock(
            side_effect=lambda order_id: snapshots_for(record)[order_id]
        )
        adapter.fetch_open_order_ids = AsyncMock(return_value={"tp-order"})
        coordinator = RecoveryCoordinator(store, lambda: adapter, ExecutorRuntimeRestorer)
        asyncio.run(coordinator.reconcile([restored]))

    assert coordinator.state == "BLOCKED"
    assert "history" in coordinator.diagnostics()["error"].lower()
    restored._strategy.buy.assert_not_called()
    restored._strategy.sell.assert_not_called()
    restored._strategy.cancel.assert_not_called()


def test_wave_4_legacy_aggregate_baseline_combines_only_new_detailed_fills():
    original = make_tiny_with_tp(tp_price="100.100")
    cancel_entry(original)
    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(original, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee)
    record = original.snapshot_recovery_state()
    record["take_profit_order"]["fees_quote"] = str(
        original._take_profit_limit_order.cum_fees_quote
    )
    record = strip_to_legacy(record, preserve_fees=True, keep_marker=True)
    assert record["take_profit_order"]["fill_checkpoint"]["trade_ids"] == ["legacy-fill"]
    restored = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))
    baseline = restored._tiny_exit_aggregate_baselines.get("tp-order")
    assert baseline is not None
    assert baseline["filled_base"] == Decimal("0.2")
    assert baseline["filled_quote"] == Decimal("20.02")
    assert baseline["fees_quote"] == Decimal("0.02002")
    assert baseline["trade_ids"] == {"legacy-fill"}

    fill_order(restored, "tp-order", "0.1", "100.1", "new-detailed-fill", TradeType.SELL, trade_fee=fee)
    fill_order(restored, "tp-order", "0.1", "100.1", "new-detailed-fill", TradeType.SELL, trade_fee=fee)

    expected = (Decimal("0.3"), Decimal("30.03"), Decimal("0.03003"))
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected
    assert restored.amount_to_close == Decimal("0.3")

    # Details for a baseline trade arriving later must not add that baseline again.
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
    assert restored._strategy.sell.call_count == 0
    cancel_order(restored, "tp-order")
    replacement = restored._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.3")
    assert replacement[4] == Decimal("100.1")


async def test_wave_4_paper_aggregate_tp_history_survives_repeated_restart(tmp_path):
    original = make_tiny_with_tp(tp_price="100.100")
    cancel_entry(original)
    fee = AddedToCostTradeFee(percent=Decimal("0.001"))
    fill_order(
        original, "tp-order", "0.2", "100.1", "legacy-fill", TradeType.SELL, trade_fee=fee
    )
    record = original.snapshot_recovery_state()
    record["take_profit_order"]["fees_quote"] = str(
        original._take_profit_limit_order.cum_fees_quote
    )
    record = strip_to_legacy(record, preserve_fees=True, keep_marker=True)
    store = ExecutorRecoveryStore("bot-a", tmp_path / "store")
    store.save(payload_for(record))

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
    assert snapshot.status == "CANCELED"
    assert snapshot.filled_amount == Decimal("0.2")

    restored = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(
        restored, store.load()["executors"][0], {"tp-order": snapshot}
    )

    expected_totals = (Decimal("0.2"), Decimal("20.02"), Decimal("0.02002"))
    assert restored._current_l1_exit_totals(
        fill_events=restored._tiny_exit_fill_events
    ) == expected_totals
    assert restored.amount_to_close == Decimal("0.4")
    baseline = restored._tiny_exit_aggregate_baselines["tp-order"]
    assert baseline["trade_ids"] == {"legacy-fill"}

    second_record = ExecutorRuntimeRestorer.snapshot(restored)
    second_payload = payload_for(second_record)
    validate_recovery_payload(second_payload)
    store.save(second_payload)

    history = second_record["tiny_historical_exit_orders"][0]
    assert history["fills"] == []
    assert history["filled_amount"] == "0.2"
    assert history["executed_amount_quote"] == "20.02"
    assert history["fees_quote"] == "0.02002"
    assert history["aggregate_baseline"] == {
        "filled_base": "0.2",
        "filled_quote": "20.02",
        "fees_quote": "0.02002",
        "trade_ids": ["legacy-fill"],
    }

    restarted = restored_tiny(original)
    ExecutorRuntimeRestorer.restore(restarted, store.load()["executors"][0], {})
    assert restarted._current_l1_exit_totals(
        fill_events=restarted._tiny_exit_fill_events
    ) == expected_totals
    assert restarted.amount_to_close == Decimal("0.4")

    third_record = ExecutorRuntimeRestorer.snapshot(restarted)
    assert third_record["tiny_historical_exit_orders"] == second_record["tiny_historical_exit_orders"]
    validate_recovery_payload(payload_for(third_record))
    store.save(payload_for(third_record))
