from decimal import Decimal

import pytest

from controllers.generic.pmm_mister_tiny import TinyState
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.event.events import MarketOrderFailureEvent
from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard
from hummingbot.strategy_v2.executors.position_executor.loss_exit import LossExitState
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import PrepareTinyMergeAction
from order_budget_executor_regression import make_executor
from tiny_executor_regression import (
    cancel_entry,
    create_tp_order as acknowledge_executor_tp,
    fill_entry,
    l1_band,
    make_tiny_controller,
    standard_info,
    tiny_info,
)
from tiny_final_review_regression import ExecutorInfoAdapter
from tiny_merge_regression import (
    attach_tiny,
    cancel_order,
    complete_order,
    create_open_order,
    create_tp_order,
    fill_order,
    make_l1_with_tp,
    make_tiny_with_tp,
    merge,
)


@pytest.fixture(autouse=True)
def reset_budget_guard_around_wave_2_test():
    OrderBudgetGuard.reset()
    yield
    OrderBudgetGuard.reset()


def failure_event(order_id, message="terminal order failure"):
    return MarketOrderFailureEvent(
        timestamp=110.0,
        order_id=order_id,
        order_type=OrderType.LIMIT,
        error_message=message,
    )


@pytest.mark.parametrize("eligible_side", [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize("reverse", [False, True])
def test_wave_2_dual_prepare_dispatches_only_eligible_selected_source(eligible_side, reverse):
    controller = make_tiny_controller()
    created = controller.tiny_actions_for_l1(l1_band(1), Decimal("700"), 100.0)
    configs = {action.executor_config.side: action.executor_config for action in created}
    buy = tiny_info(
        configs[TradeType.BUY], filled="0.2", entry_finished=True,
        tp_open=True, tp_price="710" if eligible_side == TradeType.BUY else "701",
    )
    sell = tiny_info(
        configs[TradeType.SELL], filled="0.3", entry_finished=True,
        tp_open=True, tp_price="690" if eligible_side == TradeType.SELL else "699",
    )
    ordered = [sell, buy] if reverse else [buy, sell]
    controller.executors_info = ordered + [
        standard_info("l1-buy", TradeType.BUY, trading=True),
        standard_info("l1-sell", TradeType.SELL, trading=True),
    ]

    actions = controller.tiny_actions_for_l1(
        l1_band(2, "l1-buy-2", "l1-sell-2"), Decimal("700"), 110.0
    )

    assert len(actions) == 1
    assert isinstance(actions[0], PrepareTinyMergeAction)
    assert actions[0].executor_id == configs[eligible_side].id
    assert controller._tiny_coordinator.state == TinyState.MERGE_CANCELLING
    assert controller._tiny_coordinator.merge_source_executor_id == configs[eligible_side].id


def test_wave_2_pending_tiny_renewal_terminal_failure_recomputes_and_places_once():
    tiny = attach_tiny(make_executor())
    tiny._status = RunnableStatus.RUNNING
    tiny._strategy.sell.side_effect = ["tp-order", "tp-order-2"]
    create_open_order(tiny)
    assert tiny.finish_tiny_entry("tiny-1")
    fill_entry(tiny, "0.2", "80", "first-late-fill")
    tiny.control_barriers()
    acknowledge_executor_tp(tiny, "tp-order", Decimal("0.2"), Decimal("80.080"))
    cancel_entry(tiny)
    fill_entry(tiny, "0.3", "100", "second-late-fill")
    tiny.control_barriers()
    assert tiny._tiny_tp_renewal_order_id == "tp-order"
    assert tiny._strategy.sell.call_count == 1
    fill_order(tiny, "tp-order", "0.1", "80.080", "failure-race-fill", TradeType.SELL)

    tiny.process_order_failed_event(None, None, failure_event("tp-order"))

    expected_price = (Decimal("46") / Decimal("0.5")) * Decimal("1.001")
    assert tiny._strategy.sell.call_count == 2
    assert tiny._take_profit_limit_order.order_id == "tp-order-2"
    replacement = tiny._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.4")
    assert replacement[4] == expected_price
    assert replacement[3] == OrderType.LIMIT
    assert tiny._tiny_tp_renewal_order_id is None
    tiny.process_order_failed_event(None, None, failure_event("tp-order"))
    tiny.control_barriers()
    assert tiny._strategy.sell.call_count == 2
    assert tiny._close_order is None


def test_wave_2_prepare_merge_terminal_failure_publishes_reconciled_receipt():
    tiny = make_tiny_with_tp()
    fill_order(tiny, "tp-order", "0.2", "105", "before-terminal-failure", TradeType.SELL)
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")

    tiny.process_order_failed_event(None, None, failure_event("tp-order"))

    info = tiny.get_custom_info()
    assert info["tiny_merge_ready"] is True
    assert info["tiny_merge_reconciliation_required"] is False
    assert info["tiny_merge_remaining_amount"] == Decimal("0.4")
    assert info["tiny_merge_fill_checkpoint"] == ["before-terminal-failure"]
    assert tiny._take_profit_limit_order is None
    assert tiny._strategy.sell.call_count == 1
    tiny.process_order_failed_event(None, None, failure_event("tp-order"))
    assert tiny._strategy.sell.call_count == 1


def test_wave_2_parent_merge_terminal_failure_replaces_once_after_fill_reconciliation():
    parent = make_l1_with_tp()
    assert merge(parent)
    fill_order(parent, "tp-order", "0.2", "110", "parent-failure-race", TradeType.SELL)

    parent.process_order_failed_event(None, None, failure_event("tp-order"))

    assert parent._pending_l1_merge is None
    assert parent._tiny_merge_reconciliation_required is False
    assert parent._applied_tiny_merge_ids == {"merge-1"}
    assert parent._take_profit_limit_order.order_id == "merged-tp"
    replacement = parent._strategy.sell.call_args_list[-1].args
    assert replacement[2] == Decimal("0.88")
    assert replacement[4] == Decimal("110")
    assert parent.merged_exit_lots["l1-1"].exited_amount == Decimal("0.2")
    assert parent.merged_exit_lots["tiny-source"].remaining_amount == Decimal("0.08")
    parent.process_order_failed_event(None, None, failure_event("tp-order"))
    assert parent._strategy.sell.call_count == 2


def test_wave_2_tiny_no_budget_failure_event_does_not_pause_l1_and_ordinary_still_pauses():
    tiny = attach_tiny(make_executor())
    create_open_order(tiny)

    tiny.process_order_failed_event(None, None, failure_event("open-order", "NO BUDGET"))

    assert not OrderBudgetGuard.is_paused("bot-a", 101.0)
    controller = make_tiny_controller()
    assert controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")) is not None

    ordinary = make_executor()
    ordinary.process_order_failed_event(None, None, failure_event("open-order", "NO BUDGET"))
    assert OrderBudgetGuard.is_paused("bot-a", 101.0)


def test_wave_2_partial_tiny_tp_and_historical_fills_reduce_remaining_exactly_once():
    tiny = make_tiny_with_tp()
    fill_order(tiny, "tp-order", "0.2", "105", "partial-tp", TradeType.SELL)
    fill_order(tiny, "tp-order", "0.2", "105", "partial-tp", TradeType.SELL)

    assert tiny.amount_to_close == Decimal("0.4")
    assert tiny.get_custom_info()["remaining_position_amount"] == Decimal("0.4")

    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    assert tiny.restore_tiny_exit("tiny-1")
    create_tp_order(tiny, "restored-tp", Decimal("0.4"), Decimal("105"))
    fill_order(tiny, "restored-tp", "0.1", "105", "restored-partial", TradeType.SELL)
    assert tiny.amount_to_close == Decimal("0.3")

    fill_order(tiny, "restored-tp", "0.3", "105", "restored-final", TradeType.SELL)
    complete_order(tiny, "restored-tp", "0.4")
    assert tiny.amount_to_close == Decimal("0")
    assert tiny.get_custom_info()["remaining_position_amount"] == Decimal("0")


class RiskExecutorInfo(ExecutorInfoAdapter):
    def __init__(self, executor, loss_exit_state=None):
        super().__init__(executor)
        self._loss_exit_state = loss_exit_state

    def __getattr__(self, name):
        return getattr(self._executor, name)

    @property
    def filled_amount_quote(self):
        return (
            self._executor.open_filled_amount * Decimal("100")
            + self._executor.close_filled_amount * Decimal("110")
        )

    @property
    def custom_info(self):
        info = self._executor.get_custom_info()
        info["current_position_average_price"] = Decimal("100")
        info["current_market_price"] = Decimal("110")
        info["close_filled_amount_quote"] = info["close_filled_amount"] * Decimal("110")
        if self._loss_exit_state is not None:
            info["loss_exit_state"] = self._loss_exit_state
        return info


def test_wave_2_parent_accepted_handoff_counts_source_and_parent_exposure_once():
    source = make_tiny_with_tp()
    assert source.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(source, "tp-order")
    parent = make_l1_with_tp()
    assert merge(parent, amount="0.6", cost="60")
    cancel_order(parent, "tp-order")
    create_tp_order(parent, "merged-tp", Decimal("1.6"), Decimal("110"))
    assert not source._tiny_merge_finalized
    controller = make_tiny_controller()
    controller.positions_held = []
    controller.processed_data = {"reference_price": Decimal("110")}
    controller.executors_info = [
        RiskExecutorInfo(source),
        RiskExecutorInfo(parent, LossExitState.WATCHING.value),
    ]

    positions = controller.get_positions_for_risk()

    assert len(positions) == 1
    assert positions[0].amount == Decimal("1.6")
    assert source.status == RunnableStatus.RUNNING

    assert source.finalize_tiny_merge("tiny-1", "merge-1", parent)
    positions_after_finalize = controller.get_positions_for_risk()
    assert len(positions_after_finalize) == 1
    assert positions_after_finalize[0].amount == Decimal("1.6")
