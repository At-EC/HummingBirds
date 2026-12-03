import json
import math
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


RECOVERY_SCHEMA_VERSION = 1
ORDER_STATUSES = {
    "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "FAILED", "UNKNOWN",
}
TINY_STATES = {
    "WAIT_L1", "ENTRY_ACTIVE", "ENTRY_CLOSING", "TP_ACTIVE", "DUAL_EXIT",
    "TP_WAIT_REFRESH", "MERGE_CANCELLING", "MERGED", "RECONCILE",
}
LOT_TOTAL_FIELDS = (
    "remaining_amount", "exited_amount", "entry_quote", "exit_quote", "fees_quote",
)


@dataclass(frozen=True)
class RecoveredOrderSnapshot:
    client_order_id: str
    exchange_order_id: str | None
    side: str
    order_type: str
    price: Decimal
    original_amount: Decimal
    filled_amount: Decimal
    remaining_amount: Decimal
    status: str
    updated_at: float

    def __post_init__(self):
        if not self.client_order_id:
            raise ValueError("client_order_id is required")
        if self.status not in ORDER_STATUSES:
            raise ValueError(f"unsupported recovered order status: {self.status}")
        if self.original_amount < 0 or self.filled_amount < 0:
            raise ValueError("order amounts must be non-negative")
        if self.filled_amount > self.original_amount:
            raise ValueError("filled amount exceeds original amount")
        if self.remaining_amount != self.original_amount - self.filled_amount:
            raise ValueError("remaining amount does not match order amounts")
        if not math.isfinite(self.updated_at):
            raise ValueError("updated_at must be finite")


def _validate_order(order: dict, seen_order_ids: set[str]) -> None:
    if not isinstance(order, dict):
        raise ValueError("order record must be an object")
    order_id = order.get("client_order_id")
    if not isinstance(order_id, str) or not order_id:
        raise ValueError("client_order_id is required")
    if order_id in seen_order_ids:
        raise ValueError(f"duplicate order id: {order_id}")
    seen_order_ids.add(order_id)
    try:
        original = Decimal(str(order["original_amount"]))
        filled = Decimal(str(order["filled_amount"]))
    except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid order amounts for {order_id}") from exc
    if not original.is_finite() or not filled.is_finite():
        raise ValueError(f"invalid order amounts for {order_id}")
    if original < 0 or filled < 0 or filled > original:
        raise ValueError(f"invalid order amounts for {order_id}")


def _decimal(value, field: str, *, positive: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be finite and non-negative") from exc
    if not result.is_finite() or result < 0 or (positive and result <= 0):
        raise ValueError(f"{field} must be finite and non-negative")
    return result


def _generation(value, field: str) -> int:
    try:
        number = _decimal(value, field)
        result = int(number)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite non-negative integer") from exc
    if number != result:
        raise ValueError(f"{field} must be a finite non-negative integer")
    return result


def _string_list(value, field: str, *, merge_ids: bool = False) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"{field} must be a list of identifiers")
    if len(set(value)) != len(value):
        label = "duplicate merge id" if merge_ids else f"duplicate {field} entry"
        raise ValueError(label)
    return value


def _validate_tiny_state(tiny_state: dict) -> None:
    if not isinstance(tiny_state, dict):
        raise ValueError("tiny_state must be an object")
    state = tiny_state.get("state", "WAIT_L1")
    if state not in TINY_STATES:
        raise ValueError(f"invalid Tiny state: {state}")
    generation = _generation(tiny_state.get("generation", 0), "Tiny generation")
    _generation(tiny_state.get("not_before_generation", generation), "Tiny not_before_generation")
    cooldown = tiny_state.get("cooldown_until", 0)
    try:
        cooldown_value = float(cooldown)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Tiny cooldown_until must be finite and non-negative") from exc
    if not math.isfinite(cooldown_value) or cooldown_value < 0:
        raise ValueError("Tiny cooldown_until must be finite and non-negative")
    _string_list(tiny_state.get("applied_merge_ids", []), "applied_merge_ids", merge_ids=True)
    for field in ("cycle_id", "merge_id", "merge_source_executor_id", "last_error"):
        value = tiny_state.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{field} must be a string or null")
    if state == "MERGE_CANCELLING" and any(
            not tiny_state.get(field) for field in ("cycle_id", "merge_id", "merge_source_executor_id")):
        raise ValueError("MERGE_CANCELLING requires cycle, merge and source checkpoints")
    dispatch = tiny_state.get("merge_dispatch", {})
    if not isinstance(dispatch, dict):
        raise ValueError("merge_dispatch must be an object")
    for field in ("action", "finalize", "restore"):
        value = dispatch.get(field)
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"merge dispatch {field} must be an identifier or null")


