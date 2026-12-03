import asyncio
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from controllers.generic.pmm_mister_tiny import TinyCoordinator, TinyState
from executor_recovery_store_regression import valid_payload
from hummingbot.strategy_v2.controllers.executor_recovery import (
    ExecutorRecoveryStore,
    RecoveredOrderSnapshot,
    validate_recovery_payload,
)
from hummingbot.strategy_v2.controllers.recovery_coordinator import RecoveryCoordinator
from hummingbot.strategy_v2.executors.position_executor.recovery import ExecutorRuntimeRestorer
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType
from order_budget_executor_regression import make_executor
from tiny_executor_regression import make_tiny_controller, tiny_info
from tiny_merge_regression import (
    cancel_order,
    create_tp_order,
    make_l1_with_tp,
    make_tiny_with_tp,
    merge,
)


def restored_executor(original):
    restored = make_executor(id=original.config.id)
    restored.config = original.config
    return restored


def snapshots_for(record):
    snapshots = {}
    orders = [
        record.get(field)
        for field in ("open_order", "take_profit_order", "close_order")
    ]
    orders.extend(record.get("loss_exit_orders", []))
    for order in orders:
        if order is None:
            continue
        original = Decimal(str(order["original_amount"]))
        filled = Decimal(str(order["filled_amount"]))
        snapshots[order["client_order_id"]] = RecoveredOrderSnapshot(
            client_order_id=order["client_order_id"],
            exchange_order_id=order.get("exchange_order_id"),
            side=order["side"],
            order_type=order["order_type"],
            price=Decimal(str(order["price"])),
            original_amount=original,
            filled_amount=filled,
            remaining_amount=original - filled,
            status=order.get("status") or ("FILLED" if filled == original else "OPEN"),
            updated_at=float(order.get("updated_at") or 100),
        )
    return snapshots


def restore_from_snapshot(original):
    record = original.snapshot_recovery_state()
    restored = restored_executor(original)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))
    return restored, record


def namespace_order_ids(record, prefix):
    record = deepcopy(record)
    mapping = {}
    orders = [record.get(field) for field in ("open_order", "take_profit_order", "close_order")]
    orders.extend(record.get("loss_exit_orders", []))
    for order in orders:
        if order is None:
            continue
        old_id = order["client_order_id"]
        mapping[old_id] = f"{prefix}-{old_id}"
        order["client_order_id"] = mapping[old_id]
    runtime = record.get("tiny_runtime")
    if runtime is not None:
        for field in ("entry_order_id", "merge_order_id"):
            if runtime.get(field) in mapping:
                runtime[field] = mapping[runtime[field]]
    record["terminal_order_ids"] = [mapping.get(value, value) for value in record["terminal_order_ids"]]
    record["applied_tiny_merge_order_ids"] = {
        merge_id: mapping.get(order_id, order_id)
        for merge_id, order_id in record["applied_tiny_merge_order_ids"].items()
    }
    if record.get("pending_l1_merge_order_id") in mapping:
        record["pending_l1_merge_order_id"] = mapping[record["pending_l1_merge_order_id"]]
    record["merged_exit_fill_ids"] = [
        [mapping.get(order_id, order_id), fill_id]
        for order_id, fill_id in record["merged_exit_fill_ids"]
    ]
    record["merged_exit_order_fees"] = {
        mapping.get(order_id, order_id): fees
        for order_id, fees in record["merged_exit_order_fees"].items()
    }
    return record


def pre_dispatch_merge_payload():
    source = make_tiny_with_tp()
    target = make_l1_with_tp()
    coordinator = TinyCoordinator()
    coordinator.restore({
        "state": "MERGE_CANCELLING",
        "cycle_id": "tiny-1",
        "generation": 2,
        "not_before_generation": 1,
        "cooldown_until": 0,
        "applied_merge_ids": [],
        "merge_id": "merge-1",
        "merge_source_executor_id": source.config.id,
    })
    payload = valid_payload()
    payload.update({
        "connector_name": "binance_paper_trade",
        "trading_pair": "ETH-USDT",
        "executors": [
            namespace_order_ids(source.snapshot_recovery_state(), "source"),
            namespace_order_ids(target.snapshot_recovery_state(), "l1"),
        ],
        "tiny_state": {
            **coordinator.snapshot(),
            "merge_dispatch": {"action": None, "finalize": None, "restore": None},
        },
    })
    return payload


