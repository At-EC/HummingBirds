import asyncio
import math
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import List, Optional
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from controllers.generic import pmm_mister as _pmm_mister
from controllers.generic.pmm_mister_tiny import TinyBand, TinyCoordinator, TinyState, TinyTpView
from hummingbot.core.data_type.common import OrderType, PriceType, TradeType
from hummingbot.strategy_v2.controllers.executor_recovery import (
    ExecutorRecoveryStore,
    is_undispatched_merge_action_checkpoint,
    is_unstarted_entry_cycle_checkpoint,
    is_unstarted_merge_checkpoint,
)
from hummingbot.strategy_v2.controllers.loss_exit_recovery import LossExitRecoveryStore
from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard
from hummingbot.strategy_v2.controllers.recovery_coordinator import RecoveryCoordinator
from hummingbot.strategy_v2.executors.data_types import PositionSummary
from hummingbot.strategy_v2.executors.position_executor.data_types import (
    LossExitConfig,
    PositionExecutorConfig,
    TripleBarrierConfig,
)
from hummingbot.strategy_v2.executors.position_executor.loss_exit import LossExitState
from hummingbot.strategy_v2.executors.position_executor.recovery import ExecutorRuntimeRestorer
from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExecutionConfig
from hummingbot.strategy_v2.models.executor_actions import (
    ActivateLossExitAction,
    CancelTakeProfitAction,
    CreateExecutorAction,
    ExecutorAction,
    FinalizeTinyMergeAction,
    FinishTinyEntryAction,
    MergeTinyPositionAction,
    PrepareTinyMergeAction,
    RestoreTinyExitAction,
    StopExecutorAction,
)


class PMMisterLossExitConfig(_pmm_mister.PMMisterConfig):
    controller_name: str = "pmm_mister_loss_exit"
    loss_exit_trigger_pct: Optional[Decimal] = Field(
        default=None, json_schema_extra={"is_updatable": True}
    )
    loss_exit_offset_pct: Decimal = Field(
        default=Decimal("0.001"), json_schema_extra={"is_updatable": True}
    )
    loss_exit_cooldown_seconds: int = Field(
        default=60, json_schema_extra={"is_updatable": True}
    )
    loss_exit_activation_delay_seconds: int = Field(
        default=300, json_schema_extra={"is_updatable": True}
    )
    tp_order_distance_tolerance_pct: Decimal = Field(
        default=Decimal("0"), ge=0, lt=1,
        json_schema_extra={"is_updatable": True},
    )
    min_order_amount_quote: Decimal = Field(
        default=Decimal("0"), ge=0, json_schema_extra={"is_updatable": True}
    )
    no_budget_retry_seconds: int = Field(
        default=300, ge=1, json_schema_extra={"is_updatable": True}
    )
    no_budget_tp_cancel_distance_pct: Decimal = Field(
        default=Decimal("0"), ge=0, json_schema_extra={"is_updatable": True}
    )
    tiny_enabled: bool = Field(default=False, json_schema_extra={"is_updatable": True})
    tiny_buy_spread: Decimal = Field(default=Decimal("0.001"), gt=0)
    tiny_sell_spread: Decimal = Field(default=Decimal("0.001"), gt=0)
    tiny_buy_amount_quote: Decimal = Field(default=Decimal("10"), gt=0)
    tiny_sell_amount_quote: Decimal = Field(default=Decimal("10"), gt=0)
    tiny_take_profit: Decimal = Field(default=Decimal("0.004"), gt=0)
    tiny_cooldown_time: int = Field(default=300, ge=0)
    tiny_order_type: OrderType = Field(default=OrderType.LIMIT_MAKER)

    @field_validator("tiny_order_type", mode="before")
    @classmethod
    def parse_tiny_order_type(cls, value):
        return _pmm_mister.parse_enum_value(OrderType, value, "tiny_order_type")

    @field_validator("loss_exit_trigger_pct", mode="before")
    @classmethod
    def parse_optional_trigger(cls, value):
        if value is None or value == "":
            return None
        return Decimal(str(value))

    @model_validator(mode="after")
    def validate_paper_order_types(self):
        if not self.connector_name.endswith("_paper_trade"):
            return self
        field_names = ["open_order_type"]
        if self.take_profit is not None:
            field_names.append("take_profit_order_type")
        if self.tiny_enabled:
            field_names.append("tiny_order_type")
        unsupported = [
            field_name for field_name in field_names
            if getattr(self, field_name) == OrderType.LIMIT_MAKER
        ]
        if unsupported:
            fields = ", ".join(unsupported)
            raise ValueError(
                f"{fields}: PaperTradeExchange does not support LIMIT_MAKER; use LIMIT"
            )
        return self

    @model_validator(mode="after")
    def validate_loss_exit(self):
        if self.loss_exit_trigger_pct is None:
            return self
        LossExitConfig(
            trigger_pct=self.loss_exit_trigger_pct,
            offset_pct=self.loss_exit_offset_pct,
            cooldown_seconds=self.loss_exit_cooldown_seconds,
            activation_delay_seconds=self.loss_exit_activation_delay_seconds,
        )
        if not self.take_profit_order_type.is_limit_type():
            raise ValueError("loss_exit requires take_profit_order_type LIMIT or LIMIT_MAKER")
        return self

    @model_validator(mode="after")
    def validate_tiny(self):
        if not self.tiny_enabled:
            return self
        if not self.buy_spreads or not self.sell_spreads:
            raise ValueError("Tiny requires L1 buy and sell spreads")
        if self.tiny_buy_spread >= Decimal(str(self.buy_spreads[0])):
            raise ValueError("tiny_buy_spread must be smaller than L1")
        if self.tiny_sell_spread >= Decimal(str(self.sell_spreads[0])):
            raise ValueError("tiny_sell_spread must be smaller than L1")
        if not self.tiny_order_type.is_limit_type():
            raise ValueError("tiny_order_type must be LIMIT or LIMIT_MAKER")
        return self

    def tiny_price(self, reference_price: Decimal, side: TradeType) -> Decimal:
        spread = self.tiny_buy_spread if side == TradeType.BUY else self.tiny_sell_spread
        multiplier = Decimal("1") - spread if side == TradeType.BUY else Decimal("1") + spread
        return reference_price * multiplier