def _validate_tiny_runtime(runtime: dict, config: dict) -> None:
    if not isinstance(runtime, dict):
        raise ValueError("tiny_runtime must be an object")
    tiny_config = config.get("tiny")
    if not isinstance(tiny_config, dict):
        raise ValueError("tiny_runtime requires Tiny executor config")
    if runtime.get("cycle_id") != tiny_config.get("cycle_id"):
        raise ValueError("Tiny runtime cycle and executor config cycle differ")
    bool_fields = (
        "entry_finished", "entry_terminal", "merge_pending", "merge_ready",
        "merge_completed", "merge_finalized", "merge_restored", "merge_reconciled",
        "reconciliation_required",
    )
    for field in bool_fields:
        if field in runtime and not isinstance(runtime[field], bool):
            raise ValueError(f"tiny_runtime {field} must be boolean")
    filled_amount = _decimal(runtime.get("filled_amount", 0), "Tiny filled amount")
    filled_quote = _decimal(runtime.get("filled_quote", 0), "Tiny filled quote")
    entry_fees_base = _decimal(runtime.get("entry_fees_base", 0), "Tiny entry base fees")
    if entry_fees_base > filled_amount:
        raise ValueError("Tiny entry base fees exceed filled amount")
    remaining = _decimal(runtime.get("merge_remaining_amount", 0), "Tiny merge remaining amount")
    cost = _decimal(runtime.get("merge_cost_basis", 0), "Tiny merge cost basis")
    if remaining > filled_amount or cost > filled_quote or (filled_amount == 0 and filled_quote != 0):
        raise ValueError("Tiny entry and merge ledger conservation failed")
    _string_list(runtime.get("fill_ids", []), "Tiny fill_ids")
    _string_list(runtime.get("fill_checkpoint", []), "Tiny fill_checkpoint")
    for field in ("entry_order_id", "merge_id", "merge_order_id"):
        value = runtime.get(field)
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"tiny_runtime {field} must be an identifier or null")
    if runtime.get("merge_take_profit_price") is not None:
        _decimal(runtime["merge_take_profit_price"], "Tiny merge TP price", positive=True)
    if runtime.get("merge_ready") and (
            not runtime.get("merge_pending") or not runtime.get("merge_reconciled") or remaining <= 0):
        raise ValueError("Tiny merge-ready receipt is inconsistent")
    if runtime.get("merge_completed") and remaining != 0:
        raise ValueError("Tiny merge-completed receipt is inconsistent")
    if runtime.get("merge_finalized") and runtime.get("merge_pending"):
        raise ValueError("Finalized Tiny merge cannot remain pending")