def test_pre_dispatch_merge_checkpoint_without_source_or_parent_state_is_valid():
    payload = pre_dispatch_merge_payload()
    source = payload["executors"][0]
    parent = payload["executors"][1]
    assert source["tiny_runtime"]["merge_id"] is None
    assert source["tiny_runtime"]["merge_pending"] is False
    assert parent["pending_l1_merge"] is None
    assert parent["applied_tiny_merge_ids"] == []

    validate_recovery_payload(payload)


@pytest.mark.parametrize("mutation", ["dispatched", "other_source_merge", "source_pending"])
def test_pre_dispatch_merge_checkpoint_conflicts_still_block(mutation):
    payload = pre_dispatch_merge_payload()
    if mutation == "dispatched":
        payload["tiny_state"]["merge_dispatch"]["action"] = "merge-1"
    elif mutation == "other_source_merge":
        payload["executors"][0]["tiny_runtime"]["merge_id"] = "other-merge"
    else:
        payload["executors"][0]["tiny_runtime"]["merge_pending"] = True

    with pytest.raises(ValueError, match="merge"):
        validate_recovery_payload(payload)


def merge_recovery_payload():
    source = make_tiny_with_tp()
    assert source.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(source, "tp-order")
    target = make_l1_with_tp()
    assert merge(target, amount="0.6", cost="60")
    cancel_order(target, "tp-order")
    create_tp_order(target, "merged-tp", Decimal("1.6"), Decimal("110"))

    coordinator = TinyCoordinator()
    coordinator.restore({
        "state": "MERGE_CANCELLING",
        "cycle_id": "tiny-1",
        "generation": 2,
        "not_before_generation": 1,
        "cooldown_until": 0,
        "applied_merge_ids": [],
        "merge_id": "merge-1",
        "merge_source_executor_id": source.config.id,
    })
    payload = valid_payload()
    payload.update({
        "trading_pair": "ETH-USDT",
        "executors": [
            namespace_order_ids(source.snapshot_recovery_state(), "source"),
            namespace_order_ids(target.snapshot_recovery_state(), "l1"),
        ],
        "tiny_state": {
            **coordinator.snapshot(),
            "merge_dispatch": {
                "action": "merge-1",
                "finalize": None,
                "restore": None,
            },
        },
    })
    return payload, source, target


def test_old_payload_without_tiny_state_is_valid():
    payload = valid_payload()
    validate_recovery_payload(payload)
    assert "tiny_state" not in payload


@pytest.mark.parametrize("state", [
    TinyState.ENTRY_ACTIVE,
    TinyState.TP_ACTIVE,
    TinyState.DUAL_EXIT,
    TinyState.MERGE_CANCELLING,
    TinyState.RECONCILE,
])
def test_coordinator_state_round_trip(state):
    coordinator = TinyCoordinator()
    coordinator.restore({
        "state": state.value,
        "cycle_id": "tiny-1",
        "generation": 2,
        "not_before_generation": 1,
        "cooldown_until": 160,
        "applied_merge_ids": ["merge-1"],
        "merge_id": "merge-1" if state == TinyState.MERGE_CANCELLING else None,
        "merge_source_executor_id": "tiny-source" if state == TinyState.MERGE_CANCELLING else None,
        "last_error": "reconcile" if state == TinyState.RECONCILE else None,
    })

    restored = TinyCoordinator()
    restored.restore(coordinator.snapshot())

    assert restored.state == state
    assert restored.cycle_id == "tiny-1"
    assert restored.generation == 2
    assert restored.not_before_generation == 1
    assert restored.cooldown_until == 160
    assert restored.applied_merge_ids == {"merge-1"}
    assert restored.merge_id == ("merge-1" if state == TinyState.MERGE_CANCELLING else None)
    assert restored.merge_source_executor_id == (
        "tiny-source" if state == TinyState.MERGE_CANCELLING else None
    )


def test_merged_checkpoint_restores_cooldown_and_duplicate_suppression():
    coordinator = TinyCoordinator()
    coordinator.restore({
        "state": "MERGED",
        "cycle_id": "tiny-1",
        "generation": 2,
        "not_before_generation": 2,
        "cooldown_until": 160,
        "applied_merge_ids": ["merge-1"],
    })
    before = coordinator.snapshot()
    coordinator.note_merged("other", "merge-1", 999, 500)
    assert coordinator.snapshot() == before
    assert not coordinator.can_start(2, 159)
    assert coordinator.can_start(3, 160)


