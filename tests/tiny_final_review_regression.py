import asyncio
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from controllers.generic.pmm_mister_tiny import TinyState
from executor_recovery_store_regression import valid_payload
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.strategy_v2.controllers.executor_recovery import validate_recovery_payload
from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard
from hummingbot.strategy_v2.executors.data_types import PositionSummary
from hummingbot.strategy_v2.models.executor_actions import (
    CreateExecutorAction,
    MergeTinyPositionAction,
    PrepareTinyMergeAction,
    RestoreTinyExitAction,
)
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType
from order_budget_executor_regression import make_executor
from tiny_executor_regression import (
    l1_band,
    make_tiny_controller,
    standard_info,
    tiny_info,
)
from tiny_merge_regression import (
    attach_tiny,
    cancel_order,
    create_open_order,
    create_tp_order,
    fill_order,
    make_l1_with_tp,
    make_orchestrator,
    make_tiny_with_tp,
    merge,
)
from tiny_recovery_regression import restore_from_snapshot


def make_current_tp(entry_amount, tp_amount, entry_fee=None):
    tiny = attach_tiny(make_executor(id="tiny-source"))
    tiny._strategy.sell.side_effect = ["tp-order", "restored-tp", "unused-tp"]
    tiny._status = RunnableStatus.RUNNING
    create_open_order(tiny)
    fill_order(
        tiny, "open-order", entry_amount, "100", "current-entry", TradeType.BUY,
        trade_fee=entry_fee,
    )
    tiny.finish_tiny_entry("tiny-1")
    tiny.place_take_profit_limit_order(amount=Decimal(tp_amount), price=Decimal("105"))
    create_tp_order(tiny, amount=Decimal(tp_amount), price=Decimal("105"))
    tiny._strategy.cancel.reset_mock()
    return tiny


def test_final_review_tiny_only_exposure_is_in_risk_without_relaxing_standard_filter():
    controller = make_tiny_controller()
    controller.positions_held = []
    controller.processed_data = {"reference_price": Decimal("700")}
    config = controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700"))
    tiny = tiny_info(config, filled="0.2", entry_finished=True, tp_open=True, tp_price="705")
    tiny.custom_info.update(
        current_position_average_price=Decimal("699.3"),
        current_market_price=Decimal("700"),
    )
    tiny.cum_fees_quote = Decimal("0.01")
    ordinary_without_loss_exit = standard_info("ordinary", TradeType.BUY, trading=True)
    controller.executors_info = [ordinary_without_loss_exit, tiny]

    positions = controller.get_positions_for_risk()

    assert len(positions) == 1
    assert positions[0].side == TradeType.BUY
    assert positions[0].amount == Decimal("0.2")
    assert positions[0].volume_traded_quote == tiny.filled_amount_quote
    assert positions[0].unrealized_pnl_quote == Decimal("0.14")


@pytest.mark.parametrize("failure", ["prevalidation", "parent_false"])
def test_final_review_merge_rejection_is_published_and_reconciles_latched_dispatch(failure):
    tiny = make_tiny_with_tp()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    parent = make_l1_with_tp()
    tiny.id = tiny.config.id
    parent.id = parent.config.id
    orchestrator = make_orchestrator([tiny, parent])
    controller = make_tiny_controller()
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.cycle_id = "tiny-1"
    controller._tiny_coordinator.merge_id = "merge-1"
    controller._tiny_coordinator.merge_source_executor_id = tiny.config.id
    controller.executors_info = [ExecutorInfoAdapter(tiny), ExecutorInfoAdapter(parent)]

    action = controller.tiny_merge_actions()[0]
    assert isinstance(action, MergeTinyPositionAction)
    if failure == "prevalidation":
        action.remaining_amount += Decimal("0.01")
    else:
        parent.close_type = CloseType.TAKE_PROFIT
    orchestrator.execute_action(action)

    info = parent.get_custom_info()
    assert info["tiny_merge_rejected"] is True
    assert info["tiny_merge_rejected_merge_id"] == "merge-1"
    assert info["tiny_merge_rejected_reason"]
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.RECONCILE
    assert controller._tiny_coordinator.last_error