def _validate_fill_ledger(order: dict, *, historical: bool = False):
    fills = order.get("fills")
    if fills is None:
        if historical:
            raise ValueError("Tiny historical exit fills are required")
        return None
    if not isinstance(fills, list):
        raise ValueError("order fills must be a list")
    seen_trade_ids = set()
    amount_total = Decimal("0")
    quote_total = Decimal("0")
    fee_total = Decimal("0")
    for fill in fills:
        if not isinstance(fill, dict):
            raise ValueError("order fill must be an object")
        trade_id = fill.get("trade_id")
        if not isinstance(trade_id, str) or not trade_id:
            raise ValueError("fill trade_id is required")
        if trade_id in seen_trade_ids:
            raise ValueError(f"duplicate trade ID in order {order['client_order_id']}")
        seen_trade_ids.add(trade_id)
        amount = _decimal(fill.get("amount"), "fill amount", positive=True)
        price = _decimal(fill.get("price"), "fill price", positive=True)
        quote = _decimal(fill.get("quote"), "fill quote")
        fee_total += _decimal(fill.get("fee_quote"), "fill fee")
        if quote != amount * price:
            raise ValueError("fill quote does not match amount and price")
        try:
            timestamp = float(fill.get("timestamp"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("fill timestamp must be finite") from exc
        if not math.isfinite(timestamp):
            raise ValueError("fill timestamp must be finite")
        amount_total += amount
        quote_total += quote
    if historical:
        baseline = order.get("aggregate_baseline")
        if baseline is not None:
            if not isinstance(baseline, dict):
                raise ValueError("aggregate baseline must be an object")
            baseline_trade_ids = set(_string_list(
                baseline.get("trade_ids", []), "aggregate baseline trade_ids"
            ))
            overlap = seen_trade_ids & baseline_trade_ids
            if overlap:
                raise ValueError("Tiny historical detailed and baseline trade IDs overlap")
            amount_total += _decimal(baseline.get("filled_base"), "aggregate baseline filled_base")
            quote_total += _decimal(baseline.get("filled_quote"), "aggregate baseline filled_quote")
            fee_total += _decimal(baseline.get("fees_quote"), "aggregate baseline fees_quote")
            seen_trade_ids.update(baseline_trade_ids)
        if amount_total != _decimal(order.get("filled_amount"), "historical filled amount"):
            raise ValueError("Tiny historical fill base conservation failed")
        if quote_total != _decimal(order.get("executed_amount_quote"), "historical quote"):
            raise ValueError("Tiny historical fill quote conservation failed")
        if fee_total != _decimal(order.get("fees_quote"), "historical fees"):
            raise ValueError("Tiny historical fill fee conservation failed")
    return seen_trade_ids


def _validate_tiny_history(executor: dict, seen_order_ids: set[str]) -> None:
    runtime = executor.get("tiny_runtime")
    history_value = executor.get("tiny_historical_exit_orders")
    if history_value is not None and runtime is None:
        raise ValueError("Tiny historical exits require Tiny runtime")
    version = executor.get("tiny_exit_history_version")
    complete = executor.get("tiny_exit_history_complete")
    if runtime is not None and (version != 1 or complete is not True or history_value is None):
        raise ValueError("Tiny complete-history marker/version is required")
    live_orders = [
        executor.get(field) for field in ("open_order", "take_profit_order", "close_order")
    ]
    live_orders = [order for order in live_orders if order is not None]
    live_orders.extend(executor.get("loss_exit_orders", []))
    known_trade_ids = set()
    for order in live_orders:
        checkpoint = order.get("fill_checkpoint", {})
        known_trade_ids.update(checkpoint.get("trade_ids", []))
        fill_ids = _validate_fill_ledger(order)
        if fill_ids is not None:
            known_trade_ids.update(fill_ids)
        if "fees_quote" in order:
            _decimal(order["fees_quote"], "order fees")
        baseline = order.get("aggregate_baseline")
        if baseline is not None:
            if not isinstance(baseline, dict):
                raise ValueError("aggregate baseline must be an object")
            for field in ("filled_base", "filled_quote", "fees_quote"):
                _decimal(baseline.get(field), f"aggregate baseline {field}")
            _string_list(baseline.get("trade_ids", []), "aggregate baseline trade_ids")
    history = [] if history_value is None else history_value
    if not isinstance(history, list):
        raise ValueError("tiny_historical_exit_orders must be a list")
    for order in history:
        if order.get("record_kind") != "tiny_historical_exit":
            raise ValueError("historical Tiny exits must use the distinct record_kind")
        _validate_order(order, seen_order_ids)
        if order.get("status") not in {"CANCELED", "FAILED", "FILLED"}:
            raise ValueError("historical Tiny exit order must be terminal")
        known_trade_ids.update(_validate_fill_ledger(order, historical=True))
    if runtime is not None:
        orders_by_id = {order["client_order_id"]: order for order in live_orders + history}
        for trade_id in runtime.get("fill_checkpoint", []):
            if trade_id in known_trade_ids:
                continue
            if trade_id.endswith(":terminal"):
                order = orders_by_id.get(trade_id[:-len(":terminal")])
                if (order is not None and order.get("status") == "FILLED"
                        and order.get("filled_amount") == order.get("original_amount")):
                    continue
            raise ValueError("Tiny historical exit history is incomplete")


def _validate_lots(executor: dict) -> None:
    lots = executor.get("merged_exit_lots", [])
    if not isinstance(lots, list):
        raise ValueError("merged_exit_lots must be a list")
    seen_lots = set()
    totals = {field: Decimal("0") for field in LOT_TOTAL_FIELDS}
    for lot in lots:
        if not isinstance(lot, dict):
            raise ValueError("virtual lot must be an object")
        lot_id = lot.get("lot_id")
        if not isinstance(lot_id, str) or not lot_id or lot_id in seen_lots:
            raise ValueError("virtual lot IDs must be unique")
        seen_lots.add(lot_id)
        for field in LOT_TOTAL_FIELDS:
            value = _decimal(lot.get(field, 0), f"virtual lot {field}")
            totals[field] += value
        if lot.get("cycle_id") is not None and not isinstance(lot.get("cycle_id"), str):
            raise ValueError("virtual lot cycle_id must be a string or null")
    if lots:
        recorded_totals = executor.get("merged_exit_totals")
        if not isinstance(recorded_totals, dict):
            raise ValueError("virtual lot conservation totals are required")
        for field in LOT_TOTAL_FIELDS:
            recorded = _decimal(recorded_totals.get(field), f"virtual lot total {field}")
            if recorded != totals[field]:
                raise ValueError(f"virtual lot base/quote/fee conservation failed for {field}")
    _string_list(executor.get("applied_tiny_merge_ids", []), "applied_tiny_merge_ids", merge_ids=True)
    order_ids = executor.get("applied_tiny_merge_order_ids", {})
    if not isinstance(order_ids, dict) or any(
            not isinstance(key, str) or not key or not isinstance(value, str) or not value
            for key, value in order_ids.items()):
        raise ValueError("applied Tiny merge order IDs must be an identifier map")
    if set(order_ids) != set(executor.get("applied_tiny_merge_ids", [])):
        raise ValueError("applied Tiny merge IDs and replacement order IDs differ")
    fees_by_order = executor.get("merged_exit_order_fees", {})
    if not isinstance(fees_by_order, dict):
        raise ValueError("merged exit order fees must be an object")
    fees = sum((_decimal(value, "virtual lot order fees") for value in fees_by_order.values()), Decimal("0"))
    if lots and fees != totals["fees_quote"]:
        raise ValueError("virtual lot fee conservation failed")
    fill_ids = executor.get("merged_exit_fill_ids", [])
    if not isinstance(fill_ids, list):
        raise ValueError("merged_exit_fill_ids must be a list")
    normalized = []
    for item in fill_ids:
        if (not isinstance(item, (list, tuple)) or len(item) != 2
                or any(not isinstance(value, str) or not value for value in item)):
            raise ValueError("merged exit fill checkpoint must contain order/fill ID pairs")
        normalized.append(tuple(item))
    if len(set(normalized)) != len(normalized):
        raise ValueError("duplicate merged exit fill checkpoint")

    pending = executor.get("pending_l1_merge")
    if pending is not None:
        if not isinstance(pending, dict):
            raise ValueError("pending_l1_merge must be an object or null")
        for field in ("merge_id", "cycle_id", "source_executor_id"):
            if not isinstance(pending.get(field), str) or not pending[field]:
                raise ValueError(f"pending merge {field} is required")
        _decimal(pending.get("amount"), "pending merge amount", positive=True)
        _decimal(pending.get("price"), "pending merge price", positive=True)
        _decimal(executor.get("pending_l1_merge_cost_quote", 0), "pending merge cost quote")
        pending_order_id = executor.get("pending_l1_merge_order_id")
        if not pending_order_id:
            raise ValueError("pending merge order checkpoint is required")
        take_profit = executor.get("take_profit_order")
        if not isinstance(take_profit, dict):
            raise ValueError("pending merge requires a non-null own TP record")
        if take_profit.get("client_order_id") != pending_order_id:
            raise ValueError("pending merge order checkpoint must exactly match its own TP")


def is_unstarted_merge_checkpoint(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    tiny_state = payload.get("tiny_state")
    if not isinstance(tiny_state, dict) or tiny_state.get("state") != "MERGE_CANCELLING":
        return False
    if any(not tiny_state.get(field) for field in (
            "cycle_id", "merge_id", "merge_source_executor_id")):
        return False
    dispatch = tiny_state.get("merge_dispatch", {})
    if not isinstance(dispatch, dict) or any(
            dispatch.get(field) is not None for field in ("action", "finalize", "restore")):
        return False
    records = payload.get("executors")
    if not isinstance(records, list):
        return False
    executors_by_id = {
        record.get("executor_id"): record for record in records if isinstance(record, dict)
    }
    source = executors_by_id.get(tiny_state["merge_source_executor_id"])
    if source is None:
        return False
    tiny_config = source.get("executor_config", {}).get("tiny")
    if not isinstance(tiny_config, dict) or tiny_config.get("cycle_id") != tiny_state["cycle_id"]:
        return False
    runtime = source.get("tiny_runtime")
    if not isinstance(runtime, dict) or runtime.get("merge_id") is not None:
        return False
    if any(runtime.get(field) for field in (
            "merge_pending", "merge_ready", "merge_completed",
            "merge_finalized", "merge_restored", "merge_reconciled")):
        return False
    parent = executors_by_id.get(tiny_config.get("parent_l1_executor_id"))
    if parent is None or parent.get("executor_config", {}).get("tiny") is not None:
        return False
    return parent.get("pending_l1_merge") is None and not parent.get("applied_tiny_merge_ids", [])


def is_undispatched_merge_action_checkpoint(payload: dict) -> bool:
    """Identify the persist window after Merge proposal but before parent side effects."""
    tiny_state = payload.get("tiny_state")
    if not isinstance(tiny_state, dict) or tiny_state.get("state") != "MERGE_CANCELLING":
        return False
    merge_id = tiny_state.get("merge_id")
    source_id = tiny_state.get("merge_source_executor_id")
    cycle_id = tiny_state.get("cycle_id")
    dispatch = tiny_state.get("merge_dispatch", {})
    if (not merge_id or not source_id or not cycle_id or not isinstance(dispatch, dict)
            or dispatch.get("action") != merge_id
            or dispatch.get("finalize") is not None or dispatch.get("restore") is not None):
        return False
    records = payload.get("executors")
    if not isinstance(records, list):
        return False
    executors = {
        record.get("executor_id"): record for record in records if isinstance(record, dict)
    }
    source = executors.get(source_id)
    if source is None or not isinstance(source.get("executor_config"), dict):
        return False
    tiny_config = source["executor_config"].get("tiny")
    runtime = source.get("tiny_runtime")
    if (not isinstance(tiny_config, dict) or tiny_config.get("cycle_id") != cycle_id
            or not isinstance(runtime, dict) or runtime.get("merge_id") != merge_id
            or not runtime.get("merge_pending") or not runtime.get("merge_ready")
            or not runtime.get("merge_reconciled")
            or any(runtime.get(field) for field in (
                "merge_completed", "merge_finalized", "merge_restored",
                "reconciliation_required",
            )) or source.get("tiny_merge_reconciliation_required")):
        return False
    parent = executors.get(tiny_config.get("parent_l1_executor_id"))
    if parent is None or not isinstance(parent.get("executor_config"), dict):
        return False
    applied = parent.get("applied_tiny_merge_ids", [])
    if (parent["executor_config"].get("tiny") is not None
            or parent.get("tiny_merge_reconciliation_required")
            or parent.get("pending_l1_merge") is not None
            or not isinstance(applied, list)):
        return False
    return merge_id not in applied


def _validate_current_merge(payload: dict, executors_by_id: dict) -> None:
    tiny_state = payload.get("tiny_state")
    if tiny_state is None or tiny_state.get("state") != "MERGE_CANCELLING":
        return
    merge_id = tiny_state["merge_id"]
    cycle_id = tiny_state["cycle_id"]
    source_id = tiny_state["merge_source_executor_id"]
    source = executors_by_id.get(source_id)
    if source is None:
        raise ValueError("Tiny merge source is missing")
    tiny_config = source["executor_config"].get("tiny")
    if not isinstance(tiny_config, dict) or tiny_config.get("cycle_id") != cycle_id:
        raise ValueError("Tiny merge source cycle checkpoint conflicts with config")
    runtime = source.get("tiny_runtime")
    if not isinstance(runtime, dict):
        raise ValueError("Tiny coordinator and source merge checkpoints conflict")
    dispatch_action = tiny_state.get("merge_dispatch", {}).get("action")
    pre_dispatch = is_unstarted_merge_checkpoint(payload)
    if runtime.get("merge_id") != merge_id and not pre_dispatch:
        raise ValueError("Tiny coordinator and source merge checkpoints conflict")
    parent_id = tiny_config.get("parent_l1_executor_id")
    parent = executors_by_id.get(parent_id)
    if parent is None:
        raise ValueError("Tiny merge parent is missing")
    if parent["executor_config"].get("tiny") is not None:
        raise ValueError("Tiny merge parent must be an L1 executor")
    pending = parent.get("pending_l1_merge")
    applied = parent.get("applied_tiny_merge_ids", [])
    if pre_dispatch:
        if pending is not None or applied:
            raise ValueError("Tiny pre-dispatch merge state conflicts with parent")
        return
    if pending is not None:
        expected = {"merge_id": merge_id, "cycle_id": cycle_id, "source_executor_id": source_id}
        if any(pending.get(field) != value for field, value in expected.items()):
            raise ValueError("Tiny parent pending merge checkpoint conflicts")
    elif merge_id not in applied:
        if (dispatch_action is not None
                and not runtime.get("merge_completed") and not runtime.get("merge_restored")):
            raise ValueError("Tiny parent merge receipt is missing")
    if merge_id in applied:
        order_id = parent.get("applied_tiny_merge_order_ids", {}).get(merge_id)
        tp = parent.get("take_profit_order")
        if not order_id or tp is None or tp.get("client_order_id") != order_id:
            raise ValueError("Tiny merged replacement order checkpoint is missing")
        tiny_lot = next((lot for lot in parent.get("merged_exit_lots", [])
                         if lot.get("lot_id") == source_id), None)
        if tiny_lot is None or tiny_lot.get("cycle_id") != cycle_id:
            raise ValueError("Tiny merged virtual lot is missing")
        original = _decimal(tiny_lot.get("remaining_amount"), "virtual lot remaining") + _decimal(
            tiny_lot.get("exited_amount"), "virtual lot exited"
        )
        if (original != _decimal(runtime.get("merge_remaining_amount"), "Tiny merge remaining")
                or _decimal(tiny_lot.get("entry_quote"), "virtual lot entry quote")
                != _decimal(runtime.get("merge_cost_basis"), "Tiny merge cost")):
            raise ValueError("Tiny merge base/quote conservation failed")


def is_retired_tiny_executor(record: dict) -> bool:
    """Require terminal evidence before treating a previous-cycle Tiny as history."""
    config = record.get("executor_config")
    runtime = record.get("tiny_runtime")
    if not isinstance(config, dict) or not isinstance(runtime, dict):
        return False
    tiny = config.get("tiny")
    if (not isinstance(tiny, dict) or not tiny.get("cycle_id")
            or runtime.get("cycle_id") != tiny.get("cycle_id")
            or runtime.get("reconciliation_required")
            or record.get("tiny_merge_reconciliation_required")
            or runtime.get("merge_pending") or runtime.get("merge_ready")
            or runtime.get("merge_restored")):
        return False
    # A finalized merge may retain partial-fill history with entry_terminal=False,
    # but an open entry still present in the snapshot must have a terminal status.
    open_order = record.get("open_order")
    if (open_order is not None
            and open_order.get("status") not in {"FILLED", "CANCELED", "FAILED"}):
        return False
    exit_orders = [record.get("take_profit_order"), record.get("close_order")]
    exit_orders.extend(record.get("loss_exit_orders", []))
    if any(
        order is not None and order.get("status") not in {"FILLED", "CANCELED", "FAILED"}
        for order in exit_orders
    ):
        return False
    if runtime.get("merge_finalized"):
        return True
    if (not runtime.get("entry_finished") or not runtime.get("entry_terminal")
            or runtime.get("merge_completed")):
        return False
    filled = _decimal(runtime.get("filled_amount", 0), "Tiny filled amount")
    current_orders = [record.get(field) for field in ("open_order", "take_profit_order", "close_order")]
    if filled == 0:
        return all(order is None for order in current_orders)
    exit_records = [record.get("take_profit_order"), record.get("close_order")]
    present = [order for order in exit_records if order is not None]
    return (
        filled > 0 and len(present) == 1
        and present[0].get("status") == "FILLED"
    )


def is_unstarted_entry_cycle_checkpoint(payload: dict) -> bool:
    """Recognize a crash after ENTRY_ACTIVE but before any current-cycle executor."""
    tiny_state = payload.get("tiny_state")
    if not isinstance(tiny_state, dict) or tiny_state.get("state") != "ENTRY_ACTIVE":
        return False
    cycle_id = tiny_state.get("cycle_id")
    generation = tiny_state.get("generation")
    dispatch = tiny_state.get("merge_dispatch", {})
    records = payload.get("executors")
    if (not cycle_id or generation != tiny_state.get("not_before_generation")
            or not isinstance(dispatch, dict) or not isinstance(records, list)
            or any(dispatch.get(field) is not None
                   for field in ("action", "finalize", "restore"))):
        return False
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("executor_config"), dict):
            return False
        tiny = record["executor_config"].get("tiny")
        if tiny is None:
            continue
        if not isinstance(tiny, dict) or not tiny.get("cycle_id"):
            return False
        if tiny["cycle_id"] == cycle_id or not is_retired_tiny_executor(record):
            return False
    return True


def validate_recovery_payload(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise ValueError("recovery payload must be an object")
    if payload.get("schema_version") != RECOVERY_SCHEMA_VERSION:
        raise ValueError("unsupported recovery schema version")
    for field in ("controller_id", "connector_name", "trading_pair"):
        if not isinstance(payload.get(field), str) or not payload[field]:
            raise ValueError(f"{field} is required")
    try:
        updated_at = float(payload["updated_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("updated_at must be finite") from exc
    if not math.isfinite(updated_at):
        raise ValueError("updated_at must be finite")
    executors = payload.get("executors")
    if not isinstance(executors, list):
        raise ValueError("executors must be a list")
    tiny_state = payload.get("tiny_state")
    if tiny_state is not None:
        _validate_tiny_state(tiny_state)
    seen_executor_ids = set()
    seen_order_ids = set()
    executors_by_id = {}
    merge_owners = {}
    loss_exit_locks = 0
    for executor in executors:
        if not isinstance(executor, dict):
            raise ValueError("executor record must be an object")
        executor_id = executor.get("executor_id")
        if not isinstance(executor_id, str) or not executor_id:
            raise ValueError("executor_id is required")
        if executor_id in seen_executor_ids:
            raise ValueError(f"duplicate executor id: {executor_id}")
        seen_executor_ids.add(executor_id)
        executors_by_id[executor_id] = executor
        config = executor.get("executor_config")
        if not isinstance(config, dict):
            raise ValueError(f"executor_config is required for {executor_id}")
        for field in ("open_order", "take_profit_order", "close_order"):
            order = executor.get(field)
            if order is not None:
                _validate_order(order, seen_order_ids)
        loss_exit_orders = executor.get("loss_exit_orders", [])
        if not isinstance(loss_exit_orders, list):
            raise ValueError("loss_exit_orders must be a list")
        for order in loss_exit_orders:
            _validate_order(order, seen_order_ids)
        loss_exit = executor.get("loss_exit", {})
        if not isinstance(loss_exit, dict):
            raise ValueError("loss_exit must be an object")
        loss_exit_locks += bool(loss_exit.get("lock_held", False))
        runtime = executor.get("tiny_runtime")
        if runtime is not None:
            _validate_tiny_runtime(runtime, config)
        tiny_config = config.get("tiny")
        if tiny_config is not None:
            if not isinstance(tiny_config, dict) or not tiny_config.get("cycle_id"):
                raise ValueError("Tiny executor config cycle is required")
            _generation(tiny_config.get("parent_l1_generation", 0), "Tiny config generation")
            if tiny_state is not None and tiny_state.get("cycle_id") != tiny_config.get("cycle_id"):
                retired_handoff = (
                    tiny_state.get("state") == "ENTRY_ACTIVE"
                    and is_retired_tiny_executor(executor)
                )
                if not retired_handoff:
                    raise ValueError(
                        "Tiny runtime cycle and config/coordinator cycle differ: "
                        f"executor_id={executor_id} "
                        f"coordinator_state={tiny_state.get('state')} "
                        f"coordinator_cycle={tiny_state.get('cycle_id')} "
                        f"config_cycle={tiny_config.get('cycle_id')} "
                        f"runtime_cycle={runtime.get('cycle_id') if isinstance(runtime, dict) else None} "
                        f"is_retired_tiny_executor={retired_handoff}"
                    )
        _validate_tiny_history(executor, seen_order_ids)
        _validate_lots(executor)
        pending = executor.get("pending_l1_merge")
        if pending is not None:
            owner = merge_owners.setdefault(pending["merge_id"], executor_id)
            if owner != executor_id:
                raise ValueError("duplicate merge id across L1 executors")
        for merge_id in executor.get("applied_tiny_merge_ids", []):
            owner = merge_owners.setdefault(merge_id, executor_id)
            if owner != executor_id:
                raise ValueError("duplicate merge id across L1 executors")
    if loss_exit_locks > 1:
        raise ValueError("multiple loss exit locks found")
    _validate_current_merge(payload, executors_by_id)


class ExecutorRecoveryStore:
    def __init__(self, controller_id: str, root: Path):
        if not controller_id:
            raise ValueError("controller_id is required")
        self.controller_id = controller_id
        self.path = root / f"{controller_id}.json"

    def load(self) -> dict | None:
        if not self.path.exists():
            return None
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"unable to read recovery store: {self.path}") from exc
        validate_recovery_payload(payload)
        if payload["controller_id"] != self.controller_id:
            raise ValueError("recovery store controller mismatch")
        return payload

    def save(self, payload: dict) -> None:
        validate_recovery_payload(payload)
        if payload["controller_id"] != self.controller_id:
            raise ValueError("recovery store controller mismatch")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(payload, sort_keys=True, allow_nan=False), encoding="utf-8")
            os.chmod(temporary, 0o600)
            temporary.replace(self.path)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