def test_executor_snapshot_contains_tiny_entry_and_merge_ledgers():
    source = make_tiny_with_tp()
    assert source.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(source, "tp-order")

    snapshot = source.snapshot_recovery_state()

    assert snapshot["tiny_runtime"]["entry_finished"] is True
    assert snapshot["tiny_runtime"]["filled_amount"] == "0.6"
    assert Decimal(snapshot["tiny_runtime"]["filled_quote"]) == Decimal("60")
    assert snapshot["tiny_runtime"]["fill_ids"] == ["tiny-entry-fill"]
    assert snapshot["tiny_runtime"]["merge_pending"] is True
    assert snapshot["tiny_runtime"]["merge_ready"] is True
    assert snapshot["tiny_runtime"]["merge_id"] == "merge-1"
    assert snapshot["tiny_runtime"]["merge_order_id"] == "tp-order"
    assert snapshot["tiny_runtime"]["fill_checkpoint"] == []


def test_merged_executor_snapshot_contains_lots_and_replacement_order_ids():
    target = make_l1_with_tp()
    assert merge(target)
    cancel_order(target, "tp-order")
    create_tp_order(target, "merged-tp", Decimal("1.08"), Decimal("110"))

    snapshot = target.snapshot_recovery_state()

    tiny_lot = next(lot for lot in snapshot["merged_exit_lots"] if lot["lot_id"] == "tiny-source")
    assert tiny_lot["cycle_id"] == "tiny-1"
    assert tiny_lot["remaining_amount"] == "0.08"
    assert snapshot["applied_tiny_merge_ids"] == ["merge-1"]
    assert snapshot["applied_tiny_merge_order_ids"] == {"merge-1": "merged-tp"}
    assert snapshot["pending_l1_merge"] is None
    assert snapshot["merged_exit_totals"]["remaining_amount"] == "1.08"


def test_merge_in_progress_restart_restores_without_duplicate_tp_or_position_hold():
    payload, source, target = merge_recovery_payload()
    validate_recovery_payload(payload)
    restored_source = restored_executor(source)
    restored_target = restored_executor(target)
    ExecutorRuntimeRestorer.restore(
        restored_source, payload["executors"][0], snapshots_for(payload["executors"][0])
    )
    ExecutorRuntimeRestorer.restore(
        restored_target, payload["executors"][1], snapshots_for(payload["executors"][1])
    )

    assert restored_source._tiny_merge_pending
    assert restored_source._tiny_merge_ready
    assert restored_source.close_type != CloseType.POSITION_HOLD
    assert restored_source.status == RunnableStatus.RUNNING
    assert restored_source._take_profit_limit_order is None
    assert restored_target.has_acknowledged_tiny_merge("merge-1")
    assert restored_target._take_profit_limit_order.order_id == payload["executors"][1][
        "applied_tiny_merge_order_ids"
    ]["merge-1"]

    assert not restored_target.merge_tiny_position(
        "merge-1", "tiny-1", "tiny-source", Decimal("0.6"), Decimal("60")
    )
    restored_target._strategy.cancel.assert_not_called()
    assert restored_source.finalize_tiny_merge("tiny-1", "merge-1", restored_target)
    restored_source._strategy.sell.assert_not_called()
    assert restored_source.close_type == CloseType.COMPLETED


def test_finalized_tiny_restore_is_terminal_without_new_exit_order():
    _, source, target = merge_recovery_payload()
    restored_source, _ = restore_from_snapshot(source)
    restored_target, _ = restore_from_snapshot(target)
    assert restored_source.finalize_tiny_merge("tiny-1", "merge-1", restored_target)

    final_record = restored_source.snapshot_recovery_state()
    final_source = restored_executor(restored_source)
    ExecutorRuntimeRestorer.restore(final_source, final_record, snapshots_for(final_record))

    assert final_source._tiny_merge_finalized
    assert final_source.close_type == CloseType.COMPLETED
    assert final_source.status == RunnableStatus.TERMINATED
    assert final_source._take_profit_limit_order is None
    final_source._strategy.sell.assert_not_called()