class PMMisterLossExit(_pmm_mister.PMMister):
    SNAPSHOT_MAX_AGE_SECONDS = 5

    def __init__(self, config: PMMisterLossExitConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self._loss_exit_recovery_store = LossExitRecoveryStore(config.id)
        self._loss_exit_recovery_required = self._loss_exit_recovery_store.has_records()
        self._loss_exit_runtime_owns_record = False
        self._loss_exit_recovery_executor_id: Optional[str] = None
        self._loss_exit_recovery_logged = False
        self.recovery_state = (
            "PENDING"
            if os.getenv("HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN", "").lower() == "true"
            else "DISABLED"
        )
        self._recovery_pending = {}
        self._recovery_actions = []
        self._recovery_task = None
        self._recovery_last_snapshots = None
        self._no_budget_last_cancel_pause_at = None
        store = ExecutorRecoveryStore(
            config.id, Path("data/pmm_mister_loss_exit/runtime")
        )

        def adapter_factory():
            if config.connector_name == "binance_paper_trade":
                import json
                from hummingbot.connector.exchange.paper_trade.paper_order_recovery import (
                    PaperOrderRecoveryAdapter,
                )
                meta = json.loads(Path("data/bot/meta.json").read_text(encoding="utf-8"))
                db_path = meta.get("db_path")
                if not isinstance(db_path, str) or not db_path.strip():
                    raise ValueError("Paper recovery db_path is required in data/bot/meta.json")
                payload = store.load()
                if payload is None:
                    raise ValueError("Paper recovery store is empty")
                adapter = PaperOrderRecoveryAdapter(payload, Path(db_path))
                adapter.db_path = Path(db_path)
                return adapter
            if config.connector_name != "binance":
                raise ValueError(f"Unsupported recovery connector: {config.connector_name}")
            from hummingbot.connector.exchange.binance.binance_order_recovery import (
                BinanceOrderRecoveryAdapter,
            )
            connector = self.market_data_provider.get_connector(config.connector_name)
            return BinanceOrderRecoveryAdapter(connector, config.trading_pair)

        self._recovery_coordinator = RecoveryCoordinator(
            store, adapter_factory, ExecutorRuntimeRestorer
        )
        self._tiny_coordinator = TinyCoordinator()
        self._tiny_band = None
        self._tiny_l1_generation = 0
        self._tiny_l1_pairs = {}
        self._tiny_parent_fills = set()
        self._tiny_merge_action_sent = None
        self._tiny_merge_finalize_sent = None
        self._tiny_merge_restore_sent = None
        self._tiny_restored_cycle_id = None

    def _ensure_tiny_state(self):
        """Keep lightweight test/recovery construction compatible with normal init."""
        if not hasattr(self, "_tiny_coordinator"):
            self._tiny_coordinator = TinyCoordinator()
        if not hasattr(self, "_tiny_band"):
            self._tiny_band = None
        if not hasattr(self, "_tiny_l1_generation"):
            self._tiny_l1_generation = 0
        if not hasattr(self, "_tiny_l1_pairs"):
            self._tiny_l1_pairs = {}
        if not hasattr(self, "_tiny_parent_fills"):
            self._tiny_parent_fills = set()
        if not hasattr(self, "_tiny_merge_action_sent"):
            self._tiny_merge_action_sent = None
        if not hasattr(self, "_tiny_merge_finalize_sent"):
            self._tiny_merge_finalize_sent = None
        if not hasattr(self, "_tiny_merge_restore_sent"):
            self._tiny_merge_restore_sent = None
        if not hasattr(self, "_tiny_restored_cycle_id"):
            self._tiny_restored_cycle_id = None
        return self._tiny_coordinator

    def snapshot_tiny_state(self) -> dict:
        coordinator = self._ensure_tiny_state()
        return {
            **coordinator.snapshot(),
            "merge_dispatch": {
                "action": self._tiny_merge_action_sent,
                "finalize": self._tiny_merge_finalize_sent,
                "restore": self._tiny_merge_restore_sent,
            },
        }

    def restore_tiny_state(self, data: Optional[dict], executor_records=None) -> None:
        coordinator = self._ensure_tiny_state()
        if data is None:
            return
        coordinator.restore(data)
        dispatch = data.get("merge_dispatch", {})
        checkpoint = {"tiny_state": data, "executors": executor_records}
        if is_unstarted_merge_checkpoint(checkpoint):
            # Only a fully proven no-side-effect checkpoint may restart merge evaluation.
            coordinator.state = TinyState.TP_ACTIVE
            coordinator.merge_id = None
            coordinator.merge_source_executor_id = None
        if is_unstarted_entry_cycle_checkpoint(checkpoint):
            # Unexpected exchange orders are reconciled before this restore hook.
            # Only the proven pre-Create window may retry the same L1 generation.
            coordinator.state = TinyState.TP_WAIT_REFRESH
            coordinator.not_before_generation = max(0, coordinator.generation - 1)
        self._tiny_merge_action_sent = dispatch.get("action")
        self._tiny_merge_finalize_sent = dispatch.get("finalize")
        self._tiny_merge_restore_sent = dispatch.get("restore")
        self._tiny_l1_generation = max(self._tiny_l1_generation, coordinator.generation)
        self._tiny_band = None
        self._tiny_l1_pairs = {}
        self._tiny_parent_fills = set()
        self._tiny_restored_cycle_id = None

    @staticmethod
    def _tiny_decimal(info: dict, key: str) -> Decimal:
        try:
            value = Decimal(str(info.get(key, 0)))
            return value if value.is_finite() else Decimal("0")
        except (InvalidOperation, TypeError, ValueError):
            return Decimal("0")

    def _note_tiny_exception(self, context: str, error: Exception):
        coordinator = self._ensure_tiny_state()
        # Exception text can contain connector credentials; telemetry keeps only type/context.
        coordinator.last_error = f"{context}: {type(error).__name__}"[:200]

    def build_tiny_executor_config(
            self, side: TradeType, band: TinyBand, reference_price: Decimal
    ) -> Optional[PositionExecutorConfig]:
        if not self.config.tiny_enabled:
            return None
        coordinator = self._ensure_tiny_state()
        try:
            connector = self.market_data_provider.get_connector(self.config.connector_name)
            price = connector.quantize_order_price(
                self.config.trading_pair, self.config.tiny_price(reference_price, side)
            )
            if not price.is_finite() or price <= 0:
                return None
            if not band.buy_price < price < band.sell_price:
                return None
            quote = (self.config.tiny_buy_amount_quote if side == TradeType.BUY
                     else self.config.tiny_sell_amount_quote)
            if quote < self.config.min_order_amount_quote:
                return None
            amount = connector.quantize_order_amount(
                self.config.trading_pair, quote / price
            )
            if not amount.is_finite() or amount <= 0:
                return None
            if amount * price < self.config.min_order_amount_quote:
                return None
        except Exception as error:
            self._note_tiny_exception(f"Tiny {side.name} config", error)
            self.logger().warning(f"Skipping Tiny {side.name} config: {error}")
            return None

        if coordinator.cycle_id is None:
            # Direct config construction still needs immutable cycle metadata.
            coordinator.cycle_id = uuid4().hex
        parent_id = band.buy_executor_id if side == TradeType.BUY else band.sell_executor_id
        return PositionExecutorConfig(
            timestamp=self.market_data_provider.time(),
            controller_id=self.config.id,
            level_id=f"tiny_{side.name.lower()}",
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            side=side,
            entry_price=price,
            amount=amount,
            leverage=1,
            min_order_amount_quote=self.config.min_order_amount_quote,
            no_budget_retry_seconds=self.config.no_budget_retry_seconds,
            triple_barrier_config=TripleBarrierConfig(
                take_profit=self.config.tiny_take_profit,
                open_order_type=self.config.tiny_order_type,
                take_profit_order_type=self.config.tiny_order_type,
            ),
            tiny=TinyExecutionConfig(
                cycle_id=coordinator.cycle_id,
                parent_l1_executor_id=parent_id,
                parent_l1_generation=band.generation,
                side=side,
            ),
        )

    def finish_tiny_pair(
            self, cycle_id: str, buy_executor_id: str, sell_executor_id: str
    ) -> List[ExecutorAction]:
        return [
            FinishTinyEntryAction(
                controller_id=self.config.id,
                executor_id=executor_id,
                cycle_id=cycle_id,
            )
            for executor_id in (buy_executor_id, sell_executor_id)
        ]

    def _tiny_l1_quotes(self, create_actions, stopped_executor_ids):
        quotes = {}
        for executor in self.executors_info:
            if not _pmm_mister.standard_executor_info(executor):
                continue
            if executor.id in stopped_executor_ids or not executor.is_active or executor.is_trading:
                continue
            level_id = getattr(executor.config, "level_id", None)
            if level_id in ("buy_0", "sell_0"):
                quotes[level_id] = executor.config
        for action in create_actions:
            if not isinstance(action, CreateExecutorAction):
                continue
            config = action.executor_config
            if getattr(config, "tiny", None) is not None:
                continue
            level_id = getattr(config, "level_id", None)
            if level_id in ("buy_0", "sell_0"):
                quotes[level_id] = config
        return quotes

    def _tiny_band_for_l1(self, create_actions, stopped_executor_ids) -> Optional[TinyBand]:
        """Resolve one generation for both quotes created or observed together."""
        self._ensure_tiny_state()
        quotes = self._tiny_l1_quotes(create_actions, stopped_executor_ids)
        if set(quotes) != {"buy_0", "sell_0"}:
            return None
        buy, sell = quotes["buy_0"], quotes["sell_0"]
        try:
            buy_price = Decimal(str(buy.entry_price))
            sell_price = Decimal(str(sell.entry_price))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not buy_price.is_finite() or not sell_price.is_finite() or buy_price <= 0 or sell_price <= 0:
            return None
        pair = (buy.id, sell.id)
        generation = self._tiny_l1_pairs.get(pair)
        if generation is None:
            self._tiny_l1_generation += 1
            generation = self._tiny_l1_generation
        # Only the current pair is needed to stabilize a shared batch generation.
        self._tiny_l1_pairs = {pair: generation}
        return TinyBand(generation, buy.id, sell.id, buy_price, sell_price)

    def _tiny_monitoring_band(self, create_actions, stopped_executor_ids, complete_band):
        """Track partial L1 replacements without making them eligible for new entries."""
        if complete_band is not None or self._tiny_band is None:
            return complete_band
        previous = self._tiny_band
        quotes = self._tiny_l1_quotes(create_actions, stopped_executor_ids)
        if not quotes:
            return previous
        buy = quotes.get("buy_0")
        sell = quotes.get("sell_0")
        buy_id = buy.id if buy is not None else previous.buy_executor_id
        sell_id = sell.id if sell is not None else previous.sell_executor_id
        if buy_id == previous.buy_executor_id and sell_id == previous.sell_executor_id:
            return previous
        try:
            buy_price = Decimal(str(buy.entry_price)) if buy is not None else previous.buy_price
            sell_price = Decimal(str(sell.entry_price)) if sell is not None else previous.sell_price
        except (InvalidOperation, TypeError, ValueError):
            return previous
        if not buy_price.is_finite() or not sell_price.is_finite() or buy_price <= 0 or sell_price <= 0:
            return previous
        self._tiny_l1_generation = max(self._tiny_l1_generation, previous.generation) + 1
        return TinyBand(
            self._tiny_l1_generation, buy_id, sell_id, buy_price, sell_price
        )

    def _record_tiny_parent_fills(self):
        for executor in self.executors_info:
            if not _pmm_mister.standard_executor_info(executor):
                continue
            level_id = getattr(executor.config, "level_id", None)
            if level_id not in ("buy_0", "sell_0"):
                continue
            if (executor.is_trading
                    or self._tiny_decimal(executor.custom_info, "open_filled_amount") > 0
                    or Decimal(str(executor.filled_amount_quote)) > 0):
                self._tiny_parent_fills.add(executor.id)

    def _tiny_follow_refresh_actions(self, previous: TinyBand, current: TinyBand):
        actions = []
        if previous is None or current.generation < previous.generation:
            return actions
        for side in (TradeType.BUY, TradeType.SELL):
            old_parent = (previous.buy_executor_id if side == TradeType.BUY
                          else previous.sell_executor_id)
            new_parent = (current.buy_executor_id if side == TradeType.BUY
                          else current.sell_executor_id)
            if old_parent == new_parent:
                continue
            for executor in self.executors_info:
                if not _pmm_mister.tiny_executor_info(executor):
                    continue
                tiny = getattr(executor.config, "tiny", None)
                if tiny is None or tiny.side != side or tiny.parent_l1_executor_id != old_parent:
                    continue
                info = executor.custom_info
                if (not executor.is_active or info.get("tiny_entry_finished", False)
                        or self._tiny_decimal(info, "tiny_filled_amount") > 0):
                    continue
                actions.append(FinishTinyEntryAction(
                    controller_id=self.config.id,
                    executor_id=executor.id,
                    cycle_id=tiny.cycle_id,
                ))
        return actions

    def _tiny_tp_view(self, executor) -> Optional[TinyTpView]:
        info = executor.custom_info
        if not info.get("take_profit_order_open", False):
            return None
        try:
            price = Decimal(str(info.get("take_profit_order_price")))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not price.is_finite() or price <= 0:
            return None
        tiny = executor.config.tiny
        filled = self._tiny_decimal(info, "tiny_filled_amount")
        remaining = self._tiny_decimal(info, "remaining_position_amount")
        closed = self._tiny_decimal(info, "close_filled_amount")
        status = "PARTIALLY_FILLED" if closed > 0 or remaining < filled else "OPEN"
        return TinyTpView(
            cycle_id=tiny.cycle_id,
            source_executor_id=executor.id,
            parent_l1_executor_id=tiny.parent_l1_executor_id,
            parent_l1_filled=tiny.parent_l1_executor_id in self._tiny_parent_fills,
            price=price,
            status=status,
        )

    def _prune_retired_tiny_parents(self, cycle_id: str):
        retired_parents = set()
        retained_parents = set()
        for executor in self.executors_info:
            if not _pmm_mister.tiny_executor_info(executor):
                continue
            tiny = getattr(executor.config, "tiny", None)
            if tiny is None:
                continue
            target = retired_parents if tiny.cycle_id == cycle_id else retained_parents
            target.add(tiny.parent_l1_executor_id)
        self._tiny_parent_fills.difference_update(retired_parents - retained_parents)

    def _tiny_cycle_complete(self, entries, state: TinyState) -> bool:
        if state not in {TinyState.ENTRY_CLOSING, TinyState.TP_ACTIVE, TinyState.DUAL_EXIT}:
            return False
        filled_entries = [
            entry for entry in entries
            if self._tiny_decimal(entry.custom_info, "tiny_filled_amount") > 0
        ]
        if not filled_entries:
            return False
        if state == TinyState.DUAL_EXIT and len({entry.config.tiny.side for entry in filled_entries}) != 2:
            return False
        for entry in filled_entries:
            info = entry.custom_info
            if entry.is_active or self._tiny_decimal(info, "remaining_position_amount") > 0:
                return False
            if self._tiny_decimal(info, "close_filled_amount") <= 0:
                return False
        return True

    def _tiny_executor_by_id(self, executor_id: Optional[str]):
        if executor_id is None:
            return None
        return next((executor for executor in self.executors_info if executor.id == executor_id), None)

    def _tiny_dual_exit_pending(self, cycle_id: str, source_id: str) -> bool:
        entries = [
            executor for executor in self.executors_info
            if _pmm_mister.tiny_executor_info(executor)
            and getattr(getattr(executor, "config", None), "tiny", None) is not None
            and executor.config.tiny.cycle_id == cycle_id
            and self._tiny_decimal(executor.custom_info, "tiny_filled_amount") > 0
        ]
        if len({executor.config.tiny.side for executor in entries}) != 2:
            return False
        return any(
            executor.id != source_id
            and (executor.is_active
                 or self._tiny_decimal(executor.custom_info, "remaining_position_amount") > 0)
            for executor in entries
        )

    def _tiny_merge_accepted_by_parent(self, executor) -> bool:
        tiny = getattr(getattr(executor, "config", None), "tiny", None)
        if tiny is None:
            return False
        parent = self._tiny_executor_by_id(tiny.parent_l1_executor_id)
        if (parent is None or not _pmm_mister.standard_executor_info(parent)
                or getattr(parent.config, "side", None) != tiny.side):
            return False
        info = executor.custom_info
        parent_info = parent.custom_info
        merge_id = info.get("tiny_merge_id")
        lot = (parent_info.get("merged_exit_lots") or {}).get(executor.id)
        return bool(
            merge_id and merge_id in (parent_info.get("applied_tiny_merge_ids") or [])
            and lot is not None and lot.get("cycle_id") == tiny.cycle_id
        )

    def _tiny_parent_l1_executor(self, tiny_executor):
        tiny = getattr(getattr(tiny_executor, "config", None), "tiny", None)
        info = tiny_executor.custom_info
        tiny_side = tiny.side if tiny is not None else info.get("tiny_side")
        if tiny_side is None:
            raise ValueError("Tiny parent direction metadata is missing")
        parent_id = (tiny.parent_l1_executor_id if tiny is not None
                     else info.get("tiny_parent_l1_executor_id"))
        parent = self._tiny_executor_by_id(parent_id)
        if parent is None or not _pmm_mister.standard_executor_info(parent):
            return None
        if tiny is not None:
            if getattr(parent.config, "side", None) != tiny.side:
                return None
            return parent
        parent_sides = [
            side for side in (
                getattr(parent.config, "side", None), parent.custom_info.get("side")
            ) if side is not None
        ]
        if not parent_sides or any(side != tiny_side for side in parent_sides):
            raise ValueError("Tiny custom-info parent direction is missing or mismatched")
        return parent

    def tiny_merge_actions(self) -> List[ExecutorAction]:
        coordinator = self._ensure_tiny_state()
        if coordinator.state != TinyState.MERGE_CANCELLING:
            return []
        cycle_id = coordinator.cycle_id
        merge_id = getattr(coordinator, "merge_id", None)
        source_id = getattr(coordinator, "merge_source_executor_id", None)
        if not cycle_id or not merge_id or not source_id:
            coordinator.state = TinyState.RECONCILE
            return []
        tiny = self._tiny_executor_by_id(source_id)
        if tiny is None:
            coordinator.state = TinyState.RECONCILE
            return []
        info = tiny.custom_info
        if (info.get("tiny_merge_reconciliation_required", False)
                or info.get("tiny_merge_id", merge_id) != merge_id
                or info.get("tiny_cycle_id", cycle_id) != cycle_id):
            coordinator.state = TinyState.RECONCILE
            return []
        if info.get("tiny_merge_finalized", False) or info.get("tiny_merge_completed", False):
            now = self.market_data_provider.time()
            dual_pending = self._tiny_dual_exit_pending(cycle_id, source_id)
            if info.get("tiny_merge_completed", False):
                if dual_pending:
                    coordinator.state = TinyState.DUAL_EXIT
                else:
                    coordinator.note_tp_closed(cycle_id, now, self.config.tiny_cooldown_time)
            elif dual_pending:
                coordinator.applied_merge_ids.add(merge_id)
                coordinator.state = TinyState.DUAL_EXIT
            else:
                coordinator.note_merged(cycle_id, merge_id, now, self.config.tiny_cooldown_time)
            return []
        if info.get("tiny_merge_restored", False):
            self._tiny_restored_cycle_id = cycle_id
            coordinator.state = (
                TinyState.DUAL_EXIT if self._tiny_dual_exit_pending(cycle_id, source_id)
                else TinyState.TP_ACTIVE
            )
            return []
        if not info.get("tiny_merge_ready"):
            return []
        if info.get("tiny_merge_pending", True) is not True:
            coordinator.state = TinyState.RECONCILE
            return []
        try:
            remaining_amount = Decimal(str(info["tiny_merge_remaining_amount"]))
            cost_quote = Decimal(str(info["tiny_merge_cost_quote"]))
        except (InvalidOperation, KeyError, TypeError, ValueError):
            coordinator.state = TinyState.RECONCILE
            return []
        if (not remaining_amount.is_finite() or remaining_amount <= 0
                or not cost_quote.is_finite() or cost_quote < 0):
            coordinator.state = TinyState.RECONCILE
            return []

        try:
            parent = self._tiny_parent_l1_executor(tiny)
        except ValueError:
            coordinator.state = TinyState.RECONCILE
            return []
        parent_info = parent.custom_info if parent is not None else {}
        if (parent_info.get("tiny_merge_reconciliation_required", False)
                or parent_info.get("tiny_merge_rejected", False)
                or parent_info.get("tiny_merge_rejected_merge_id") is not None):
            reason = parent_info.get("tiny_merge_rejected_reason") or "Tiny parent merge rejected"
            coordinator.last_error = str(reason)[:200]
            coordinator.state = TinyState.RECONCILE
            return []
        pending = parent_info.get("pending_l1_merge")
        if pending and (
            not isinstance(pending, dict)
            or pending.get("merge_id") != merge_id
            or pending.get("cycle_id") != cycle_id
            or pending.get("source_executor_id") != source_id
        ):
            coordinator.state = TinyState.RECONCILE
            return []
        parent_closed = (
            parent is None
            or bool(parent_info.get("close_type"))
            or getattr(parent, "is_done", False)
            or not getattr(parent, "is_active", True)
            or (
                parent_info.get("take_profit_order_open") is False
                and self._tiny_decimal(parent_info, "close_filled_amount") > 0
                and self._tiny_decimal(parent_info, "remaining_position_amount") <= 0
            )
        )
        merge_applied = merge_id in (parent_info.get("applied_tiny_merge_ids") or [])
        if merge_applied:
            if parent_closed:
                coordinator.state = TinyState.RECONCILE
                return []
            if not parent_info.get("take_profit_order_open", False):
                return []
            if self._tiny_merge_finalize_sent == merge_id:
                return []
            self._tiny_merge_finalize_sent = merge_id
            return [FinalizeTinyMergeAction(
                controller_id=self.config.id,
                executor_id=tiny.id,
                cycle_id=cycle_id,
                merge_id=merge_id,
            )]

        if parent_closed:
            if pending or self._tiny_merge_action_sent == merge_id:
                coordinator.state = TinyState.RECONCILE
                return []
            if self._tiny_merge_restore_sent == merge_id:
                return []
            self._tiny_merge_restore_sent = merge_id
            return [RestoreTinyExitAction(
                controller_id=self.config.id,
                executor_id=tiny.id,
                cycle_id=cycle_id,
            )]
        if pending or self._tiny_merge_action_sent == merge_id:
            return []
        self._tiny_merge_action_sent = merge_id
        return [MergeTinyPositionAction(
            controller_id=self.config.id,
            executor_id=parent.id,
            source_executor_id=tiny.id,
            cycle_id=cycle_id,
            merge_id=merge_id,
            remaining_amount=remaining_amount,
            cost_quote=cost_quote,
        )]

    def tiny_actions_for_l1(
            self, band: Optional[TinyBand], reference_price: Decimal, now: float,
            allow_create: bool = True,
    ) -> List[ExecutorAction]:
        if not self.config.tiny_enabled:
            return []
        coordinator = self._ensure_tiny_state()
        previous_band = self._tiny_band
        self._record_tiny_parent_fills()
        actions = []
        if band is not None:
            actions = self._tiny_follow_refresh_actions(previous_band, band)
            self._tiny_band = band
            coordinator.generation = band.generation
        if coordinator.state in {TinyState.MERGE_CANCELLING, TinyState.RECONCILE}:
            actions.extend(self.tiny_merge_actions())
            return actions

        all_tiny = [e for e in self.executors_info if _pmm_mister.tiny_executor_info(e)]
        entries = [
            e for e in all_tiny
            if getattr(getattr(e, "config", None), "tiny", None) is not None
            and e.config.tiny.cycle_id == coordinator.cycle_id
        ]
        filled = [e for e in entries if self._tiny_decimal(e.custom_info, "tiny_filled_amount") > 0]
        if filled and coordinator.state in {
                TinyState.ENTRY_ACTIVE, TinyState.ENTRY_CLOSING,
                TinyState.TP_ACTIVE, TinyState.DUAL_EXIT}:
            if coordinator.state == TinyState.ENTRY_ACTIVE:
                coordinator.note_entry_filled()
            both_filled = len({e.config.tiny.side for e in filled}) == 2
            if both_filled and not self._tiny_cycle_complete(entries, TinyState.DUAL_EXIT):
                coordinator.state = TinyState.DUAL_EXIT
            by_side = {e.config.tiny.side: e for e in entries}
            pending = [e for e in entries if not e.custom_info.get("tiny_entry_finished", False)]
            if TradeType.BUY in by_side and TradeType.SELL in by_side and pending:
                pair_actions = self.finish_tiny_pair(
                    coordinator.cycle_id, by_side[TradeType.BUY].id, by_side[TradeType.SELL].id
                )
                existing = {action.executor_id for action in actions}
                actions.extend(action for action in pair_actions if action.executor_id not in existing)
            if actions:
                return actions

        if (coordinator.state in {TinyState.ENTRY_ACTIVE, TinyState.ENTRY_CLOSING}
                and not filled and entries
                and all(not e.is_active or e.is_done for e in entries)):
            # Ordinary unfilled L1 recreation has no Tiny cooldown.
            coordinator.state = TinyState.WAIT_L1
            self._prune_retired_tiny_parents(coordinator.cycle_id)

        if self._tiny_cycle_complete(entries, coordinator.state):
            coordinator.note_tp_closed(
                coordinator.cycle_id, now, self.config.tiny_cooldown_time
            )
            self._prune_retired_tiny_parents(coordinator.cycle_id)

        tp_views = [view for view in (self._tiny_tp_view(e) for e in all_tiny) if view is not None]
        dual_exit = coordinator.state == TinyState.DUAL_EXIT
        if dual_exit and not tp_views:
            return actions
        if any(view.cycle_id == self._tiny_restored_cycle_id for view in tp_views):
            coordinator.state = TinyState.TP_ACTIVE
            return actions
        if any(e.is_active and self._tiny_decimal(e.custom_info, "remaining_position_amount") > 0
               for e in all_tiny) and not tp_views:
            return actions
        if band is None or not allow_create:
            if tp_views and coordinator.state in {TinyState.ENTRY_CLOSING, TinyState.TP_ACTIVE}:
                coordinator.state = TinyState.TP_ACTIVE
            return actions

        budget_allowed = not OrderBudgetGuard.is_paused(self.config.id, now)
        selected_tp = tp_views[0] if tp_views else None
        if dual_exit:
            selected_tp = next(
                (view for view in tp_views
                 if view.parent_l1_filled and not band.buy_price <= view.price <= band.sell_price),
                selected_tp,
            )
        decision = coordinator.decide_l1(band, now, selected_tp, budget_allowed)
        if dual_exit and not decision.prepare_merge:
            coordinator.state = TinyState.DUAL_EXIT
            return actions
        if decision.prepare_merge:
            view = selected_tp
            if view is None or view.cycle_id != decision.merge_cycle_id:
                coordinator.state = TinyState.RECONCILE
                return actions
            coordinator.cycle_id = view.cycle_id
            coordinator.merge_source_executor_id = view.source_executor_id
            coordinator.merge_id = uuid4().hex
            self._tiny_merge_action_sent = None
            self._tiny_merge_finalize_sent = None
            self._tiny_merge_restore_sent = None
            actions.append(PrepareTinyMergeAction(
                controller_id=self.config.id,
                executor_id=view.source_executor_id,
                cycle_id=view.cycle_id,
                merge_id=coordinator.merge_id,
            ))
            return actions
        if not decision.create_entries:
            return actions

        buy = self.build_tiny_executor_config(TradeType.BUY, band, reference_price)
        sell = self.build_tiny_executor_config(TradeType.SELL, band, reference_price)
        if buy is None or sell is None:
            coordinator.state = TinyState.WAIT_L1
            coordinator.cycle_id = None
            return actions
        actions.extend([
            CreateExecutorAction(controller_id=self.config.id, executor_config=buy),
            CreateExecutorAction(controller_id=self.config.id, executor_config=sell),
        ])
        return actions

    def _with_tiny_actions(self, actions: List[ExecutorAction]) -> List[ExecutorAction]:
        if not self.config.tiny_enabled or self.config.manual_kill_switch:
            return actions
        try:
            stopped = {
                action.executor_id for action in actions
                if isinstance(action, StopExecutorAction)
            }
            complete_band = self._tiny_band_for_l1(actions, stopped)
            monitoring_band = self._tiny_monitoring_band(actions, stopped, complete_band)
            reference_price = Decimal(str(self.processed_data.get("reference_price", 0)))
            allow_create = (
                complete_band is not None
                and reference_price.is_finite() and reference_price > 0
            )
            actions.extend(self.tiny_actions_for_l1(
                monitoring_band,
                reference_price,
                self.market_data_provider.time(),
                allow_create=allow_create,
            ))
        except Exception as error:
            # Tiny is subordinate to L1: a Tiny failure must not suppress L1 actions.
            self._note_tiny_exception("Tiny action proposal", error)
            self.logger().error(f"Tiny action proposal failed: {error}")
        return actions

    def _get_open_tp_prices(self, side: Optional[TradeType] = None) -> List[Decimal]:
        prices = []
        for executor in self.executors_info:
            if not _pmm_mister.standard_executor_info(executor):
                continue
            info = executor.custom_info
            if not info.get("take_profit_order_open", False):
                continue
            entry_side = getattr(getattr(executor, "config", None), "side", None)
            tp_side = None
            if entry_side == TradeType.BUY:
                tp_side = TradeType.SELL
            elif entry_side == TradeType.SELL:
                tp_side = TradeType.BUY
            if side is not None and tp_side != side:
                continue
            try:
                price = Decimal(str(info.get("take_profit_order_price")))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if price.is_finite() and price > 0:
                prices.append(price)
        return prices

    def _is_tp_distance_conflict(self, price: Decimal, side: Optional[TradeType] = None) -> bool:
        tolerance = self.config.tp_order_distance_tolerance_pct
        if tolerance <= 0:
            return False
        return any(
            abs(price - tp_price) / tp_price < tolerance
            for tp_price in self._get_open_tp_prices(side)
        )

    def _is_expected_tp_distance_conflict(self, level_id: str, price: Decimal) -> bool:
        take_profit = self.config.take_profit
        if not take_profit or not self.config.take_profit_order_type.is_limit_type():
            return False
        if level_id.startswith("buy"):
            tp_side = TradeType.SELL
            expected_tp_price = price * (1 + take_profit)
        elif level_id.startswith("sell"):
            tp_side = TradeType.BUY
            expected_tp_price = price * (1 - take_profit)
        else:
            return False
        return self._is_tp_distance_conflict(expected_tp_price, tp_side)

    def get_executor_config(self, level_id: str, price: Decimal, amount: Decimal):
        if self.recovery_state not in ("READY", "DISABLED"):
            return None
        now = self.market_data_provider.time()
        entry_side = (TradeType.BUY if level_id.startswith("buy")
                      else TradeType.SELL if level_id.startswith("sell") else None)
        if OrderBudgetGuard.is_paused(self.config.id, now, side=entry_side):
            return None
        allowed, reason = OrderBudgetGuard.check_minimum(
            self.config.id, amount, price, self.config.min_order_amount_quote
        )
        if not allowed:
            if OrderBudgetGuard.should_log(self.config.id, reason, now):
                self.logger().warning(reason)
            return None
        if self._is_expected_tp_distance_conflict(level_id, price):
            return None
        executor_config = super().get_executor_config(level_id, price, amount)
        executor_config.controller_id = self.config.id
        executor_config.min_order_amount_quote = self.config.min_order_amount_quote
        executor_config.no_budget_retry_seconds = self.config.no_budget_retry_seconds
        if self.config.loss_exit_trigger_pct is not None:
            barriers = executor_config.triple_barrier_config.model_copy(deep=True)
            barriers.loss_exit = LossExitConfig(
                trigger_pct=self.config.loss_exit_trigger_pct,
                offset_pct=self.config.loss_exit_offset_pct,
                cooldown_seconds=self.config.loss_exit_cooldown_seconds,
                activation_delay_seconds=self.config.loss_exit_activation_delay_seconds,
            )
            executor_config.triple_barrier_config = barriers
        return executor_config

    def _get_eligible_loss_exit_candidates(self, now: float) -> List:
        candidates = []
        for executor in self.executors_info:
            if not _pmm_mister.standard_executor_info(executor):
                continue
            info = executor.custom_info
            if not executor.is_active or not executor.is_trading:
                continue
            if info.get("loss_exit_state") != LossExitState.ELIGIBLE.value:
                continue
            if not info.get("take_profit_order_open", False):
                continue
            try:
                loss_pct = Decimal(str(info.get("loss_pct")))
                eligible_since = float(info.get("eligible_since"))
                observed_at = float(info.get("last_successful_observation_at"))
                observation_age = now - observed_at
                if not loss_pct.is_finite():
                    raise ValueError("loss_pct is not finite")
                if not math.isfinite(eligible_since) or eligible_since > now:
                    raise ValueError("eligible_since is not finite or is in the future")
                if not math.isfinite(observed_at) or not 0 <= observation_age <= self.SNAPSHOT_MAX_AGE_SECONDS:
                    raise ValueError("last successful observation is stale or invalid")
            except (InvalidOperation, TypeError, ValueError, OverflowError) as error:
                self.logger().warning(
                    f"Ignoring invalid loss exit candidate {executor.id}: {error}"
                )
                continue
            candidates.append(executor)
        return candidates

    def get_loss_exit_activation_action(self) -> Optional[ActivateLossExitAction]:
        # Loss exit must remain available during a budget pause: it cancels
        # the original TP and replaces it to release inventory and budget.
        if self.recovery_state not in ("READY", "DISABLED"):
            return None
        if self.config.manual_kill_switch or self._global_close_phase is not None:
            return None
        if self._loss_exit_runtime_owns_record:
            return None
        if any(executor.custom_info.get("loss_exit_lock_held", False) for executor in self.executors_info):
            return None

        candidates = self._get_eligible_loss_exit_candidates(self.market_data_provider.time())
        if not candidates:
            return None
        selected = min(
            candidates,
            key=lambda executor: (
                -Decimal(str(executor.custom_info["loss_pct"])),
                float(executor.custom_info["eligible_since"]),
                executor.id,
            ),
        )
        return ActivateLossExitAction(controller_id=self.config.id, executor_id=selected.id)

    def _get_owned_loss_exit_executor(self):
        return next(
            (item for item in self.executors_info
             if item.id == self._loss_exit_recovery_executor_id),
            None,
        )

    def _has_fresh_loss_exit_snapshot(self, info: dict) -> bool:
        try:
            snapshot_at = float(info.get("loss_exit_snapshot_at"))
            snapshot_age = self.market_data_provider.time() - snapshot_at
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(snapshot_at) and 0 <= snapshot_age <= self.SNAPSHOT_MAX_AGE_SECONDS

    def _loss_exit_reconciliation_required(self, info: dict) -> bool:
        record = self._loss_exit_recovery_store.load() or {}
        return bool(
            record.get("reconciliation_required", False)
            or info.get("loss_exit_reconciliation_required", False)
        )

    def _is_loss_exit_recovery_complete(self) -> bool:
        executor = self._get_owned_loss_exit_executor()
        if executor is None or executor.is_done is not True:
            return False
        info = executor.custom_info
        if info.get("loss_exit_state") not in {
                LossExitState.COMPLETED.value, LossExitState.TERMINATED.value}:
            return False
        if self._loss_exit_reconciliation_required(info):
            return False
        if info.get("loss_exit_lock_held", False) or info.get("active_exit_order_id"):
            return False
        return self._has_fresh_loss_exit_snapshot(info)

    def _is_loss_exit_activation_refused(self) -> bool:
        executor = self._get_owned_loss_exit_executor()
        if executor is None or not executor.is_active:
            return False
        info = executor.custom_info
        if info.get("loss_exit_state") not in {
                LossExitState.WATCHING.value,
                LossExitState.ACTIVATION_WAIT.value,
                LossExitState.ELIGIBLE.value}:
            return False
        if self._loss_exit_reconciliation_required(info):
            return False
        if info.get("loss_exit_lock_held", False) or info.get("active_exit_order_id"):
            return False
        return self._has_fresh_loss_exit_snapshot(info)

    def _save_loss_exit_recovery(self, executor_id: str, snapshot) -> None:
        previous = self._loss_exit_recovery_store.load() or {} if self._loss_exit_runtime_owns_record else {}
        active_order_id = snapshot.custom_info.get("active_exit_order_id") if snapshot else None
        reconciliation_required = bool(
            previous.get("reconciliation_required", False)
            or (snapshot and snapshot.custom_info.get("loss_exit_reconciliation_required", False))
        )
        if active_order_id is None:
            active_order_id = previous.get("active_order_id")
        self._loss_exit_recovery_store.save({
            "controller_id": self.config.id,
            "connector_name": self.config.connector_name,
            "trading_pair": self.config.trading_pair,
            "executor_id": executor_id,
            "active_order_id": active_order_id,
            "reconciliation_required": reconciliation_required,
        })
        self._loss_exit_recovery_executor_id = executor_id
        self._loss_exit_runtime_owns_record = True

    def _clear_loss_exit_recovery(self) -> None:
        self._loss_exit_recovery_store.clear()
        self._loss_exit_runtime_owns_record = False
        self._loss_exit_recovery_executor_id = None

    def _sync_loss_exit_recovery(self, actions: List[ExecutorAction]) -> None:
        activation = next((action for action in actions if isinstance(action, ActivateLossExitAction)), None)
        active = next(
            (executor for executor in self.executors_info
             if executor.custom_info.get("loss_exit_lock_held", False)),
            None,
        )
        if activation is not None:
            self._save_loss_exit_recovery(activation.executor_id, active)
            return
        if self._loss_exit_runtime_owns_record:
            owned = self._get_owned_loss_exit_executor()
            if (owned is not None
                    and owned.custom_info.get("loss_exit_reconciliation_required", False)):
                self._save_loss_exit_recovery(owned.id, owned)
            if self._is_loss_exit_recovery_complete() or self._is_loss_exit_activation_refused():
                self._clear_loss_exit_recovery()
            elif active is not None and active.id == self._loss_exit_recovery_executor_id:
                self._save_loss_exit_recovery(active.id, active)
            return
        if active is not None:
            self._save_loss_exit_recovery(active.id, active)

    def mark_recovery_blocked(self, error: str) -> None:
        self.recovery_state = "BLOCKED"
        self.logger().error(f"Order recovery blocked: {error}")

    def get_recovery_restore_data(self, executor_id: str):
        return self._recovery_pending.get(executor_id)

    def complete_recovery_executor(self, executor_id: str) -> None:
        self._recovery_pending.pop(executor_id, None)
        if not self._recovery_pending and self.recovery_state == "RESTORING":
            self.recovery_state = "READY"

    def _refresh_loss_exit_recovery_requirement(self, payload, terminal_order_ids=None) -> None:
        executor_records = payload.get("executors", []) if payload else []
        unresolved = self._loss_exit_recovery_store.unfinished_records(
            executor_records, terminal_order_ids=terminal_order_ids
        )
        self._loss_exit_recovery_required = bool(unresolved)

    async def _terminal_loss_exit_order_ids(self) -> set[str]:
        import json

        root = self._loss_exit_recovery_store.path.parent
        if not root.exists():
            return set()
        active_order_ids = set()
        for path in root.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            order_id = record.get("active_order_id")
            if order_id:
                active_order_ids.add(order_id)
        if not active_order_ids:
            return set()
        adapter = self._recovery_coordinator.adapter_factory()
        terminal = set()
        for order_id in sorted(active_order_ids):
            snapshot = await adapter.fetch_order_snapshot(order_id)
            if snapshot.status in {"FILLED", "CANCELED", "FAILED"}:
                terminal.add(order_id)
        return terminal

    async def _prepare_recovery_actions(self) -> None:
        try:
            recovered = await self._recovery_coordinator.load_snapshots()
            if recovered is None:
                self._refresh_loss_exit_recovery_requirement(None)
                self.recovery_state = "READY"
                return
            terminal_order_ids = await self._terminal_loss_exit_order_ids()
            self._refresh_loss_exit_recovery_requirement(
                recovered["payload"], terminal_order_ids=terminal_order_ids
            )
            self.restore_tiny_state(
                recovered["payload"].get("tiny_state"), recovered["payload"]["executors"]
            )
            actions = []
            for record in recovered["payload"]["executors"]:
                executor_id = record["executor_id"]
                executor_config = PositionExecutorConfig(**record["executor_config"])
                self._recovery_pending[executor_id] = {
                    "record": record,
                    "snapshots": recovered["snapshots"][executor_id],
                }
                actions.append(CreateExecutorAction(
                    controller_id=self.config.id,
                    executor_config=executor_config,
                ))
            self._recovery_actions = actions
            self.recovery_state = "RESTORING" if actions else "READY"
        except Exception as error:
            self.mark_recovery_blocked(str(error))

    def _recovery_actions_step(self) -> List[ExecutorAction]:
        if self.recovery_state == "PENDING":
            self.recovery_state = "RECONCILING"
            self._recovery_task = asyncio.create_task(self._prepare_recovery_actions())
        elif self.recovery_state == "RESTORING":
            actions, self._recovery_actions = self._recovery_actions, []
            return actions
        return []

    def persist_recovery_snapshots(self, executor_snapshots: List[dict]) -> None:
        if self.recovery_state not in ("READY", "DISABLED"):
            return
        import json
        tiny_state = self.snapshot_tiny_state() if self.config.tiny_enabled else None
        payload = {
            "schema_version": 1,
            "controller_id": self.config.id,
            "connector_name": self.config.connector_name,
            "trading_pair": self.config.trading_pair,
            "updated_at": self.market_data_provider.time(),
            "executors": executor_snapshots,
        }
        if tiny_state is not None:
            payload["tiny_state"] = tiny_state
        if is_undispatched_merge_action_checkpoint(payload):
            # The in-memory latch suppresses duplicates, but it must not make the
            # pre-side-effect disk checkpoint look dispatched after a restart.
            tiny_state["merge_dispatch"]["action"] = None
        comparable = json.dumps(
            {"executors": executor_snapshots, "tiny_state": tiny_state}, sort_keys=True
        )
        if comparable == self._recovery_last_snapshots:
            return
        try:
            self._recovery_coordinator.store.save(payload)
        except Exception as error:
            self.mark_recovery_blocked(str(error))
            return
        self._recovery_last_snapshots = comparable

    def get_no_budget_tp_cancel_action(self) -> Optional[CancelTakeProfitAction]:
        tolerance = self.config.no_budget_tp_cancel_distance_pct
        now = self.market_data_provider.time()
        if tolerance <= 0:
            return None
        current_price = self.market_data_provider.get_price_by_type(
            self.config.connector_name, self.config.trading_pair, PriceType.MidPrice
        )
        if current_price is None or not current_price.is_finite() or current_price <= 0:
            return None
        last_cancels = getattr(self, "_no_budget_last_cancel_pause_by_side", {})
        candidates = []
        for executor in self.executors_info:
            if not _pmm_mister.standard_executor_info(executor):
                continue
            info = executor.custom_info
            if not executor.is_active or not executor.is_trading:
                continue
            if (info.get("no_budget_tp_cancel_requested", False)
                    or info.get("loss_exit_lock_held", False)):
                continue
            if not info.get("take_profit_order_open", False):
                continue
            try:
                tp_price = Decimal(str(info.get("take_profit_order_price")))
                if not tp_price.is_finite() or tp_price <= 0:
                    continue
                if executor.config.side == TradeType.SELL:
                    tp_side = TradeType.BUY
                    distance = (current_price - tp_price) / current_price
                elif executor.config.side == TradeType.BUY:
                    tp_side = TradeType.SELL
                    distance = (tp_price - current_price) / current_price
                else:
                    continue
                if not distance.is_finite():
                    continue
            except (InvalidOperation, TypeError, ValueError):
                continue
            budget = OrderBudgetGuard.snapshot(self.config.id, now, side=tp_side)
            if not budget["no_budget_paused"]:
                continue
            pause_key = budget.get("no_budget_side")
            pause_at = budget.get("no_budget_paused_at")
            if last_cancels.get(pause_key) == pause_at:
                continue
            if distance > tolerance:
                candidates.append((distance, executor, tp_side, pause_key, pause_at))
        if not candidates:
            return None
        distance, selected, tp_side, pause_key, pause_at = max(
            candidates, key=lambda item: (item[0], item[1].id)
        )
        last_cancels[pause_key] = pause_at
        self._no_budget_last_cancel_pause_by_side = last_cancels
        self.logger().info(
            f"Cancel distant TP for no budget: executor={selected.id} "
            f"side={tp_side.name} distance={distance}"
        )
        return CancelTakeProfitAction(
            controller_id=self.config.id,
            executor_id=selected.id,
        )

    def determine_executor_actions(self) -> List[ExecutorAction]:
        if self.recovery_state not in ("READY", "DISABLED"):
            return self._recovery_actions_step()
        actions = super().determine_executor_actions()
        if self._loss_exit_recovery_required:
            if not self._loss_exit_recovery_logged:
                self.logger().error(
                    "Unfinished loss exit record found after restart. Reconcile exchange orders and "
                    "remaining balances, remove the recovery record, then restart this controller."
                )
                self._loss_exit_recovery_logged = True
            return [action for action in actions if isinstance(action, StopExecutorAction)]
        if self._loss_exit_runtime_owns_record:
            self._sync_loss_exit_recovery(actions)
            return self._with_tiny_actions(actions)
        cancel_action = self.get_no_budget_tp_cancel_action()
        if cancel_action is not None:
            actions.append(cancel_action)
            self._sync_loss_exit_recovery(actions)
            return self._with_tiny_actions(actions)
        activation = self.get_loss_exit_activation_action()
        if activation is not None and not any(
                isinstance(action, StopExecutorAction) and action.executor_id == activation.executor_id
                for action in actions):
            actions.append(activation)
        self._sync_loss_exit_recovery(actions)
        return self._with_tiny_actions(actions)

    def get_positions_for_risk(self) -> List[PositionSummary]:
        """Combine enabled executor exposure and net opposite sides by market."""
        positions = {
            (position.connector_name, position.trading_pair): position
            for position in super().get_positions_for_risk()
        }
        enabled_states = {
            LossExitState.WATCHING.value,
            LossExitState.ACTIVATION_WAIT.value,
            LossExitState.ELIGIBLE.value,
            LossExitState.ACTIVATING.value,
            LossExitState.ACTIVE.value,
        }
        seen_executor_ids = set()
        for executor in self.executors_info:
            info = executor.custom_info
            is_tiny = _pmm_mister.tiny_executor_info(executor)
            if (not executor.is_active or not executor.is_trading
                    or info.get("level_id") == "global_close"
                    or (not is_tiny and info.get("loss_exit_state") not in enabled_states)
                    or (is_tiny and self._tiny_merge_accepted_by_parent(executor))
                    or executor.id in seen_executor_ids
                    or "remaining_position_amount" not in info):
                continue
            seen_executor_ids.add(executor.id)
            try:
                amount = Decimal(str(info["remaining_position_amount"]))
                entry_price = Decimal(str(info["current_position_average_price"]))
                mark_price = Decimal(str(info.get(
                    "current_market_price", self.processed_data.get("reference_price")
                )))
                closed_amount = Decimal(str(info.get("close_filled_amount", "0")))
                closed_quote = Decimal(str(info.get("close_filled_amount_quote", "0")))
                volume = Decimal(str(executor.filled_amount_quote))
            except (InvalidOperation, TypeError, ValueError):
                self.logger().warning(f"Skipping invalid active position snapshot {executor.id}")
                continue
            if amount <= 0:
                continue
            side = executor.config.side
            unrealized = ((mark_price - entry_price) * amount if side == TradeType.BUY
                          else (entry_price - mark_price) * amount)
            realized = (closed_quote - closed_amount * entry_price if side == TradeType.BUY
                        else closed_amount * entry_price - closed_quote)
            active_position = PositionSummary(
                connector_name=executor.config.connector_name,
                trading_pair=executor.config.trading_pair,
                volume_traded_quote=volume,
                side=side,
                amount=amount,
                breakeven_price=entry_price,
                unrealized_pnl_quote=unrealized,
                realized_pnl_quote=realized,
                cum_fees_quote=executor.cum_fees_quote,
            )
            key = (active_position.connector_name, active_position.trading_pair)
            previous = positions.get(key)
            if previous is None:
                positions[key] = active_position
                continue
            previous_signed = previous.amount if previous.side == TradeType.BUY else -previous.amount
            active_signed = active_position.amount if side == TradeType.BUY else -active_position.amount
            net_amount = previous_signed + active_signed
            combined_realized = previous.realized_pnl_quote + active_position.realized_pnl_quote
            if previous_signed == 0 or active_signed == 0 or previous_signed * active_signed > 0:
                combined_unrealized = previous.unrealized_pnl_quote + active_position.unrealized_pnl_quote
            else:
                matched = min(abs(previous_signed), abs(active_signed))
                if previous_signed > 0:
                    combined_realized += (
                        active_position.breakeven_price - previous.breakeven_price
                    ) * matched
                else:
                    combined_realized += (
                        previous.breakeven_price - active_position.breakeven_price
                    ) * matched
                combined_unrealized = Decimal("0")
            if net_amount == 0:
                merged_side = previous.side
                breakeven_price = Decimal("0")
                combined_unrealized = Decimal("0")
            else:
                merged_side = TradeType.BUY if net_amount > 0 else TradeType.SELL
                if previous_signed == 0:
                    breakeven_price = active_position.breakeven_price
                elif active_signed == 0:
                    breakeven_price = previous.breakeven_price
                elif previous_signed * active_signed > 0:
                    total_weight = abs(previous_signed) + abs(active_signed)
                    breakeven_price = (
                        abs(previous_signed) * previous.breakeven_price
                        + abs(active_signed) * active_position.breakeven_price
                    ) / total_weight
                elif abs(previous_signed) > abs(active_signed):
                    breakeven_price = previous.breakeven_price
                else:
                    breakeven_price = active_position.breakeven_price
                if previous_signed * active_signed < 0:
                    combined_unrealized = (
                        (mark_price - breakeven_price) * abs(net_amount)
                        if merged_side == TradeType.BUY
                        else (breakeven_price - mark_price) * abs(net_amount)
                    )
            positions[key] = PositionSummary(
                connector_name=previous.connector_name,
                trading_pair=previous.trading_pair,
                volume_traded_quote=previous.volume_traded_quote + active_position.volume_traded_quote,
                side=merged_side,
                amount=abs(net_amount),
                breakeven_price=breakeven_price,
                unrealized_pnl_quote=combined_unrealized,
                realized_pnl_quote=combined_realized,
                cum_fees_quote=previous.cum_fees_quote + active_position.cum_fees_quote,
            )
        return [position for position in positions.values() if position.amount > 0]

    def stop_actions_proposal(self) -> List[ExecutorAction]:
        # Effectivization always wins: expiring TPs must never be kept alive by loss exit.
        return super().stop_actions_proposal()

    def get_custom_info(self) -> dict:
        info = super().get_custom_info()
        active_states = {LossExitState.ACTIVATING.value, LossExitState.ACTIVE.value}
        active = next(
            (executor for executor in self.executors_info
             if executor.custom_info.get("loss_exit_lock_held", False)
             and executor.custom_info.get("loss_exit_state") in active_states),
            None,
        )
        candidate_count = len(self._get_eligible_loss_exit_candidates(self.market_data_provider.time()))
        info.update({
            "recovery_state": self.recovery_state,
            "recovery_blocked": self.recovery_state == "BLOCKED",
            "loss_exit_active_executor": active.id if active else None,
            "loss_exit_active_side": active.config.side.name if active else None,
            "loss_exit_candidate_count": candidate_count,
            "loss_exit_active_price": active.custom_info.get("active_exit_price") if active else None,
            "loss_exit_remaining_amount": active.custom_info.get("remaining_exit_amount") if active else None,
        })
        coordinator = self._ensure_tiny_state()
        tiny_executors = [executor for executor in self.executors_info
                          if _pmm_mister.tiny_executor_info(executor)]
        tiny_entry_ids = [
            executor.custom_info["open_order_id"]
            for executor in tiny_executors
            if executor.is_active
            and not executor.custom_info.get("tiny_entry_finished", False)
            and executor.custom_info.get("open_order_id")
        ]
        tiny_tp_ids = [
            executor.custom_info["take_profit_order_id"]
            for executor in tiny_executors
            if executor.custom_info.get("take_profit_order_open", False)
            and executor.custom_info.get("take_profit_order_id")
        ]
        now = self.market_data_provider.time()
        info.update({
            "tiny_enabled": self.config.tiny_enabled,
            "tiny_state": coordinator.state.value,
            "tiny_cycle_id": coordinator.cycle_id,
            "tiny_l1_generation": coordinator.generation,
            "tiny_open_entry_order_ids": tiny_entry_ids,
            "tiny_open_tp_order_ids": tiny_tp_ids,
            "tiny_remaining_amount": sum(
                (self._tiny_decimal(executor.custom_info, "remaining_position_amount")
                 for executor in tiny_executors),
                Decimal("0"),
            ),
            "tiny_cooldown_remaining": max(coordinator.cooldown_until - now, 0),
            "tiny_merge_pending": coordinator.state == TinyState.MERGE_CANCELLING,
            "tiny_last_error": coordinator.last_error[:200] if coordinator.last_error else None,
        })
        info.update(OrderBudgetGuard.snapshot(self.config.id, now))
        info["min_order_amount_quote"] = str(self.config.min_order_amount_quote)
        return info
