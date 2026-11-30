import sqlite3
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from hummingbot.strategy_v2.controllers.executor_recovery import RecoveredOrderSnapshot


def paper_live_orders(executor: dict):
    for field in ("open_order", "take_profit_order", "close_order"):
        order = executor.get(field)
        if order is not None:
            yield order
    yield from executor.get("loss_exit_orders", [])


def recovered_snapshot_from_record(record: dict, status: str, updated_at: float):
    original = Decimal(str(record["original_amount"]))
    filled = Decimal(str(record["filled_amount"]))
    return RecoveredOrderSnapshot(
        client_order_id=record["client_order_id"],
        exchange_order_id=record.get("exchange_order_id"),
        side=record["side"],
        order_type=record["order_type"],
        price=Decimal(str(record["price"])),
        original_amount=original,
        filled_amount=filled,
        remaining_amount=original - filled,
        status=status,
        updated_at=updated_at,
    )


class PaperOrderRecoveryAdapter:
    def __init__(self, payload: dict, db_path: Path):
        self._records = {
            order["client_order_id"]: order
            for executor in payload["executors"]
            for order in paper_live_orders(executor)
        }
        self._statuses, self._trade_ids = self._read_events(db_path)
        known_statuses = {
            "BuyOrderCreated", "SellOrderCreated", "OrderFilled",
            "BuyOrderCompleted", "SellOrderCompleted", "OrderCancelled",
        }
        for order_id, events in self._statuses.items():
            for status, _ in events:
                if status not in known_statuses:
                    raise ValueError(f"Unknown OrderStatus for {order_id}: {status}")
            if not any(status in {"BuyOrderCreated", "SellOrderCreated"} for status, _ in events):
                raise ValueError(f"Order Created event is missing: {order_id}")

    def _read_events(self, db_path: Path):
        if not db_path.is_file():
            raise ValueError(f"Paper recovery database is missing: {db_path}")
        uri = f"file:{quote(db_path.resolve().as_posix(), safe='/')}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True)
            try:
                placeholders = ",".join("?" for _ in self._records)
                order_ids = list(self._records)
                status_rows = connection.execute(
                    f"SELECT order_id, status, timestamp FROM OrderStatus "
                    f"WHERE order_id IN ({placeholders}) ORDER BY timestamp, rowid",
                    order_ids,
                ).fetchall()
                trade_rows = connection.execute(
                    f"SELECT order_id, exchange_trade_id FROM TradeFill "
                    f"WHERE order_id IN ({placeholders})",
                    order_ids,
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error as error:
            raise ValueError(f"Unable to read Paper recovery database: {db_path}") from error
        statuses = {order_id: [] for order_id in self._records}
        for order_id, status, timestamp in status_rows:
            statuses[order_id].append((status, timestamp))
        trade_ids = {order_id: set() for order_id in self._records}
        for order_id, trade_id in trade_rows:
            trade_ids[order_id].add(trade_id)
        return statuses, trade_ids

    def _consistent_status(self, record: dict, events: list) -> str:
        original = Decimal(str(record["original_amount"]))
        filled = Decimal(str(record["filled_amount"]))
        trade_ids = set(record.get("fill_checkpoint", {}).get("trade_ids", []))
        internally_consistent = True
        if record["status"] == "OPEN":
            internally_consistent = filled == 0 and not trade_ids
        elif record["status"] == "PARTIALLY_FILLED":
            internally_consistent = 0 < filled < original
        elif record["status"] == "FILLED":
            internally_consistent = filled == original
        if (filled > 0 and not trade_ids) or (trade_ids and filled == 0):
            internally_consistent = False
        if not internally_consistent:
            raise ValueError(
                f"Order state, amount, and trade IDs are inconsistent: {record['client_order_id']}"
            )

        event_names = [status for status, _ in events]
        if "BuyOrderCompleted" in event_names or "SellOrderCompleted" in event_names:
            database_status = "FILLED"
        elif "OrderCancelled" in event_names:
            database_status = "CANCELED"
        elif "OrderFilled" in event_names:
            database_status = "PARTIALLY_FILLED"
        else:
            database_status = "OPEN"
        if record["status"] != database_status:
            raise ValueError(f"Order state is inconsistent: {record['client_order_id']}")
        if database_status in {"OPEN", "PARTIALLY_FILLED"}:
            return "CANCELED"
        return database_status

    def _updated_at(self, client_order_id: str) -> float:
        return float(self._statuses[client_order_id][-1][1])

    async def fetch_order_snapshot(self, client_order_id: str) -> RecoveredOrderSnapshot:
        record = self._records.get(client_order_id)
        if record is None:
            raise ValueError(f"Recovery payload order ID is missing: {client_order_id}")
        status = self._consistent_status(record, self._statuses[client_order_id])
        snapshot_trade_ids = set(record.get("fill_checkpoint", {}).get("trade_ids", []))
        if self._trade_ids[client_order_id] != snapshot_trade_ids:
            raise ValueError(f"Order trade IDs are inconsistent: {client_order_id}")
        return recovered_snapshot_from_record(record, status, self._updated_at(client_order_id))