def test_pending_l1_merge_checkpoint_round_trip_does_not_replace_twice():
    target = make_l1_with_tp()
    assert merge(target)
    record = target.snapshot_recovery_state()

    restored = restored_executor(target)
    ExecutorRuntimeRestorer.restore(restored, record, snapshots_for(record))

    assert restored._pending_l1_merge.merge_id == "merge-1"
    assert restored._pending_l1_merge_order_id == "tp-order"
    assert restored._pending_l1_merge_cost_quote == Decimal("8")
    assert restored._take_profit_limit_order.order_id == "tp-order"
    assert not restored.merge_tiny_position(
        "merge-1", "tiny-1", "tiny-source", Decimal("0.08"), Decimal("8")
    )
    restored._strategy.cancel.assert_not_called()


def test_controller_tiny_snapshot_restores_merge_dispatch_checkpoints():
    controller = make_tiny_controller()
    controller._tiny_coordinator.restore({
        "state": "MERGE_CANCELLING",
        "cycle_id": "tiny-1",
        "generation": 2,
        "merge_id": "merge-1",
        "merge_source_executor_id": "tiny-source",
    })
    controller._tiny_merge_action_sent = "merge-1"
    controller._tiny_merge_finalize_sent = "merge-1"
    controller._tiny_merge_restore_sent = "merge-1"

    state = controller.snapshot_tiny_state()
    restored = make_tiny_controller()
    restored.restore_tiny_state(state)

    assert restored._tiny_coordinator.snapshot() == controller._tiny_coordinator.snapshot()
    assert restored._tiny_merge_action_sent == "merge-1"
    assert restored._tiny_merge_finalize_sent == "merge-1"
    assert restored._tiny_merge_restore_sent == "merge-1"


def test_restore_rejects_conflicting_coordinator_and_source_checkpoint():
    payload, _, _ = merge_recovery_payload()
    payload["tiny_state"]["merge_id"] = "other-merge"
    with pytest.raises(ValueError, match="merge"):
        validate_recovery_payload(payload)


def test_restore_rejects_missing_merge_parent():
    payload, _, _ = merge_recovery_payload()
    payload["executors"] = [payload["executors"][0]]
    with pytest.raises(ValueError, match="parent"):
        validate_recovery_payload(payload)


@pytest.mark.parametrize("field,value,match", [
    ("state", "UNKNOWN", "state"),
    ("generation", -1, "generation"),
    ("generation", float("inf"), "generation"),
    ("not_before_generation", -1, "generation"),
    ("cooldown_until", float("nan"), "cooldown"),
    ("cooldown_until", -1, "cooldown"),
])
def test_invalid_coordinator_fields_block_recovery(field, value, match):
    payload, _, _ = merge_recovery_payload()
    payload["tiny_state"][field] = value
    with pytest.raises(ValueError, match=match):
        validate_recovery_payload(payload)


def test_duplicate_merge_ids_are_rejected():
    payload, _, _ = merge_recovery_payload()
    payload["tiny_state"]["applied_merge_ids"] = ["merge-1", "merge-1"]
    with pytest.raises(ValueError, match="duplicate merge"):
        validate_recovery_payload(payload)

    payload, _, _ = merge_recovery_payload()
    payload["executors"][1]["applied_tiny_merge_ids"] = ["merge-1", "merge-1"]
    with pytest.raises(ValueError, match="duplicate merge"):
        validate_recovery_payload(payload)


def test_tiny_runtime_cycle_must_match_immutable_config():
    payload, _, _ = merge_recovery_payload()
    payload["executors"][0]["executor_config"]["tiny"]["cycle_id"] = "other-cycle"
    with pytest.raises(ValueError, match="cycle"):
        validate_recovery_payload(payload)


@pytest.mark.parametrize("field,value", [
    ("remaining_amount", "-0.1"),
    ("exited_amount", "-0.1"),
    ("entry_quote", "-1"),
    ("exit_quote", "-1"),
    ("fees_quote", "-1"),
    ("remaining_amount", "NaN"),
])
def test_virtual_lot_amounts_must_be_finite_and_nonnegative(field, value):
    payload, _, _ = merge_recovery_payload()
    payload["executors"][1]["merged_exit_lots"][1][field] = value
    with pytest.raises(ValueError, match="lot"):
        validate_recovery_payload(payload)


def test_virtual_lot_base_quote_and_fee_totals_are_conserved():
    payload, _, _ = merge_recovery_payload()
    target = payload["executors"][1]
    original = deepcopy(target["merged_exit_totals"])
    for field in ("remaining_amount", "exited_amount", "entry_quote", "exit_quote", "fees_quote"):
        target["merged_exit_totals"][field] = str(Decimal(original[field]) + Decimal("1"))
        with pytest.raises(ValueError, match="conservation"):
            validate_recovery_payload(payload)
        target["merged_exit_totals"][field] = original[field]