@pytest.mark.parametrize("fill,expected", [("0.2", "0.3"), ("0.5", "0")])
def test_final_review_merge_remainder_uses_quantized_current_tp_original(fill, expected):
    tiny = make_current_tp(entry_amount="0.6", tp_amount="0.5")
    fill_order(tiny, "tp-order", fill, "105", f"quantized-{fill}", TradeType.SELL)

    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    if Decimal(expected) == 0:
        from tiny_merge_regression import complete_order
        complete_order(tiny, "tp-order", Decimal(fill))
    else:
        cancel_order(tiny, "tp-order")

    info = tiny.get_custom_info()
    assert info["tiny_merge_remaining_amount"] == Decimal(expected)
    assert info["tiny_merge_ready"] is (Decimal(expected) > 0)
    assert info["tiny_merge_completed"] is (Decimal(expected) == 0)


def test_final_review_tiny_entry_base_fee_uses_net_base_accounting():
    tiny = make_current_tp(
        entry_amount="1", tp_amount="0.9",
        entry_fee=AddedToCostTradeFee(flat_fees=[TokenAmount("ETH", Decimal("0.1"))]),
    )

    assert tiny.open_filled_amount == Decimal("0.9")
    fill_order(tiny, "tp-order", "0.2", "105", "base-fee-tp", TradeType.SELL)
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")

    assert tiny._tiny_merge_remaining_amount == Decimal("0.7")
    assert tiny._tiny_merge_cost_basis == Decimal("100") * Decimal("0.7") / Decimal("0.9")


def test_final_review_missing_parent_restore_routes_through_real_orchestrator():
    tiny = make_tiny_with_tp()
    assert tiny.prepare_tiny_merge("tiny-1", "merge-1")
    cancel_order(tiny, "tp-order")
    orchestrator = make_orchestrator([tiny])

    orchestrator.execute_action(RestoreTinyExitAction(
        controller_id="bot-a", executor_id=tiny.config.id, cycle_id="tiny-1"
    ))

    assert tiny._tiny_merge_restored
    assert tiny._take_profit_limit_order.order_id == "restored-tp"
    tiny.id = tiny.config.id
    controller = make_tiny_controller()
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.cycle_id = "tiny-1"
    controller._tiny_coordinator.merge_id = "merge-1"
    controller._tiny_coordinator.merge_source_executor_id = tiny.config.id
    controller._tiny_merge_restore_sent = "merge-1"
    controller.executors_info = [ExecutorInfoAdapter(tiny)]
    assert controller.tiny_merge_actions() == []
    assert controller._tiny_coordinator.state == TinyState.TP_ACTIVE


@pytest.mark.parametrize("first_side", [TradeType.BUY, TradeType.SELL])
def test_final_review_dual_exit_merges_each_side_before_cooldown_or_new_cycle(first_side):
    controller = make_tiny_controller()
    created = controller.tiny_actions_for_l1(l1_band(1), Decimal("700"), 100.0)
    configs = {action.executor_config.side: action.executor_config for action in created}
    buy = tiny_info(
        configs[TradeType.BUY], filled="0.2", entry_finished=True,
        tp_open=True, tp_price="710",
    )
    sell = tiny_info(
        configs[TradeType.SELL], filled="0.3", entry_finished=True,
        tp_open=True, tp_price="690",
    )
    by_side = {TradeType.BUY: buy, TradeType.SELL: sell}
    first = by_side[first_side]
    second = by_side[TradeType.SELL if first_side == TradeType.BUY else TradeType.BUY]
    controller.executors_info = [first, second] + [
        standard_info("l1-buy", TradeType.BUY, trading=True),
        standard_info("l1-sell", TradeType.SELL, trading=True),
    ]
    second_band = l1_band(2, "l1-buy-2", "l1-sell-2")

    first_actions = controller.tiny_actions_for_l1(second_band, Decimal("700"), 110.0)
    assert len(first_actions) == 1
    assert isinstance(first_actions[0], PrepareTinyMergeAction)
    assert first_actions[0].executor_id == first.id
    first_merge_id = first_actions[0].merge_id

    first.is_active = False
    first.is_done = True
    first.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        tiny_merge_ready=False,
        tiny_merge_finalized=True,
    )
    assert controller.tiny_actions_for_l1(second_band, Decimal("700"), 111.0) == []
    assert controller._tiny_coordinator.state == TinyState.DUAL_EXIT
    assert controller._tiny_coordinator.cooldown_until == 0

    third_band = l1_band(3, "l1-buy-3", "l1-sell-3")
    second_actions = controller.tiny_actions_for_l1(third_band, Decimal("700"), 200.0)
    assert len(second_actions) == 1
    assert isinstance(second_actions[0], PrepareTinyMergeAction)
    assert second_actions[0].executor_id == second.id
    assert not any(isinstance(action, CreateExecutorAction) for action in second_actions)

    second.is_active = False
    second.is_done = True
    second.custom_info.update(
        take_profit_order_open=False,
        remaining_position_amount=Decimal("0"),
        tiny_merge_ready=False,
        tiny_merge_finalized=True,
    )
    controller.market_data_provider.time.return_value = 201.0
    assert controller.tiny_actions_for_l1(third_band, Decimal("700"), 201.0) == []
    assert controller._tiny_coordinator.state == TinyState.MERGED
    assert controller._tiny_coordinator.applied_merge_ids == {
        first_merge_id, second_actions[0].merge_id,
    }
    assert controller._tiny_coordinator.cooldown_until == 261.0
    fourth_band = l1_band(4, "l1-buy-4", "l1-sell-4")
    assert controller.tiny_actions_for_l1(fourth_band, Decimal("700"), 260.0) == []
    assert len(controller.tiny_actions_for_l1(fourth_band, Decimal("700"), 261.0)) == 2


