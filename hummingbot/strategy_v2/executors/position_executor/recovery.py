import json
from decimal import Decimal

from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.strategy_v2.controllers.executor_recovery import RecoveredOrderSnapshot
from hummingbot.strategy_v2.executors.position_executor.loss_exit import LossExitState
from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExitLot, TinyMergeReceipt
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class RecoveryBlocked(RuntimeError):
    pass


class ExecutorRuntimeRestorer:
    ORDER_STATES = {
        "OPEN": OrderState.OPEN,
        "PARTIALLY_FILLED": OrderState.PARTIALLY_FILLED,
        "FILLED": OrderState.FILLED,
        "CANCELED": OrderState.CANCELED,
        "FAILED": OrderState.FAILED,
    }

    @staticmethod
    def _fill_record(trade_id: str, fill, trading_pair: str) -> dict:
        quote_asset = trading_pair.split("-")[1]
        return {
            "trade_id": trade_id,
            "timestamp": float(fill.fill_timestamp),
            "amount": str(fill.fill_base_amount),
            "price": str(fill.fill_price),
            "quote": str(fill.fill_quote_amount),
            "fee_quote": str(fill.fee.fee_amount_in_token(
                trading_pair, fill.fill_price, fill.fill_base_amount, quote_asset
            )),
        }

    @staticmethod
    def _event_fill_record(trade_id: str, event) -> dict:
        quote_asset = event.trading_pair.split("-")[1]
        return {
            "trade_id": trade_id,
            "timestamp": float(event.timestamp),
            "amount": str(event.amount),
            "price": str(event.price),
            "quote": str(event.amount * event.price),
            "fee_quote": str(event.trade_fee.fee_amount_in_token(
                event.trading_pair, event.price, event.amount, quote_asset
            )),
        }

    @staticmethod
    def _snapshot_order(tracked, fallback_amount=Decimal("0"), fallback_price=None,
                        fallback_side=None, fallback_type=None, include_fills=False):
        if tracked is None:
            return None
        order = tracked.order
        original = order.amount if order is not None else fallback_amount
        price = tracked.price if tracked.price is not None else fallback_price
        side = order.trade_type.name if order is not None else fallback_side
        order_type = order.order_type.name if order is not None else fallback_type
        if order is not None and order.is_filled:
            status = "FILLED"
        elif order is not None and order.current_state == OrderState.CANCELED:
            status = "CANCELED"
        elif order is not None and order.current_state == OrderState.FAILED:
            status = "FAILED"
        elif tracked.executed_amount_base > 0:
            status = "PARTIALLY_FILLED"
        else:
            status = "OPEN"
        record = {
            "client_order_id": tracked.order_id,
            "exchange_order_id": order.exchange_order_id if order is not None else None,
            "side": side,
            "order_type": order_type,
            "price": str(price),
            "original_amount": str(original),
            "filled_amount": str(tracked.executed_amount_base),
            "executed_amount_quote": str(tracked.executed_amount_quote),
            "creation_timestamp": tracked.creation_timestamp,
            "updated_at": tracked.last_update_timestamp,
            "status": status,
            "fill_checkpoint": {
                "trade_ids": sorted(order.order_fills) if order is not None else [],
            },
        }
        if include_fills:
            record["fills"] = [
                ExecutorRuntimeRestorer._fill_record(trade_id, fill, order.trading_pair)
                for trade_id, fill in (order.order_fills.items() if order is not None else [])
            ]
            record["fees_quote"] = str(tracked.cum_fees_quote)
        return record

    @staticmethod
    def _snapshot_tiny_runtime(executor) -> dict:
        return {
            "cycle_id": executor.config.tiny.cycle_id,
            "entry_finished": executor._tiny_entry_finished,
            "entry_order_id": executor._tiny_entry_order_id,
            "entry_terminal": executor._tiny_entry_terminal,
            "filled_amount": str(executor._tiny_filled_amount),
            "filled_quote": str(executor._tiny_filled_quote),
            "entry_fees_base": str(executor._tiny_entry_fees_base),
            "fill_ids": sorted(executor._tiny_fill_ids),
            "merge_pending": executor._tiny_merge_pending,
            "merge_id": executor._tiny_merge_id,
            "merge_order_id": executor._tiny_merge_order_id,
            "merge_take_profit_price": (
                str(executor._tiny_merge_take_profit_price)
                if executor._tiny_merge_take_profit_price is not None else None
            ),
            "merge_ready": executor._tiny_merge_ready,
            "merge_completed": executor._tiny_merge_completed,
            "merge_finalized": executor._tiny_merge_finalized,
            "merge_restored": executor._tiny_merge_restored,
            "merge_reconciled": executor._tiny_merge_reconciled,
            "merge_remaining_amount": str(executor._tiny_merge_remaining_amount),
            "merge_cost_basis": str(executor._tiny_merge_cost_basis),
            "fill_checkpoint": list(executor._tiny_merge_fill_checkpoint),
            "reconciliation_required": executor._tiny_merge_reconciliation_required,
        }

    @staticmethod
    def _snapshot_merged_totals(executor) -> dict:
        return {
            field: str(sum((getattr(lot, field) for lot in executor.merged_exit_lots.values()), Decimal("0")))
            for field in ("remaining_amount", "exited_amount", "entry_quote", "exit_quote", "fees_quote")
        }

    @classmethod
    def _append_tiny_exit_events(cls, record, executor) -> None:
        if record is None:
            return
        fills = record.setdefault("fills", [])
        seen = {fill["trade_id"] for fill in fills}
        for (order_id, trade_id), event in executor._tiny_exit_fill_events.items():
            if order_id == record["client_order_id"] and trade_id not in seen:
                fill = cls._event_fill_record(trade_id, event)
                fills.append(fill)
                seen.add(trade_id)
                record["fees_quote"] = str(
                    Decimal(record.get("fees_quote", "0")) + Decimal(fill["fee_quote"])
                )

    @classmethod
    def _attach_tiny_aggregate_baseline(cls, record, executor) -> None:
        if record is None:
            return
        baseline = executor._tiny_exit_aggregate_baselines.get(record["client_order_id"])
        if baseline is not None:
            record["aggregate_baseline"] = {
                "filled_base": str(baseline["filled_base"]),
                "filled_quote": str(baseline["filled_quote"]),
                "fees_quote": str(baseline["fees_quote"]),
                "trade_ids": sorted(baseline["trade_ids"]),
            }

    @classmethod
    def _normalize_tiny_exit_record(cls, record, executor, tracked) -> None:
        if record is None:
            return
        cls._attach_tiny_aggregate_baseline(record, executor)
        cls._append_tiny_exit_events(record, executor)
        baseline = record.get("aggregate_baseline")
        baseline_trade_ids = set(baseline["trade_ids"]) if baseline is not None else set()
        record["fills"] = [
            fill for fill in record["fills"] if fill["trade_id"] not in baseline_trade_ids
        ]
        detailed_base = sum(
            (Decimal(fill["amount"]) for fill in record["fills"]), Decimal("0")
        )
        detailed_quote = sum(
            (Decimal(fill["quote"]) for fill in record["fills"]), Decimal("0")
        )
        detailed_fees = sum(
            (Decimal(fill["fee_quote"]) for fill in record["fills"]), Decimal("0")
        )
        if baseline is not None:
            record["filled_amount"] = str(Decimal(baseline["filled_base"]) + detailed_base)
            record["executed_amount_quote"] = str(
                Decimal(baseline["filled_quote"]) + detailed_quote
            )
            record["fees_quote"] = str(Decimal(baseline["fees_quote"]) + detailed_fees)
            detailed_trade_ids = {fill["trade_id"] for fill in record["fills"]}
            record["fill_checkpoint"]["trade_ids"] = sorted(
                baseline_trade_ids | detailed_trade_ids
            )
        else:
            record["fees_quote"] = str(detailed_fees)

        current_state = tracked.order.current_state if tracked.order is not None else None
        if current_state in (OrderState.CANCELED, OrderState.FAILED, OrderState.FILLED):
            record["status"] = current_state.name
        else:
            filled = Decimal(record["filled_amount"])
            original = Decimal(record["original_amount"])
            if filled == 0:
                record["status"] = "OPEN"
            elif filled < original:
                record["status"] = "PARTIALLY_FILLED"
            elif filled == original:
                # A missing real Completed event still makes the Paper adapter block.
                record["status"] = "FILLED"

    @classmethod
    def _snapshot_tiny_history(cls, executor) -> list:
        history = []
        for tracked in sorted(executor._failed_orders, key=lambda item: item.order_id or ""):
            order = tracked.order
            if order is None or order.trade_type != executor.close_order_side:
                continue
            record = cls._snapshot_order(tracked, include_fills=True)
            cls._normalize_tiny_exit_record(record, executor, tracked)
            if not record["fills"] and Decimal(record["filled_amount"]) == 0:
                continue
            record["record_kind"] = "tiny_historical_exit"
            history.append(record)
        return history

    @classmethod
    def snapshot(cls, executor) -> dict:
        config = executor.config
        loss_exit = executor._loss_exit
        include_fills = config.tiny is not None
        take_profit_order = cls._snapshot_order(
            executor._take_profit_limit_order,
            fallback_amount=config.amount,
            fallback_price=config.entry_price,
            fallback_side=executor.close_order_side.name,
            fallback_type=config.triple_barrier_config.take_profit_order_type.name,
            include_fills=include_fills,
        )
        close_order = executor._close_order
        if (take_profit_order is not None and close_order is not None
                and take_profit_order["client_order_id"] == close_order.order_id):
            close_order = None
        duplicate_order_ids = {
            take_profit_order["client_order_id"] if take_profit_order is not None else None,
            close_order.order_id if close_order is not None else None,
        }
        duplicate_order_ids.discard(None)
        record = {
            "executor_id": config.id,
            "recovery_adopted": executor._recovery_adopted,
            "executor_config": json.loads(config.model_dump_json()),
            "open_order": cls._snapshot_order(
                executor._open_order,
                fallback_amount=config.amount,
                fallback_price=config.entry_price,
                fallback_side=config.side.name,
                fallback_type=config.triple_barrier_config.open_order_type.name,
                include_fills=include_fills,
            ),
            "take_profit_order": take_profit_order,
            "close_order": cls._snapshot_order(close_order, include_fills=include_fills),
            "loss_exit_orders": [
                cls._snapshot_order(tracked, include_fills=include_fills)
                for tracked in executor._loss_exit_orders.values()
                if tracked.order_id not in duplicate_order_ids
            ],
            "terminal_order_ids": sorted(executor._loss_exit_terminal_order_ids),
            "loss_exit": {
                "state": loss_exit.state.value if loss_exit is not None else LossExitState.DISABLED.value,
                "lock_held": executor.loss_exit_lock_held,
                "loss_pct": str(loss_exit.loss_pct) if loss_exit is not None else "0",
                "condition_since": loss_exit.condition_since if loss_exit is not None else None,
                "eligible_since": loss_exit.eligible_since if loss_exit is not None else None,
                "last_successful_observation_at": (
                    loss_exit.last_successful_observation_at if loss_exit is not None else None
                ),
                "last_requote_at": loss_exit.last_requote_at if loss_exit is not None else None,
                "retry_after": loss_exit.retry_after if loss_exit is not None else None,
                "requote_count": loss_exit.requote_count if loss_exit is not None else 0,
                "reconciliation_required": executor._loss_exit_order_reconciliation_required,
            },
            "tiny_runtime": cls._snapshot_tiny_runtime(executor) if config.tiny is not None else None,
            "merged_exit_lots": [
                executor.merged_exit_lots[lot_id].model_dump(mode="json")
                for lot_id in sorted(executor.merged_exit_lots)
            ],
            "merged_exit_totals": cls._snapshot_merged_totals(executor),
            "applied_tiny_merge_ids": sorted(executor._applied_tiny_merge_ids),
            "applied_tiny_merge_order_ids": dict(sorted(executor._applied_tiny_merge_order_ids.items())),
            "pending_l1_merge": (
                executor._pending_l1_merge.model_dump(mode="json")
                if executor._pending_l1_merge is not None else None
            ),
            "pending_l1_merge_order_id": executor._pending_l1_merge_order_id,
            "pending_l1_merge_cost_quote": str(executor._pending_l1_merge_cost_quote),
            "merged_exit_fill_ids": sorted(
                [order_id, fill_id] for order_id, fill_id in executor._merged_exit_fill_ids
            ),
            "merged_exit_order_fees": {
                order_id: str(fees)
                for order_id, fees in sorted(executor._merged_exit_order_fees.items())
            },
            "tiny_merge_reconciliation_required": executor._tiny_merge_reconciliation_required,
        }
        if config.tiny is not None:
            cls._normalize_tiny_exit_record(
                take_profit_order, executor, executor._take_profit_limit_order
            )
            record["tiny_historical_exit_orders"] = cls._snapshot_tiny_history(executor)
            record["tiny_exit_history_version"] = 1
            record["tiny_exit_history_complete"] = True
        return record

    @classmethod
    def _restore_order(cls, record: dict, snapshot: RecoveredOrderSnapshot,
                       trading_pair: str, position_action: PositionAction, executor=None) -> TrackedOrder:
        if snapshot.status == "UNKNOWN":
            raise RecoveryBlocked(f"Order state is unknown: {record['client_order_id']}")
        if snapshot.client_order_id != record["client_order_id"]:
            raise RecoveryBlocked("Recovered order ID mismatch")
        original = Decimal(str(record["original_amount"]))
        previous_filled = Decimal(str(record["filled_amount"]))
        if snapshot.original_amount != original:
            raise RecoveryBlocked(f"Original amount changed for {snapshot.client_order_id}")
        if snapshot.filled_amount < previous_filled:
            raise RecoveryBlocked(f"Filled amount regressed for {snapshot.client_order_id}")
        order = InFlightOrder(
            client_order_id=snapshot.client_order_id,
            trading_pair=trading_pair,
            order_type=OrderType[snapshot.order_type],
            trade_type=TradeType[snapshot.side],
            amount=snapshot.original_amount,
            creation_timestamp=float(record.get("creation_timestamp") or snapshot.updated_at),
            price=snapshot.price,
            exchange_order_id=snapshot.exchange_order_id,
            initial_state=cls.ORDER_STATES[snapshot.status],
            position=position_action,
        )
        order.executed_amount_base = snapshot.filled_amount
        order.executed_amount_quote = Decimal(str(record.get(
            "executed_amount_quote", snapshot.filled_amount * snapshot.price
        )))
        order.last_update_timestamp = snapshot.updated_at
        quote_asset = trading_pair.split("-")[1]
        for fill in record.get("fills", []):
            fee_quote = Decimal(str(fill["fee_quote"]))
            trade_id = fill["trade_id"]
            order.order_fills[trade_id] = TradeUpdate(
                trade_id=trade_id,
                client_order_id=order.client_order_id,
                exchange_order_id=order.exchange_order_id or order.client_order_id,
                trading_pair=trading_pair,
                fill_timestamp=float(fill["timestamp"]),
                fill_price=Decimal(str(fill["price"])),
                fill_base_amount=Decimal(str(fill["amount"])),
                fill_quote_amount=Decimal(str(fill["quote"])),
                fee=AddedToCostTradeFee(
                    percent=Decimal("0"),
                    flat_fees=([TokenAmount(quote_asset, fee_quote)] if fee_quote > 0 else []),
                ),
            )
        if executor is not None and executor._is_paper_trade():
            executor._paper_trade_orders[order.client_order_id] = order
        if executor is None or executor.config.tiny is None:
            tracked = TrackedOrder(order_id=snapshot.client_order_id)
            tracked.order = order
            return tracked
        detailed_base = sum(
            (fill.fill_base_amount for fill in order.order_fills.values()), Decimal("0")
        )
        detailed_quote = sum(
            (fill.fill_quote_amount for fill in order.order_fills.values()), Decimal("0")
        )
        detailed_fees = sum(
            (fill.fee.fee_amount_in_token(
                trading_pair, fill.fill_price, fill.fill_base_amount, quote_asset
            ) for fill in order.order_fills.values()),
            Decimal("0"),
        )
        baseline_record = record.get("aggregate_baseline")
        if baseline_record is None:
            baseline_record = {
                "filled_base": snapshot.filled_amount - detailed_base,
                "filled_quote": order.executed_amount_quote - detailed_quote,
                "fees_quote": (
                    Decimal(str(record["fees_quote"])) - detailed_fees
                    if "fees_quote" in record else Decimal("0")
                ),
                "trade_ids": sorted(set(
                    record.get("fill_checkpoint", {}).get("trade_ids", [])
                ) - set(order.order_fills)),
            }
        baseline = {
            "filled_base": Decimal(str(baseline_record.get("filled_base", 0))),
            "filled_quote": Decimal(str(baseline_record.get("filled_quote", 0))),
            "fees_quote": Decimal(str(baseline_record.get("fees_quote", 0))),
            "trade_ids": set(baseline_record.get("trade_ids", [])),
        }
        if any(baseline[field] < 0 for field in ("filled_base", "filled_quote", "fees_quote")):
            raise RecoveryBlocked("Aggregate fill baseline is negative")
        if (any(baseline[field] > 0 for field in ("filled_base", "filled_quote", "fees_quote"))
                or baseline["trade_ids"] or "aggregate_baseline" in record):
            executor._tiny_exit_aggregate_baselines[order.client_order_id] = baseline
        tracked = TrackedOrder(order_id=snapshot.client_order_id)
        tracked.order = order
        return tracked

    @classmethod
    def _restore_tiny_history(cls, executor, record: dict) -> TrackedOrder:
        original = Decimal(str(record["original_amount"]))
        filled = Decimal(str(record["filled_amount"]))
        snapshot = RecoveredOrderSnapshot(
            client_order_id=record["client_order_id"],
            exchange_order_id=record.get("exchange_order_id"),
            side=record["side"],
            order_type=record["order_type"],
            price=Decimal(str(record["price"])),
            original_amount=original,
            filled_amount=filled,
            remaining_amount=original - filled,
            status=record["status"],
            updated_at=float(record.get("updated_at") or 0),
        )
        tracked = cls._restore_order(
            record, snapshot, executor.config.trading_pair, executor.close_position_action, executor=executor
        )
        tracked.order.executed_amount_quote = Decimal(str(record["executed_amount_quote"]))
        return tracked

    @staticmethod
    def _restore_tiny_ledgers(executor, record: dict) -> None:
        runtime = record.get("tiny_runtime")
        if runtime is not None:
            if runtime.get("cycle_id") != executor.config.tiny.cycle_id:
                raise RecoveryBlocked("Tiny runtime cycle does not match executor config")
            executor._tiny_entry_finished = bool(runtime.get("entry_finished", False))
            executor._tiny_entry_order_id = runtime.get("entry_order_id")
            executor._tiny_entry_terminal = bool(runtime.get("entry_terminal", False))
            executor._tiny_filled_amount = Decimal(str(runtime.get("filled_amount", "0")))
            executor._tiny_filled_quote = Decimal(str(runtime.get("filled_quote", "0")))
            executor._tiny_entry_fees_base = Decimal(str(runtime.get("entry_fees_base", "0")))
            executor._tiny_fill_ids = set(runtime.get("fill_ids", []))
            executor._tiny_merge_pending = bool(runtime.get("merge_pending", False))
            executor._tiny_merge_id = runtime.get("merge_id")
            executor._tiny_merge_order_id = runtime.get("merge_order_id")
            price = runtime.get("merge_take_profit_price")
            executor._tiny_merge_take_profit_price = Decimal(str(price)) if price is not None else None
            executor._tiny_merge_ready = bool(runtime.get("merge_ready", False))
            executor._tiny_merge_completed = bool(runtime.get("merge_completed", False))
            executor._tiny_merge_finalized = bool(runtime.get("merge_finalized", False))
            executor._tiny_merge_restored = bool(runtime.get("merge_restored", False))
            executor._tiny_merge_reconciled = bool(runtime.get("merge_reconciled", False))
            executor._tiny_merge_remaining_amount = Decimal(str(runtime.get("merge_remaining_amount", "0")))
            executor._tiny_merge_cost_basis = Decimal(str(runtime.get("merge_cost_basis", "0")))
            executor._tiny_merge_fill_checkpoint = list(runtime.get("fill_checkpoint", []))
            executor._tiny_merge_reconciliation_required = bool(runtime.get("reconciliation_required", False))
            executor._tiny_exit_fill_events = {}
            known_failed_ids = {tracked.order_id for tracked in executor._failed_orders}
            for historical in record.get("tiny_historical_exit_orders", []):
                if historical["client_order_id"] not in known_failed_ids:
                    executor._failed_orders.append(
                        ExecutorRuntimeRestorer._restore_tiny_history(executor, historical)
                    )
                    known_failed_ids.add(historical["client_order_id"])
            if executor._tiny_merge_finalized:
                executor.close_type = CloseType.COMPLETED
                executor.close_timestamp = executor._strategy.current_timestamp
                executor._status = RunnableStatus.TERMINATED
                executor._take_profit_limit_order = None
                executor._close_order = None
            elif executor._tiny_merge_pending and not executor._tiny_merge_completed:
                # A terminal Tiny TP cancellation is a merge checkpoint, not a held position.
                executor.close_type = None
                executor.close_timestamp = None
                executor._status = RunnableStatus.RUNNING
                executor._close_order = None
            elif (executor._tiny_entry_finished and executor._tiny_entry_terminal
                  and executor._tiny_filled_amount == 0):
                executor.close_type = CloseType.COMPLETED
                executor._status = RunnableStatus.SHUTTING_DOWN

        executor.merged_exit_lots = {
            lot["lot_id"]: TinyExitLot.model_validate(lot)
            for lot in record.get("merged_exit_lots", [])
        }
        executor._applied_tiny_merge_ids = set(record.get("applied_tiny_merge_ids", []))
        executor._applied_tiny_merge_order_ids = dict(record.get("applied_tiny_merge_order_ids", {}))
        pending = record.get("pending_l1_merge")
        executor._pending_l1_merge = TinyMergeReceipt.model_validate(pending) if pending is not None else None
        executor._pending_l1_merge_order_id = record.get("pending_l1_merge_order_id")
        executor._pending_l1_merge_cost_quote = Decimal(str(record.get("pending_l1_merge_cost_quote", "0")))
        executor._merged_exit_fill_ids = {
            (order_id, fill_id) for order_id, fill_id in record.get("merged_exit_fill_ids", [])
        }
        executor._merged_exit_order_fees = {
            order_id: Decimal(str(fees))
            for order_id, fees in record.get("merged_exit_order_fees", {}).items()
        }
        executor._tiny_merge_reconciliation_required = bool(
            record.get("tiny_merge_reconciliation_required", executor._tiny_merge_reconciliation_required)
        )

    @classmethod
    def restore(cls, executor, record: dict,
                snapshots: dict[str, RecoveredOrderSnapshot]) -> None:
        if record.get("executor_id") != executor.config.id:
            raise RecoveryBlocked("Executor ID mismatch")
        if executor.config.tiny is not None and (
            record.get("tiny_exit_history_version") != 1
            or record.get("tiny_exit_history_complete") is not True
            or not isinstance(record.get("tiny_historical_exit_orders"), list)
        ):
            raise RecoveryBlocked("Tiny complete-history marker/version is required")
        executor._recovery_adopted = bool(record.get("recovery_adopted", False))
        open_record = record.get("open_order")
        if open_record is None:
            if record.get("take_profit_order") is not None or record.get("loss_exit_orders"):
                runtime = record.get("tiny_runtime")
                proven_tiny_position = False
                if executor.config.tiny is not None and isinstance(runtime, dict):
                    try:
                        filled_amount = Decimal(str(runtime.get("filled_amount", "0")))
                        filled_quote = Decimal(str(runtime.get("filled_quote", "0")))
                        proven_tiny_position = bool(
                            runtime.get("entry_finished") and runtime.get("entry_terminal")
                            and runtime.get("entry_order_id")
                            and runtime.get("fill_ids")
                            and filled_amount.is_finite() and filled_amount > 0
                            and filled_quote.is_finite() and filled_quote >= 0
                        )
                    except (ArithmeticError, TypeError, ValueError):
                        proven_tiny_position = False
                if not proven_tiny_position:
                    raise RecoveryBlocked("Open order snapshot is missing")
        else:
            if open_record["client_order_id"] not in snapshots:
                raise RecoveryBlocked("Open order snapshot is missing")
            executor._open_order = cls._restore_order(
                open_record,
                snapshots[open_record["client_order_id"]],
                executor.config.trading_pair,
                PositionAction.OPEN,
                executor=executor,
            )
        tp_record = record.get("take_profit_order")
        restored_tiny_tp = None
        if tp_record is not None:
            order_id = tp_record["client_order_id"]
            if order_id not in snapshots:
                raise RecoveryBlocked(f"TP snapshot is missing: {order_id}")
            snapshot = snapshots[order_id]
            tracked = cls._restore_order(
                tp_record, snapshot, executor.config.trading_pair,
                executor.close_position_action, executor=executor,
            )
            if executor.config.tiny is not None:
                restored_tiny_tp = tracked
            if snapshot.status in ("OPEN", "PARTIALLY_FILLED"):
                executor._take_profit_limit_order = tracked
            elif snapshot.status == "FILLED":
                executor._close_order = tracked
                executor.close_type = CloseType.TAKE_PROFIT
                executor._status = RunnableStatus.SHUTTING_DOWN
            elif snapshot.status in ("CANCELED", "FAILED"):
                executor.close_type = CloseType.POSITION_HOLD
                executor._status = RunnableStatus.SHUTTING_DOWN
            executor._loss_exit_terminal_order_ids.add(order_id)
        for exit_record in record.get("loss_exit_orders", []):
            order_id = exit_record["client_order_id"]
            if order_id not in snapshots:
                raise RecoveryBlocked(f"Loss exit snapshot is missing: {order_id}")
            if executor._take_profit_limit_order and executor._take_profit_limit_order.order_id == order_id:
                tracked = executor._take_profit_limit_order
            elif executor._close_order and executor._close_order.order_id == order_id:
                tracked = executor._close_order
            else:
                tracked = cls._restore_order(
                    exit_record, snapshots[order_id], executor.config.trading_pair,
                    executor.close_position_action, executor=executor,
                )
            executor._loss_exit_orders[order_id] = tracked
        executor._loss_exit_terminal_order_ids.update(record.get("terminal_order_ids", []))
        loss_record = record.get("loss_exit", {})
        if executor._loss_exit is not None:
            state = LossExitState(loss_record.get("state", "WATCHING"))
            executor._loss_exit.state = state
            executor._loss_exit.loss_pct = Decimal(str(loss_record.get("loss_pct", "0")))
            executor._loss_exit.condition_since = loss_record.get("condition_since")
            executor._loss_exit.eligible_since = loss_record.get("eligible_since")
            executor._loss_exit.last_successful_observation_at = loss_record.get(
                "last_successful_observation_at"
            )
            executor._loss_exit.last_requote_at = loss_record.get("last_requote_at")
            executor._loss_exit.retry_after = loss_record.get("retry_after")
            executor._loss_exit.requote_count = int(loss_record.get("requote_count", 0))
            executor._loss_exit_activated = state in (
                LossExitState.ACTIVATING, LossExitState.ACTIVE, LossExitState.COMPLETED
            )
        executor._loss_exit_order_reconciliation_required = bool(
            loss_record.get("reconciliation_required", False)
        )
        cls._restore_tiny_ledgers(executor, record)
        if executor._is_paper_trade() and open_record is not None:
            open_snapshot = snapshots[open_record["client_order_id"]]
            if (open_snapshot.status == "CANCELED"
                    and executor._open_order is not None
                    and executor._open_order.executed_amount_base == 0):
                executor._open_order = None

        if executor._is_paper_trade() and executor.config.tiny is not None and tp_record is not None:
            tp_snapshot = snapshots[tp_record["client_order_id"]]
            if (tp_snapshot.status == "CANCELED" and executor._tiny_entry_finished
                    and executor._tiny_filled_amount > 0 and not executor._tiny_merge_pending
                    and not executor._tiny_merge_finalized
                    and not executor._tiny_merge_reconciliation_required):
                if restored_tiny_tp is None or restored_tiny_tp.order is None:
                    raise RecoveryBlocked("Restored Tiny TP is unavailable")
                previous_filled, _, _ = executor._current_l1_exit_totals(
                    fill_events=executor._tiny_exit_fill_events
                )
                executor._failed_orders.append(restored_tiny_tp)
                filled, _, _ = executor._current_l1_exit_totals(
                    fill_events=executor._tiny_exit_fill_events
                )
                if filled - previous_filled != tp_snapshot.filled_amount:
                    raise RecoveryBlocked("Tiny TP fill conservation failed")
                executor._take_profit_limit_order = None
                executor._close_order = None
                executor.close_type = None
                executor.close_timestamp = None
                executor._status = RunnableStatus.RUNNING

        executor._recovery_resume_pending_l1_merge = False
        if executor._pending_l1_merge is not None:
            if tp_record is None:
                raise RecoveryBlocked("Pending Tiny merge requires its own TP record")
            if (executor._pending_l1_merge_order_id
                    != tp_record["client_order_id"]):
                raise RecoveryBlocked("Pending Tiny merge order does not match its own TP")
            tp_status = snapshots[tp_record["client_order_id"]].status
            if tp_status == "FILLED":
                raise RecoveryBlocked("Pending Tiny merge conflicts with filled parent TP")
            if tp_status in ("CANCELED", "FAILED"):
                if executor._tiny_merge_reconciliation_required:
                    raise RecoveryBlocked("Pending Tiny merge requires reconciliation")
                executor.close_type = None
                executor.close_timestamp = None
                executor._status = RunnableStatus.RUNNING
                executor._close_order = None
                executor._recovery_resume_pending_l1_merge = True
        if (executor._is_paper_trade()
                and executor.status in (RunnableStatus.RUNNING, RunnableStatus.SHUTTING_DOWN)):
            executor._paper_recovery_resume_status = executor.status