def test_unknown_order_blocks_tiny_recovery_before_any_restore_or_cancel():
    payload, _, _ = merge_recovery_payload()
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        store = ExecutorRecoveryStore("bot-a", Path(directory))
        store.save(payload)
        adapter = MagicMock()
        adapter.fetch_open_order_ids = AsyncMock(return_value=set())

        async def unknown_snapshot(order_id):
            for record in payload["executors"]:
                snapshots = snapshots_for(record)
                if order_id in snapshots:
                    snapshot = snapshots[order_id]
                    return RecoveredOrderSnapshot(
                        **{**snapshot.__dict__, "status": "UNKNOWN"}
                    )
            raise AssertionError(order_id)

        adapter.fetch_order_snapshot = AsyncMock(side_effect=unknown_snapshot)
        restorer = MagicMock()
        coordinator = RecoveryCoordinator(store, lambda: adapter, restorer)
        executors = [SimpleNamespace(config=SimpleNamespace(id=record["executor_id"]))
                     for record in payload["executors"]]

        asyncio.run(coordinator.reconcile(executors))

        assert coordinator.state == "BLOCKED"
        restorer.restore.assert_not_called()
        assert not hasattr(adapter, "cancel_order") or not adapter.cancel_order.called


def test_atomic_save_failure_preserves_previous_complete_tiny_state():
    payload, _, _ = merge_recovery_payload()
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        store = ExecutorRecoveryStore("bot-a", Path(directory))
        store.save(payload)
        changed = deepcopy(payload)
        changed["tiny_state"]["cooldown_until"] = 999

        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                store.save(changed)

        assert store.load() == payload
        assert store.load()["tiny_state"]["cooldown_until"] == 0


def test_controller_save_failure_marks_blocked_and_keeps_old_tiny_snapshot():
    payload, _, _ = merge_recovery_payload()
    controller = make_tiny_controller()
    controller.recovery_state = "READY"
    controller._recovery_pending = {}
    controller._recovery_actions = []
    controller._recovery_last_snapshots = None
    controller._recovery_coordinator = MagicMock()
    controller._recovery_coordinator.store.save.side_effect = OSError("disk full")

    controller.persist_recovery_snapshots(payload["executors"])

    assert controller.recovery_state == "BLOCKED"
    saved = controller._recovery_coordinator.store.save.call_args.args[0]
    assert saved["tiny_state"]["state"] == "WAIT_L1"


def test_final_review_condor_tiny_telemetry_is_compact_and_complete():
    from hummingbot.core.data_type.common import TradeType
    from tiny_executor_regression import l1_band

    controller = make_tiny_controller()
    controller.processed_data = {}
    config = controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700"))
    tiny = tiny_info(config, filled="0.2", entry_finished=True, tp_open=True, tp_price="705")
    tiny.custom_info.update(
        open_order_id="tiny-entry-order",
        take_profit_order_id="tiny-tp-order",
    )
    controller.executors_info = [tiny]
    controller._tiny_coordinator.restore({
        "state": "TP_ACTIVE",
        "cycle_id": config.tiny.cycle_id,
        "generation": 2,
        "not_before_generation": 1,
        "cooldown_until": 160,
        "last_error": "recoverable warning",
    })

    info = controller.get_custom_info()

    assert info["tiny_enabled"] is True
    assert info["tiny_state"] == "TP_ACTIVE"
    assert info["tiny_cycle_id"] == config.tiny.cycle_id
    assert info["tiny_l1_generation"] == 2
    assert info["tiny_open_entry_order_ids"] == []
    assert info["tiny_open_tp_order_ids"] == ["tiny-tp-order"]
    assert "tiny_take_profit_order_ids" not in info
    assert info["tiny_remaining_amount"] == Decimal("0.2")
    assert info["tiny_cooldown_remaining"] == 60
    assert info["tiny_merge_pending"] is False
    assert info["tiny_last_error"] == "recoverable warning"
    assert "api_key" not in info
    assert "secret" not in info
    assert "tiny_order_history" not in info