def test_final_review_historical_l1_exit_fees_survive_snapshot_and_restart():
    target = make_l1_with_tp()
    fill_order(
        target, "tp-order", "0.2", "110", "historical-fee-fill", TradeType.SELL,
        trade_fee=AddedToCostTradeFee(percent=Decimal("0.001")),
    )
    cancel_order(target, "tp-order")
    target.place_take_profit_limit_order(Decimal("0.8"), Decimal("110"))
    create_tp_order(target, "merged-tp", Decimal("0.8"), Decimal("110"))
    assert merge(target)
    cancel_order(target, "merged-tp")

    record = target.snapshot_recovery_state()
    payload = valid_payload()
    payload.update({"trading_pair": "ETH-USDT", "executors": [record]})
    validate_recovery_payload(payload)
    restored, _ = restore_from_snapshot(target)

    assert restored._merged_exit_order_fees["tp-order"] == Decimal("0.022")
    assert sum(restored._merged_exit_order_fees.values(), Decimal("0")) == Decimal("0.022")
    assert restored.merged_exit_lots["l1-1"].fees_quote == Decimal("0.022")


def test_final_review_tiny_insufficient_balance_does_not_pause_following_l1():
    OrderBudgetGuard.reset()
    tiny = make_tiny_with_tp()
    adjusted_candidate = MagicMock()
    adjusted_candidate.amount = Decimal("0")
    tiny.adjust_order_candidates = MagicMock(return_value=[adjusted_candidate])
    tiny.stop = MagicMock()

    asyncio.run(tiny.validate_sufficient_balance())

    assert tiny.close_type == CloseType.INSUFFICIENT_BALANCE
    tiny.stop.assert_called_once()
    assert not OrderBudgetGuard.is_paused("bot-a", 101.0)
    controller = make_tiny_controller()
    assert controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")) is not None


def test_final_review_tiny_proposal_errors_are_compact_and_sanitized():
    controller = make_tiny_controller()
    controller.market_data_provider.get_connector.return_value.quantize_order_amount.side_effect = RuntimeError(
        "api_key=do-not-publish"
    )

    assert controller.build_tiny_executor_config(TradeType.BUY, l1_band(), Decimal("700")) is None
    direct_error = controller._tiny_coordinator.last_error
    assert direct_error and "RuntimeError" in direct_error
    assert "do-not-publish" not in direct_error
    assert len(direct_error) <= 200

    controller._tiny_coordinator.last_error = None
    controller._tiny_band_for_l1 = MagicMock(side_effect=RuntimeError("secret=do-not-publish"))
    controller.processed_data = {"reference_price": Decimal("700")}
    assert controller._with_tiny_actions([]) == []
    outer_error = controller._tiny_coordinator.last_error
    assert outer_error and "RuntimeError" in outer_error
    assert "do-not-publish" not in outer_error
    assert len(outer_error) <= 200


@pytest.fixture(autouse=True)
def reset_budget_guard_around_final_review_test():
    OrderBudgetGuard.reset()
    yield
    OrderBudgetGuard.reset()


class ExecutorInfoAdapter:
    def __init__(self, executor):
        self._executor = executor
        self.id = executor.config.id
        self.config = executor.config

    @property
    def custom_info(self):
        return self._executor.get_custom_info()

    @property
    def is_active(self):
        return self._executor.is_active

    @property
    def is_done(self):
        return not self._executor.is_active
