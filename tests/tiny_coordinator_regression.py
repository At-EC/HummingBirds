from decimal import Decimal

from controllers.generic.pmm_mister_tiny import (
    TinyBand, TinyCoordinator, TinyState, TinyTpView,
)


def band(generation=2):
    return TinyBand(
        generation=generation,
        buy_executor_id=f"l1-buy-{generation}",
        sell_executor_id=f"l1-sell-{generation}",
        buy_price=Decimal("690"),
        sell_price=Decimal("710"),
    )


def open_tp(price="705", filled=False, status="OPEN"):
    return TinyTpView(
        cycle_id="tiny-1",
        source_executor_id="tiny-buy-1",
        parent_l1_executor_id="l1-buy-1",
        parent_l1_filled=filled,
        price=Decimal(price),
        status=status,
    )


def test_only_filled_parent_and_outside_tp_prepares_merge():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(), 100, open_tp("705", False), True).retain_tp
    assert coordinator.decide_l1(band(), 100, open_tp("720", False), True).retain_tp
    assert coordinator.decide_l1(band(), 100, open_tp("705", True), True).retain_tp
    decision = coordinator.decide_l1(band(), 100, open_tp("720", True), True)
    assert decision.prepare_merge
    assert decision.merge_cycle_id == "tiny-1"


def test_open_tp_is_retained_across_generations_without_budget():
    coordinator = TinyCoordinator()
    for generation in (1, 2, 3):
        decision = coordinator.decide_l1(
            band(generation), 100 + generation,
            open_tp(status="PARTIALLY_FILLED"), False,
        )
        assert decision.retain_tp
        assert not decision.create_entries
        assert not decision.prepare_merge
        assert coordinator.generation == generation
        assert coordinator.state == TinyState.TP_ACTIVE


def test_tp_close_requires_new_generation_and_cooldown():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(1), 90, None, True).create_entries
    coordinator.note_tp_closed("tiny-1", now=100, cooldown_seconds=60)
    assert not coordinator.can_start(generation=2, now=159)
    assert not coordinator.can_start(generation=1, now=160)
    assert coordinator.can_start(generation=2, now=160)


def test_merge_requires_new_generation_and_cooldown_and_records_recovery_data():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(1), 90, None, True).create_entries
    assert coordinator.decide_l1(band(2), 100, open_tp("720", True), True).prepare_merge
    coordinator.note_merged("tiny-1", "merge-1", now=100, cooldown_seconds=60)

    assert coordinator.applied_merge_ids == {"merge-1"}
    assert coordinator.last_error is None
    assert coordinator.state == TinyState.MERGED
    assert not coordinator.can_start(generation=3, now=159)
    assert not coordinator.can_start(generation=2, now=160)
    assert coordinator.can_start(generation=3, now=160)


def test_budget_only_skips_new_tiny_entries():
    coordinator = TinyCoordinator()
    decision = coordinator.decide_l1(band(), 100, None, False)
    assert not decision.create_entries
    assert decision.reason == "budget"


def test_entry_fill_moves_coordinator_to_entry_closing():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(), 100, None, True).create_entries
    coordinator.note_entry_filled()
    assert coordinator.state == TinyState.ENTRY_CLOSING


def test_duplicate_merge_does_not_mutate_any_coordinator_field():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(4), 90, None, True).create_entries
    coordinator.note_merged("tiny-1", "merge-1", now=100, cooldown_seconds=60)
    snapshot = vars(coordinator).copy()
    snapshot["applied_merge_ids"] = coordinator.applied_merge_ids.copy()

    coordinator.note_merged(
        "tiny-duplicate", "merge-1", now=999, cooldown_seconds=500,
    )
    assert vars(coordinator) == snapshot

    coordinator.note_merged("tiny-2", "merge-2", now=200, cooldown_seconds=30)
    assert coordinator.cycle_id == "tiny-2"
    assert coordinator.applied_merge_ids == {"merge-1", "merge-2"}
    assert coordinator.state == TinyState.MERGED
    assert coordinator.not_before_generation == 4
    assert coordinator.cooldown_until == 230
    assert coordinator.last_error is None