def test_condor_l1_merged_tiny_fields_remain_small():
    target = make_l1_with_tp()
    assert merge(target)
    cancel_order(target, "tp-order")
    create_tp_order(target, "merged-tp", Decimal("1.08"), Decimal("110"))

    info = target.get_custom_info()

    assert info["merged_tiny_remaining_amount"] == Decimal("0.08")
    assert info["merged_tiny_cycle_ids"] == ["tiny-1"]


def test_tiny_runtime_cycle_field_must_match_config():
    payload, _, _ = merge_recovery_payload()
    payload["executors"][0]["tiny_runtime"]["cycle_id"] = "other-cycle"
    with pytest.raises(ValueError, match="cycle"):
        validate_recovery_payload(payload)


def test_canceled_pending_parent_merge_resumes_only_after_post_ready_gate():
    from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator

    target = make_l1_with_tp()
    assert merge(target)
    record = target.snapshot_recovery_state()
    snapshots = snapshots_for(record)
    tp = snapshots["tp-order"]
    snapshots["tp-order"] = RecoveredOrderSnapshot(
        **{**tp.__dict__, "status": "CANCELED"}
    )
    restored = restored_executor(target)
    restored._strategy.sell.side_effect = ["merged-tp", "unexpected-duplicate"]
    other = make_executor(id="executor-2")
    other_record = other.snapshot_recovery_state()

    ExecutorRuntimeRestorer.restore(restored, record, snapshots)
    ExecutorRuntimeRestorer.restore(other, other_record, snapshots_for(other_record))

    restored._strategy.sell.assert_not_called()
    restored._strategy.cancel.assert_not_called()
    assert restored._pending_l1_merge is not None
    assert restored._recovery_resume_pending_l1_merge

    orchestrator = object.__new__(ExecutorOrchestrator)
    orchestrator.active_executors = {"bot-a": [restored, other]}
    orchestrator.logger = MagicMock(return_value=MagicMock())
    controller = SimpleNamespace(
        recovery_state="RESTORING",
        mark_recovery_blocked=MagicMock(),
    )
    orchestrator._resume_recovered_merges("bot-a", controller)
    restored._strategy.sell.assert_not_called()

    controller.recovery_state = "READY"
    orchestrator._resume_recovered_merges("bot-a", controller)

    assert restored.close_type != CloseType.POSITION_HOLD
    assert restored.status == RunnableStatus.RUNNING
    assert restored._pending_l1_merge is None
    assert restored._applied_tiny_merge_ids == {"merge-1"}
    assert restored._applied_tiny_merge_order_ids == {"merge-1": "merged-tp"}
    assert restored._take_profit_limit_order.order_id == "merged-tp"
    assert restored.amount_to_close == Decimal("1.08")
    restored._strategy.sell.assert_called_once()

    orchestrator._resume_recovered_merges("bot-a", controller)
    restored._strategy.sell.assert_called_once()
    controller.mark_recovery_blocked.assert_not_called()


def test_merge_prepare_checkpoint_before_parent_dispatch_is_valid():
    source = make_tiny_with_tp()
    assert source.prepare_tiny_merge("tiny-1", "merge-1")
    parent = make_l1_with_tp()
    coordinator = TinyCoordinator()
    coordinator.restore({
        "state": "MERGE_CANCELLING",
        "cycle_id": "tiny-1",
        "generation": 2,
        "merge_id": "merge-1",
        "merge_source_executor_id": source.config.id,
    })
    payload = valid_payload()
    payload.update({
        "trading_pair": "ETH-USDT",
        "executors": [
            namespace_order_ids(source.snapshot_recovery_state(), "source"),
            namespace_order_ids(parent.snapshot_recovery_state(), "l1"),
        ],
        "tiny_state": {
            **coordinator.snapshot(),
            "merge_dispatch": {"action": None, "finalize": None, "restore": None},
        },
    })

    validate_recovery_payload(payload)


def pending_parent_payload():
    target = make_l1_with_tp()
    assert merge(target)
    record = namespace_order_ids(target.snapshot_recovery_state(), "parent")
    payload = valid_payload()
    payload.update({"trading_pair": "ETH-USDT", "executors": [record]})
    return payload, target, record


