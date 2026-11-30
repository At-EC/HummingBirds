import sqlite3
from decimal import Decimal
from pathlib import Path

from hummingbot.connector.exchange.paper_trade.paper_order_recovery import PaperOrderRecoveryAdapter


def payload_with_order(status, filled_amount, trade_ids=None):
    return {
        "executors": [{
            "executor_id": "executor-1",
            "open_order": {
                "client_order_id": "buy-order",
                "exchange_order_id": None,
                "side": "BUY",
                "order_type": "LIMIT",
                "price": "100",
                "original_amount": "1",
                "filled_amount": filled_amount,
                "status": status,
                "fill_checkpoint": {"trade_ids": trade_ids or []},
            },
            "take_profit_order": None,
            "close_order": None,
            "loss_exit_orders": [],
        }],
    }


def paper_db(directory: Path, events, trade_ids=None, order_id="buy-order"):
    path = directory / "paper.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE OrderStatus (order_id TEXT, status TEXT, timestamp REAL)"
        )
        connection.execute(
            "CREATE TABLE TradeFill (order_id TEXT, exchange_trade_id TEXT)"
        )
        connection.executemany(
            "INSERT INTO OrderStatus (order_id, status, timestamp) VALUES (?, ?, ?)",
            [(order_id, status, timestamp) for status, timestamp in events],
        )
        connection.executemany(
            "INSERT INTO TradeFill (order_id, exchange_trade_id) VALUES (?, ?)",
            [(order_id, trade_id) for trade_id in trade_ids or []],
        )
    return path


async def test_open_paper_order_recovers_as_cancelled_after_process_loss(tmp_path):
    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000)])
    adapter = PaperOrderRecoveryAdapter(payload, db)

    snapshot = await adapter.fetch_order_snapshot("buy-order")

    assert snapshot.status == "CANCELED"
    assert snapshot.original_amount == Decimal("1")
    assert snapshot.filled_amount == Decimal("0")


async def test_filled_paper_order_remains_filled(tmp_path):
    payload = payload_with_order(status="FILLED", filled_amount="1", trade_ids=["fill-1"])
    db = paper_db(
        tmp_path,
        [("BuyOrderCreated", 1000), ("OrderFilled", 1001), ("BuyOrderCompleted", 1002)],
        trade_ids=["fill-1"],
    )

    snapshot = await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")

    assert snapshot.status == "FILLED"


async def test_partial_paper_order_preserves_fill_and_becomes_cancelled(tmp_path):
    payload = payload_with_order(
        status="PARTIALLY_FILLED", filled_amount="0.4", trade_ids=["fill-1"]
    )
    db = paper_db(
        tmp_path,
        [("BuyOrderCreated", 1000), ("OrderFilled", 1001)],
        trade_ids=["fill-1"],
    )

    snapshot = await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")

    assert snapshot.status == "CANCELED"
    assert snapshot.filled_amount == Decimal("0.4")
    assert snapshot.remaining_amount == Decimal("0.6")


async def test_new_database_trade_after_snapshot_blocks_recovery(tmp_path):
    import pytest

    payload = payload_with_order(
        status="PARTIALLY_FILLED", filled_amount="0.4", trade_ids=["fill-1"]
    )
    db = paper_db(
        tmp_path,
        [("BuyOrderCreated", 1000), ("OrderFilled", 1001)],
        trade_ids=["fill-1", "fill-2"],
    )

    with pytest.raises(ValueError, match="trade"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_completed_order_disguised_as_open_blocks_recovery(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db(
        tmp_path,
        [("BuyOrderCreated", 1000), ("OrderFilled", 1001), ("BuyOrderCompleted", 1002)],
        trade_ids=["fill-1"],
    )

    with pytest.raises(ValueError, match="state"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_missing_created_event_blocks_recovery_in_constructor(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db(tmp_path, [])

    with pytest.raises(ValueError, match="Created"):
        PaperOrderRecoveryAdapter(payload, db)


async def test_unknown_database_order_status_blocks_recovery(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000), ("UnexpectedStatus", 1001)])

    with pytest.raises(ValueError, match="OrderStatus"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_missing_payload_order_id_blocks_recovery(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000)])
    adapter = PaperOrderRecoveryAdapter(payload, db)

    with pytest.raises(ValueError, match="order ID"):
        await adapter.fetch_order_snapshot("missing-order")


async def test_cancelled_paper_order_remains_cancelled(tmp_path):
    payload = payload_with_order(status="CANCELED", filled_amount="0")
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000), ("OrderCancelled", 1001)])

    snapshot = await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")

    assert snapshot.status == "CANCELED"
    assert snapshot.updated_at == 1001.0


def test_missing_database_file_blocks_recovery_in_constructor(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0")

    with pytest.raises(ValueError, match="database"):
        PaperOrderRecoveryAdapter(payload, tmp_path / "missing.sqlite")


def test_sql_error_blocks_recovery_in_constructor(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = tmp_path / "invalid.sqlite"
    sqlite3.connect(db).close()

    with pytest.raises(ValueError, match="database"):
        PaperOrderRecoveryAdapter(payload, db)


async def test_open_order_with_positive_fill_and_matching_trade_blocks(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0.4", trade_ids=["fill-1"])
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000)], trade_ids=["fill-1"])

    with pytest.raises(ValueError, match="inconsistent"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_open_order_with_trade_but_zero_fill_blocks(tmp_path):
    import pytest

    payload = payload_with_order(status="OPEN", filled_amount="0", trade_ids=["fill-1"])
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000)], trade_ids=["fill-1"])

    with pytest.raises(ValueError, match="inconsistent"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_partial_order_with_zero_fill_and_no_trade_blocks(tmp_path):
    import pytest

    payload = payload_with_order(status="PARTIALLY_FILLED", filled_amount="0")
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000), ("OrderFilled", 1001)])

    with pytest.raises(ValueError, match="inconsistent"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_partial_order_with_complete_fill_blocks(tmp_path):
    import pytest

    payload = payload_with_order(
        status="PARTIALLY_FILLED", filled_amount="1", trade_ids=["fill-1"]
    )
    db = paper_db(
        tmp_path,
        [("BuyOrderCreated", 1000), ("OrderFilled", 1001)],
        trade_ids=["fill-1"],
    )

    with pytest.raises(ValueError, match="inconsistent"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_partial_order_with_positive_fill_but_no_trade_blocks(tmp_path):
    import pytest

    payload = payload_with_order(status="PARTIALLY_FILLED", filled_amount="0.4")
    db = paper_db(tmp_path, [("BuyOrderCreated", 1000), ("OrderFilled", 1001)])

    with pytest.raises(ValueError, match="inconsistent"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_filled_order_with_partial_amount_blocks(tmp_path):
    import pytest

    payload = payload_with_order(status="FILLED", filled_amount="0.4", trade_ids=["fill-1"])
    db = paper_db(
        tmp_path,
        [("BuyOrderCreated", 1000), ("OrderFilled", 1001), ("BuyOrderCompleted", 1002)],
        trade_ids=["fill-1"],
    )

    with pytest.raises(ValueError, match="inconsistent"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")