def test_later_executor_id_mismatch_blocks_with_zero_restore_order_actions():
    import tempfile

    payload, target, first_record = pending_parent_payload()
    second = make_executor(id="executor-2")
    second_record = second.snapshot_recovery_state()
    payload["executors"].append(second_record)
    restored_first = restored_executor(target)
    restored_first._strategy.sell.side_effect = ["must-not-place"]
    restored_second = make_executor(id="executor-2")
    exchange_snapshots = snapshots_for(first_record)
    tp_id = first_record["take_profit_order"]["client_order_id"]
    tp = exchange_snapshots[tp_id]
    exchange_snapshots[tp_id] = RecoveredOrderSnapshot(
        **{**tp.__dict__, "status": "CANCELED"}
    )

    def restore_with_later_id_mismatch(executor, record, snapshots):
        if record["executor_id"] == "executor-2":
            executor.config.id = "wrong-id"
        return ExecutorRuntimeRestorer.restore(executor, record, snapshots)

    with tempfile.TemporaryDirectory() as directory:
        store = ExecutorRecoveryStore("bot-a", Path(directory))
        store.save(payload)
        adapter = MagicMock()
        adapter.fetch_order_snapshot = AsyncMock(
            side_effect=lambda order_id: exchange_snapshots[order_id]
        )
        adapter.fetch_open_order_ids = AsyncMock(return_value=set())
        coordinator = RecoveryCoordinator(
            store,
            lambda: adapter,
            SimpleNamespace(restore=restore_with_later_id_mismatch),
        )

        asyncio.run(coordinator.reconcile([restored_first, restored_second]))

    assert coordinator.state == "BLOCKED"
    restored_first._strategy.sell.assert_not_called()
    restored_first._strategy.buy.assert_not_called()
    restored_first._strategy.cancel.assert_not_called()
    restored_second._strategy.sell.assert_not_called()
    restored_second._strategy.buy.assert_not_called()
    restored_second._strategy.cancel.assert_not_called()


@pytest.mark.parametrize("failure", ["missing_tp", "mismatched_tp", "cross_owner_tp"])
def test_pending_merge_tp_ownership_defects_block_validation(failure):
    payload, _, first_record = pending_parent_payload()
    if failure == "missing_tp":
        first_record["take_profit_order"] = None
    elif failure == "mismatched_tp":
        first_record["pending_l1_merge_order_id"] = "not-the-owned-tp"
    else:
        other = make_l1_with_tp()
        other_record = namespace_order_ids(other.snapshot_recovery_state(), "other")
        other_record["executor_id"] = "other-l1"
        other_record["executor_config"]["id"] = "other-l1"
        payload["executors"].append(other_record)
        first_record["pending_l1_merge_order_id"] = other_record[
            "take_profit_order"
        ]["client_order_id"]

    with pytest.raises(ValueError, match="pending merge.*TP|pending merge order"):
        validate_recovery_payload(payload)


def test_tiny_only_empty_executor_payload_becomes_ready_with_restored_state():
    controller = make_tiny_controller()
    controller._loss_exit_recovery_store = MagicMock()
    controller._loss_exit_recovery_store.unfinished_records.return_value = []
    controller._loss_exit_recovery_required = False
    controller._recovery_pending = {}
    controller._recovery_actions = []
    controller.recovery_state = "PENDING"
    tiny_state = {
        "state": "MERGED",
        "cycle_id": "tiny-1",
        "generation": 4,
        "not_before_generation": 3,
        "cooldown_until": 160,
        "applied_merge_ids": ["merge-1"],
        "merge_id": "merge-1",
        "merge_source_executor_id": "tiny-source",
        "last_error": None,
        "merge_dispatch": {"action": None, "finalize": None, "restore": None},
    }
    controller._recovery_coordinator = MagicMock()
    controller._recovery_coordinator.load_snapshots = AsyncMock(return_value={
        "payload": {"executors": [], "tiny_state": tiny_state},
        "snapshots": {},
    })

    asyncio.run(controller._prepare_recovery_actions())

    assert controller.recovery_state == "READY"
    assert controller._recovery_actions == []
    assert controller._recovery_pending == {}
    assert controller._tiny_coordinator.state == TinyState.MERGED
    assert controller._tiny_coordinator.cycle_id == "tiny-1"
    assert controller._tiny_coordinator.generation == 4
    assert controller._tiny_coordinator.applied_merge_ids == {"merge-1"}


def mark_payload_as_new_entry_cycle(payload, new_cycle="new-cycle"):
    payload["tiny_state"].update({
        "state": "ENTRY_ACTIVE",
        "cycle_id": new_cycle,
        "generation": 3,
        "not_before_generation": 3,
        "merge_id": None,
        "merge_source_executor_id": None,
        "merge_dispatch": {"action": None, "finalize": None, "restore": None},
    })
    return payload


def test_new_entry_cycle_allows_finalized_old_merge_record():
    payload, source, target = merge_recovery_payload()
    assert source.finalize_tiny_merge("tiny-1", "merge-1", target)
    record = namespace_order_ids(source.snapshot_recovery_state(), "source")
    # Preserve real partial-fill history without carrying an active open entry.
    assert record["tiny_runtime"]["filled_amount"] == "0.6"
    assert record["tiny_runtime"]["entry_terminal"] is False
    record["open_order"] = None
    payload["executors"][0] = record
    mark_payload_as_new_entry_cycle(payload)

    validate_recovery_payload(payload)


@pytest.mark.parametrize("open_status", ["OPEN", "PARTIALLY_FILLED"])
def test_finalized_old_merge_with_open_entry_blocks_new_cycle(open_status):
    payload, source, target = merge_recovery_payload()
    assert source.finalize_tiny_merge("tiny-1", "merge-1", target)
    record = namespace_order_ids(source.snapshot_recovery_state(), "source")
    record["open_order"]["status"] = open_status
    payload["executors"][0] = record
    mark_payload_as_new_entry_cycle(payload)

    with pytest.raises(ValueError, match="cycle"):
        validate_recovery_payload(payload)


@pytest.mark.parametrize("unfinished", [
    "active_tp", "entry_not_finished", "finalized_but_active_tp",
    "merge_not_finalized",
])
def test_new_entry_cycle_still_blocks_unfinished_old_tiny(unfinished):
    payload = (merge_recovery_payload()[0] if unfinished == "merge_not_finalized"
               else pre_dispatch_merge_payload())
    source = payload["executors"][0]
    if unfinished == "entry_not_finished":
        source["take_profit_order"] = None
        source["close_order"] = None
        source["tiny_runtime"]["entry_finished"] = False
        source["tiny_runtime"]["entry_terminal"] = False
    elif unfinished == "finalized_but_active_tp":
        source["tiny_runtime"].update({
            "merge_pending": False, "merge_ready": False,
            "merge_finalized": True, "merge_restored": False,
        })
    mark_payload_as_new_entry_cycle(payload)

    with pytest.raises(ValueError, match="cycle"):
        validate_recovery_payload(payload)


@pytest.mark.parametrize("mode,allowed", [
    ("take_profit_only", True),
    ("close_only", True),
    ("both", False),
    ("neither", False),
    ("take_profit_not_filled", False),
    ("close_not_filled", False),
])
def test_retired_tiny_requires_exactly_one_filled_exit_record(tmp_path, mode, allowed):
    from paper_tiny_cycle_regression import close_only_handoff_payload

    payload, _, _, _, _ = close_only_handoff_payload(tmp_path)
    record = next(
        record for record in payload["executors"]
        if record.get("tiny_runtime") is not None
        and Decimal(record["tiny_runtime"]["filled_amount"]) == Decimal("0.008")
    )
    if mode == "take_profit_only":
        record["take_profit_order"] = record["close_order"]
        record["close_order"] = None
    elif mode == "both":
        record["take_profit_order"] = deepcopy(record["close_order"])
        record["take_profit_order"]["client_order_id"] = "distinct-tp-history"
    elif mode == "neither":
        record["take_profit_order"] = None
        record["close_order"] = None
    elif mode == "take_profit_not_filled":
        record["take_profit_order"] = record["close_order"]
        record["close_order"] = None
        record["take_profit_order"]["status"] = "OPEN"
    elif mode == "close_not_filled":
        record["close_order"]["status"] = "OPEN"

    if allowed:
        validate_recovery_payload(payload)
    else:
        with pytest.raises(ValueError, match="cycle"):
            validate_recovery_payload(payload)


def test_cycle_mismatch_diagnoses_active_old_tiny_without_sensitive_data():
    payload = pre_dispatch_merge_payload()
    mark_payload_as_new_entry_cycle(payload)

    with pytest.raises(ValueError) as error:
        validate_recovery_payload(payload)

    assert str(error.value) == (
        "Tiny runtime cycle and config/coordinator cycle differ: "
        "executor_id=tiny-source coordinator_state=ENTRY_ACTIVE "
        "coordinator_cycle=new-cycle config_cycle=tiny-1 runtime_cycle=tiny-1 "
        "is_retired_tiny_executor=False"
    )
    assert "0.6" not in str(error.value)
