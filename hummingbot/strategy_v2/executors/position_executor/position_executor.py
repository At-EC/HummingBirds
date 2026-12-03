import asyncio
import logging
from decimal import Decimal
from typing import Dict, List, Optional, Union

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.executors.position_executor.loss_exit import (
    LossExitState,
    LossExitTracker,
    calculate_loss_exit_price,
    calculate_loss_pct,
)
from hummingbot.strategy_v2.executors.position_executor.tiny import (
    TinyExitLot,
    TinyMergeReceipt,
    allocate_exit_fill,
)
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class PositionExecutor(ExecutorBase):
    _logger = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, strategy: StrategyV2Base, config: PositionExecutorConfig,
                 update_interval: float = 1.0, max_retries: int = 10):
        """
        Initialize the PositionExecutor instance.

        :param strategy: The strategy to be used by the PositionExecutor.
        :param config: The configuration for the PositionExecutor, subclass of PositionExecutoConfig.
        :param update_interval: The interval at which the PositionExecutor should be updated, defaults to 1.0.
        :param max_retries: The maximum number of retries for the PositionExecutor, defaults to 5.
        """
        # The config validates itself on construction, see PositionExecutorConfig.
        super().__init__(strategy=strategy, config=config, connectors=[config.connector_name],
                         update_interval=update_interval, max_retries=max_retries)
        if not config.entry_price:
            open_order_price_type = PriceType.BestBid if config.side == TradeType.BUY else PriceType.BestAsk
            config.entry_price = self.get_price(config.connector_name, config.trading_pair,
                                                price_type=open_order_price_type)
        self.config: PositionExecutorConfig = config
        try:
            self.trading_rules = self.get_trading_rules(self.config.connector_name, self.config.trading_pair)
        except AttributeError:
            if not self.config.connector_name.endswith("_paper_trade"):
                raise
            # PaperTradeExchange does not expose exchange trading rules. Its
            # own quantization still applies; use unconstrained minimums here.
            self.trading_rules = TradingRule(self.config.trading_pair)

        # Order tracking
        self._paper_trade_orders: Dict[str, InFlightOrder] = {}
        self._open_order: Optional[TrackedOrder] = None
        self._close_order: Optional[TrackedOrder] = None
        self._take_profit_limit_order: Optional[TrackedOrder] = None
        self._last_take_profit_order_amount = Decimal("0")
        self._last_take_profit_order_price: Optional[Decimal] = None
        self._failed_orders: List[TrackedOrder] = []
        self._trailing_stop_trigger_pct: Optional[Decimal] = None

        self._tiny_entry_finished = False
        self._tiny_entry_order_id: Optional[str] = None
        self._tiny_entry_terminal = False
        self._tiny_filled_amount = Decimal("0")
        self._tiny_filled_quote = Decimal("0")
        self._tiny_entry_fees_base = Decimal("0")
        self._tiny_fill_ids = set()
        self._tiny_tp_renewal_order_id: Optional[str] = None
        self._tiny_tp_renewal_amount: Optional[Decimal] = None
        self._tiny_tp_renewal_price: Optional[Decimal] = None

        # Source-side Tiny merge state. A ready receipt is published only after
        # the original Tiny TP reaches a terminal cancellation and its fills are reconciled.
        self._tiny_merge_pending = False
        self._tiny_merge_id: Optional[str] = None
        self._tiny_merge_order_id: Optional[str] = None
        self._tiny_merge_take_profit_price: Optional[Decimal] = None
        self._tiny_merge_ready = False
        self._tiny_merge_completed = False
        self._tiny_merge_finalized = False
        self._tiny_merge_restored = False
        self._tiny_merge_reconciled = False
        self._tiny_merge_remaining_amount = Decimal("0")
        self._tiny_merge_cost_basis = Decimal("0")
        self._tiny_merge_fill_checkpoint: List[str] = []
        self._tiny_exit_fill_events: Dict[tuple, OrderFilledEvent] = {}
        self._tiny_exit_aggregate_baselines: Dict[str, dict] = {}
        self._tiny_merge_reconciliation_required = False

        # Target-side virtual lots and the one in-flight L1 TP replacement.
        self.merged_exit_lots: Dict[str, TinyExitLot] = {}
        self._applied_tiny_merge_ids = set()
        self._applied_tiny_merge_order_ids: Dict[str, str] = {}
        self._pending_l1_merge: Optional[TinyMergeReceipt] = None
        self._pending_l1_merge_order_id: Optional[str] = None
        self._pending_l1_merge_cost_quote = Decimal("0")
        self._recovery_resume_pending_l1_merge = False
        self._paper_recovery_resume_status: Optional[RunnableStatus] = None
        self._paper_recovery_start_requested = False
        self._merged_exit_fill_ids = set()
        self._merged_exit_order_fees: Dict[str, Decimal] = {}
        self._tiny_merge_rejected = False
        self._tiny_merge_rejected_merge_id: Optional[str] = None
        self._tiny_merge_rejected_reason: Optional[str] = None

        self._total_executed_amount_backup: Decimal = Decimal("0")

        loss_exit_config = config.triple_barrier_config.loss_exit
        self._loss_exit = LossExitTracker(loss_exit_config) if loss_exit_config else None
        self._loss_exit_cancel_requested = False
        self._loss_exit_filled_amount = Decimal("0")
        self._loss_exit_fill_ids = set()
        self._loss_exit_fill_events: Dict[tuple, OrderFilledEvent] = {}
        self._loss_exit_orders: Dict[str, TrackedOrder] = {}
        self._loss_exit_terminal_order_ids = set()
        self._loss_exit_activated = False
        self._loss_exit_last_error = None
        self._loss_exit_order_reconciliation_required = False
        self._no_budget_tp_cancel_requested = False
        self._recovery_adopted = False

    @property
    def is_perpetual(self) -> bool:
        """
        Check if the exchange connector is perpetual.

        :return: True if the exchange connector is perpetual, False otherwise.
        """
        return self.is_perpetual_connector(self.config.connector_name)

    @property
    def is_trading(self):
        """
        Check if the position is trading.

        :return: True if the position is trading, False otherwise.
        """
        return self.status == RunnableStatus.RUNNING and self.open_filled_amount > Decimal("0")

    @property
    def open_filled_amount(self) -> Decimal:
        """
        Get the filled amount of the open order.

        :return: The filled amount of the open order if it exists, otherwise 0.
        """
        if self.config.tiny is not None and self._tiny_entry_finished:
            net_base = max(self._tiny_filled_amount - self._tiny_entry_fees_base, Decimal("0"))
            return self.connectors[self.config.connector_name].quantize_order_amount(
                trading_pair=self.config.trading_pair,
                amount=net_base)
        if self._open_order:
            if self._open_order.fee_asset == self.config.trading_pair.split("-")[0]:
                open_filled_amount = self._open_order.executed_amount_base - self._open_order.cum_fees_base
            else:
                open_filled_amount = self._open_order.executed_amount_base
            return self.connectors[self.config.connector_name].quantize_order_amount(
                trading_pair=self.config.trading_pair,
                amount=open_filled_amount)
        else:
            return Decimal("0")

    def _reconcile_loss_exit_fill_ledger(self):
        """Return deduplicated base and quote totals across every exit order."""
        filled_base = Decimal("0")
        filled_quote = Decimal("0")
        event_order_ids = {order_id for order_id, _ in self._loss_exit_fill_events}
        ledger_orders = dict(self._loss_exit_orders)
        if self._close_order is not None and self._close_order.order_id:
            ledger_orders.setdefault(self._close_order.order_id, self._close_order)
        for order_id, tracked in ledger_orders.items():
            order = tracked.order
            if order is None:
                continue
            order_fills = getattr(order, "order_fills", None)
            if isinstance(order_fills, dict) and order_fills:
                for fill in order_fills.values():
                    filled_base += fill.fill_base_amount
                    filled_quote += fill.fill_quote_amount
            elif order_id not in event_order_ids and tracked.executed_amount_base > 0:
                amount = tracked.executed_amount_base
                filled_base += amount
                quote = tracked.executed_amount_quote
                filled_quote += quote or amount * tracked.average_executed_price
        for (order_id, fill_id), event in self._loss_exit_fill_events.items():
            tracked = ledger_orders.get(order_id)
            order_fills = (getattr(tracked.order, "order_fills", None)
                           if tracked is not None and tracked.order is not None else None)
            if isinstance(order_fills, dict) and fill_id in order_fills:
                continue
            filled_base += event.amount
            filled_quote += event.amount * event.price
        self._loss_exit_filled_amount = max(self._loss_exit_filled_amount, filled_base)
        return self._loss_exit_filled_amount, filled_quote

    @property
    def _l1_exit_lot(self) -> Optional[TinyExitLot]:
        return next((lot for lot in self.merged_exit_lots.values() if lot.cycle_id is None), None)

    @property
    def amount_to_close(self) -> Decimal:
        """
        Get the amount to close the position.

        :return: The amount to close the position.
        """
        if self.merged_exit_lots:
            return sum((lot.remaining_amount for lot in self.merged_exit_lots.values()), Decimal("0"))
        if (self._loss_exit is not None
                and self._loss_exit.state in (LossExitState.ACTIVATING, LossExitState.ACTIVE)):
            filled_amount, _ = self._reconcile_loss_exit_fill_ledger()
            return max(self.open_filled_amount - filled_amount, Decimal("0"))
        if self.config.tiny is not None:
            filled_amount, _, _ = self._current_l1_exit_totals(
                fill_events=self._tiny_exit_fill_events
            )
            return max(self.open_filled_amount - filled_amount, Decimal("0"))
        return self.open_filled_amount - self.close_filled_amount

    @property
    def open_filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the open order in quote currency.

        :return: The filled amount of the open order in quote currency.
        """
        return self.open_filled_amount * self.entry_price

    @property
    def close_filled_amount(self) -> Decimal:
        """
        Get the filled amount of the close order.

        :return: The filled amount of the close order if it exists, otherwise 0.
        """
        if self.merged_exit_lots:
            lot = self._l1_exit_lot
            return lot.exited_amount if lot is not None else Decimal("0")
        if self._loss_exit_activated:
            filled_amount, _ = self._reconcile_loss_exit_fill_ledger()
            return filled_amount
        return self._close_order.executed_amount_base if self._close_order else Decimal("0")

    @property
    def close_filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the close order in quote currency.

        :return: The filled amount of the close order if it exists, otherwise 0.
        """
        if self.merged_exit_lots:
            lot = self._l1_exit_lot
            return lot.exit_quote if lot is not None else Decimal("0")
        if self._loss_exit_activated:
            _, filled_quote = self._reconcile_loss_exit_fill_ledger()
            return filled_quote
        return self.close_filled_amount * self.close_price

    @property
    def filled_amount(self) -> Decimal:
        """
        Get the filled amount of the position.

        :return: The filled amount of the position.
        """
        return self.open_filled_amount + self.close_filled_amount

    @property
    def filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the position in quote currency.

        :return: The filled amount of the position in quote currency.
        """
        return self.open_filled_amount_quote + self.close_filled_amount_quote if self.close_type != CloseType.POSITION_HOLD else Decimal("0")

    @property
    def is_expired(self) -> bool:
        """
        Check if the position is expired.

        :return: True if the position is expired, False otherwise.
        """
        return self.end_time and self.end_time <= self._strategy.current_timestamp

    @property
    def current_market_price(self) -> Decimal:
        """
        This method is responsible for getting the current market price to be used as a reference for control barriers.

        :return: The current market price.
        """
        price_type = PriceType.BestBid if self.config.side == TradeType.BUY else PriceType.BestAsk
        return self.get_price(self.config.connector_name, self.config.trading_pair, price_type=price_type)

    @property
    def entry_price(self) -> Decimal:
        """
        This method is responsible for getting the entry price. If the open order is done, it returns the average executed price.
        If the entry price is set in the configuration, it returns the entry price from the configuration.
        Otherwise, it returns the best ask price for buy orders and the best bid price for sell orders.

        :return: The entry price.
        """
        if self.config.tiny is not None and self._tiny_entry_finished and self._tiny_filled_amount > 0:
            return self._tiny_filled_quote / self._tiny_filled_amount
        if self._open_order and self._open_order.is_done:
            return self._open_order.average_executed_price
        elif self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER:
            if self.config.side == TradeType.BUY:
                best_bid = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.BestBid)
                return min(self.config.entry_price, best_bid)
            else:
                best_ask = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.BestAsk)
                return max(self.config.entry_price, best_ask)
        else:
            return self.config.entry_price

    @property
    def close_price(self) -> Decimal:
        """
        This method is responsible for getting the close price. If the close order is done, it returns the average executed price.
        Otherwise, it returns the current market price.

        :return: The close price.
        """
        if self._loss_exit_activated and self.status == RunnableStatus.RUNNING:
            return self.current_market_price
        if self._loss_exit_activated:
            close_amount = self.close_filled_amount
            if close_amount > 0:
                return self.close_filled_amount_quote / close_amount
        if self._close_order and self._close_order.is_done:
            return self._close_order.average_executed_price
        else:
            return self.current_market_price

    @property
    def close_order_side(self):
        return TradeType.BUY if self.config.side == TradeType.SELL else TradeType.SELL

    @property
    def close_position_action(self) -> PositionAction:
        """
        Position action used for the close orders (take profit / stop loss / time limit).

        In ONEWAY position mode the account holds a single netted position, so tagging the close as
        ``PositionAction.CLOSE`` — which Binance and Hyperliquid translate into a reduce-only order — is both
        unnecessary and harmful: opposite-side level executors net against the shared position and their
        genuine reducing / round-trip orders get rejected ("reduce-only would increase position" / "ReduceOnly
        Order is rejected.", issues #8269 and #8283). OKX and Gate.io already treat ONEWAY as a plain netting
        account; we mirror that here by sending the close as a normal order (``PositionAction.OPEN`` carries no
        reduce-only flag) so buys and sells net freely. HEDGE mode keeps ``PositionAction.CLOSE`` because long
        and short positions are tracked separately and the close must target the right side.
        """
        if self.is_perpetual:
            connector = self.connectors[self.config.connector_name]
            if connector.position_mode == PositionMode.ONEWAY:
                return PositionAction.OPEN
        return PositionAction.CLOSE

    @property
    def trade_pnl_pct(self) -> Decimal:
        """
        Calculate the trade pnl (Pure pnl without fees)

        :return: The trade pnl percentage.
        """
        if self.open_filled_amount != Decimal("0") and self.close_type not in [CloseType.FAILED, CloseType.POSITION_HOLD]:
            if self.config.side == TradeType.BUY:
                return (self.close_price - self.entry_price) / self.entry_price
            else:
                return (self.entry_price - self.close_price) / self.entry_price
        else:
            return Decimal("0")

    @property
    def trade_pnl_quote(self) -> Decimal:
        """
        Calculate the trade pnl in quote asset

        :return: The trade pnl in quote asset.
        """
        if self.merged_exit_lots:
            lot = self._l1_exit_lot
            if lot is None:
                return Decimal("0")
            original_amount = lot.remaining_amount + lot.exited_amount
            if original_amount <= 0:
                return Decimal("0")
            exited_cost = lot.entry_quote * lot.exited_amount / original_amount
            remaining_cost = lot.entry_quote - exited_cost
            remaining_exit_value = self.current_market_price * lot.remaining_amount
            if self.config.side == TradeType.BUY:
                return (lot.exit_quote - exited_cost) + (remaining_exit_value - remaining_cost)
            return (exited_cost - lot.exit_quote) + (remaining_cost - remaining_exit_value)
        return self.trade_pnl_pct * self.open_filled_amount * self.entry_price

    def get_net_pnl_quote(self) -> Decimal:
        """
        Calculate the net pnl in quote asset.

        :return: The net pnl in quote asset.
        """
        return self.trade_pnl_quote - self.cum_fees_quote

    def get_cum_fees_quote(self) -> Decimal:
        """
        Calculate the cumulative fees in quote asset.

        :return: The cumulative fees in quote asset.
        """
        if self.merged_exit_lots:
            lot = self._l1_exit_lot
            entry_fees = self._open_order.cum_fees_quote if self._open_order is not None else Decimal("0")
            return entry_fees + (lot.fees_quote if lot is not None else Decimal("0"))
        orders = [
            self._open_order,
            self._close_order,
            self._take_profit_limit_order,
            *self._loss_exit_orders.values(),
        ]
        unique_orders = {}
        for order in orders:
            if order is not None:
                unique_orders[order.order_id or id(order)] = order
        return sum(order.cum_fees_quote for order in unique_orders.values())

    def get_net_pnl_pct(self) -> Decimal:
        """
        Calculate the net pnl percentage.

        :return: The net pnl percentage.
        """
        return self.net_pnl_quote / self.open_filled_amount_quote if self.open_filled_amount_quote != Decimal("0") else Decimal("0")

    @property
    def end_time(self) -> Optional[float]:
        """
        Calculate the end time of the position based on the time limit

        :return: The end time of the position.
        """
        if not self.config.triple_barrier_config.time_limit:
            return None
        return self.config.timestamp + self.config.triple_barrier_config.time_limit

    @property
    def loss_exit_lock_held(self) -> bool:
        return (self._loss_exit_activated and not self.is_closed
                and self._loss_exit.state in (
                    LossExitState.ACTIVATING, LossExitState.ACTIVE
                ))

    def _update_loss_exit_state(self):
        if self._loss_exit is None or not self._open_order or not self._open_order.is_filled:
            return
        current_price = self.current_market_price
        if current_price is None or not current_price.is_finite() or current_price <= 0:
            return
        loss_pct = calculate_loss_pct(self.config.side, self.entry_price, current_price)
        self._loss_exit.observe(loss_pct, self._strategy.current_timestamp)

    def activate_loss_exit(self):
        if self._loss_exit is None or self._loss_exit.state != LossExitState.ELIGIBLE:
            raise ValueError("Loss exit can only be activated on an eligible executor")
        if self.status != RunnableStatus.RUNNING or not self.is_trading:
            raise ValueError("Loss exit requires a running executor with a filled open order")
        if not self._take_profit_limit_order or not self._take_profit_limit_order.is_open:
            raise ValueError("Loss exit requires the original take-profit order to still be open")
        self._update_loss_exit_state()
        if self._loss_exit.state != LossExitState.ELIGIBLE:
            raise ValueError("Loss exit is no longer eligible at the current market price")
        self._get_loss_exit_price()
        self._loss_exit.activate(self._strategy.current_timestamp)
        self._loss_exit_activated = True
        tp_order = self._take_profit_limit_order
        if tp_order and tp_order.order_id:
            self._loss_exit_orders[tp_order.order_id] = tp_order
            self._loss_exit_terminal_order_ids.discard(tp_order.order_id)
        if tp_order and tp_order.order:
            self._loss_exit_filled_amount = tp_order.executed_amount_base
            self._loss_exit_fill_ids = set(tp_order.order.order_fills.keys())
        self._loss_exit_cancel_requested = False

    def _get_loss_exit_price(self) -> Decimal:
        current_price = self.current_market_price
        if current_price is None or not current_price.is_finite() or current_price <= 0:
            raise ValueError("A finite positive market price is required for loss exit")
        price = calculate_loss_exit_price(
            self.config.side, current_price, self._loss_exit.config.offset_pct
        )
        if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
            price_type = PriceType.BestAsk if self.close_order_side == TradeType.SELL else PriceType.BestBid
            book_price = self.get_price(self.config.connector_name, self.config.trading_pair, price_type)
            if book_price is None or not book_price.is_finite() or book_price <= 0:
                raise ValueError("A finite positive order book price is required for loss exit")
            if self.close_order_side == TradeType.SELL:
                price = max(price, book_price)
            else:
                price = min(price, book_price)
        connector = self.connectors[self.config.connector_name]
        quantized_price = connector.quantize_order_price(self.config.trading_pair, price)
        if quantized_price is None or not quantized_price.is_finite() or quantized_price <= 0:
            raise ValueError("A finite positive quantized price is required for loss exit")
        return quantized_price

    def _note_loss_exit_pricing_failure(self, error: Exception) -> None:
        self._loss_exit.note_order_failure(self._strategy.current_timestamp)
        self._loss_exit_last_error = f"Loss exit pricing failed; retry after cooldown: {error}"

    def _place_loss_exit_order(self):
        if self.status != RunnableStatus.RUNNING or self._loss_exit_order_reconciliation_required:
            return
        connector = self.connectors[self.config.connector_name]
        try:
            amount = connector.quantize_order_amount(self.config.trading_pair, self.amount_to_close)
            price = self._get_loss_exit_price()
        except Exception as error:
            self._note_loss_exit_pricing_failure(error)
            return
        if amount <= 0:
            self._loss_exit_last_error = "Remaining amount is below exchange minimums"
            self.early_stop(keep_position=True)
            return
        notional = amount * price
        if amount < self.trading_rules.min_order_size or notional < self.trading_rules.min_notional_size:
            self._loss_exit_last_error = "Remaining amount is below exchange minimums"
            self.early_stop(keep_position=True)
            return
        try:
            self.place_take_profit_limit_order(amount=amount, price=price)
        except Exception as error:
            self._loss_exit_order_reconciliation_required = True
            self._loss_exit_last_error = (
                f"Order creation result is unknown; reconciliation required: {error}"
            )
            self.logger().error(self._loss_exit_last_error)
            return
        if self._take_profit_limit_order is None:
            return
        order_id = self._take_profit_limit_order.order_id
        self._loss_exit_orders[order_id] = self._take_profit_limit_order
        self._loss_exit_terminal_order_ids.discard(order_id)
        self._loss_exit.mark_order_placed(self._strategy.current_timestamp)
        self._loss_exit_cancel_requested = False

    def _control_loss_exit(self):
        state = self._loss_exit.state
        if state not in (LossExitState.ACTIVATING, LossExitState.ACTIVE):
            return
        tp_order = self._take_profit_limit_order
        if state == LossExitState.ACTIVE:
            if (tp_order is None or not tp_order.is_open
                    or not self._loss_exit.can_requote(self._strategy.current_timestamp)):
                return
            try:
                new_price = self._get_loss_exit_price()
            except Exception as error:
                self._note_loss_exit_pricing_failure(error)
                return
            if tp_order.price == new_price:
                return
            self._loss_exit.begin_requote()
            self.cancel_take_profit()
            self._loss_exit_cancel_requested = True
            return
        if tp_order is not None:
            if tp_order.is_open and not self._loss_exit_cancel_requested:
                try:
                    self._get_loss_exit_price()
                except Exception as error:
                    self._note_loss_exit_pricing_failure(error)
                    return
                self.cancel_take_profit()
                self._loss_exit_cancel_requested = True
            return
        if (not self._loss_exit_order_reconciliation_required
                and self._loss_exit.can_place(self._strategy.current_timestamp)):
            self._place_loss_exit_order()

    @property
    def take_profit_price(self):
        """
        This method is responsible for calculating the take profit price to place the take profit limit order.

        :return: The take profit price.
        """
        if (self._loss_exit is not None
                and self._loss_exit.state in (LossExitState.ACTIVATING, LossExitState.ACTIVE)):
            return self._get_loss_exit_price()
        if self.config.side == TradeType.BUY:
            take_profit_price = self.entry_price * (1 + self.config.triple_barrier_config.take_profit)
            if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
                take_profit_price = max(take_profit_price,
                                        self.get_price(self.config.connector_name, self.config.trading_pair,
                                                       PriceType.BestAsk))
        else:
            take_profit_price = self.entry_price * (1 - self.config.triple_barrier_config.take_profit)
            if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
                take_profit_price = min(take_profit_price,
                                        self.get_price(self.config.connector_name, self.config.trading_pair,
                                                       PriceType.BestBid))
        return take_profit_price

    async def control_task(self):
        """
        This method is responsible for controlling the task based on the status of the executor.

        :return: None
        """
        if self._is_paper_trade():
            controllers = getattr(self._strategy, "controllers", {})
            controller = controllers.get(self.config.controller_id)
            if (controller is not None
                    and getattr(controller, "recovery_state", "READY") not in ("READY", "DISABLED")):
                return
        if self.status == RunnableStatus.RUNNING:
            self.control_open_order()
            self.control_barriers()
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.control_shutdown_process()

    def all_orders_completed(self):
        """
        This method is responsible for checking if the open orders are completed.

        :return: True if the open orders are completed, False otherwise.
        """
        open_order_condition = not self._open_order or self._open_order.is_done
        take_profit_condition = not self._take_profit_limit_order or self._take_profit_limit_order.is_done
        close_order_condition = not self._close_order or self._close_order.is_done
        loss_exit_orders_condition = all(
            order_id in self._loss_exit_terminal_order_ids for order_id in self._loss_exit_orders
        )
        return (open_order_condition and take_profit_condition and close_order_condition
                and loss_exit_orders_condition)

    async def control_shutdown_process(self):
        """
        This method is responsible for controlling the shutdown process of the executor.

        :return: None
        """
        self.close_timestamp = self._strategy.current_timestamp
        if self.all_orders_completed():
            if self.close_type == CloseType.POSITION_HOLD:
                self._held_position_orders = self._collect_held_position_orders()
                if len(self._held_position_orders) == 0:
                    self.close_type = CloseType.EARLY_STOP
                self.stop()
            elif self.open_and_close_volume_match():
                self.stop()
            else:
                await self.control_close_order()
                self._current_retries += 1
        else:
            self.cancel_open_orders()
        await self._sleep(5.0)

    def open_and_close_volume_match(self):
        if self.open_filled_amount == Decimal("0"):
            return True
        else:
            return self._close_order and self._close_order.is_filled

    async def control_close_order(self):
        """
        This method is responsible for controlling the close order. If the close order is filled and the open orders are
        completed, it stops the executor. If the close order is not placed, it places the close order. If the close order
        is not filled, it waits for the close order to be filled and requests the order information to the connector.
        """
        if self._close_order:
            in_flight_order = self.get_in_flight_order(self.config.connector_name,
                                                       self._close_order.order_id) if not self._close_order.order else self._close_order.order
            if in_flight_order:
                self._close_order.order = in_flight_order
                connector = self.connectors[self.config.connector_name]
                await connector._update_orders_with_error_handler(
                    orders=[in_flight_order],
                    error_handler=connector._handle_update_error_for_lost_order)
                self.logger().info("Waiting for close order to be filled")
            else:
                self._failed_orders.append(self._close_order)
                self._close_order = None
        else:
            self.place_close_order_and_cancel_open_orders(close_type=self.close_type)

    def start(self):
        if (self._is_paper_trade() and self._paper_recovery_resume_status is not None
                and not self._paper_recovery_start_requested):
            self._paper_recovery_start_requested = True
            self._status = RunnableStatus.NOT_STARTED
        super().start()

    async def on_start(self):
        """
        This method is responsible for starting the executor and validating if the position is expired. The base method
        validates if there is enough balance to place the open order.

        :return: None
        """
        resume_status = None
        if self._is_paper_trade():
            resume_status = self._paper_recovery_resume_status
            self._paper_recovery_resume_status = None
        await super().on_start()
        if (resume_status is not None and self.status != RunnableStatus.TERMINATED
                and not self.terminated.is_set()):
            self._status = resume_status
        if self.is_expired:
            self.close_type = CloseType.EXPIRED
            self.stop()

    def _record_tiny_entry_fill(self, fill_id: str, amount: Decimal, amount_quote: Decimal,
                                fee_base: Decimal = Decimal("0")):
        if fill_id in self._tiny_fill_ids:
            return
        self._tiny_fill_ids.add(fill_id)
        self._tiny_filled_amount += amount
        self._tiny_filled_quote += amount_quote
        self._tiny_entry_fees_base += fee_base
        if (self._tiny_entry_finished and self._tiny_filled_amount > 0
                and self.status == RunnableStatus.SHUTTING_DOWN
                and self.close_type == CloseType.COMPLETED):
            self.close_type = None
            self.close_timestamp = None
            self._status = RunnableStatus.RUNNING

    def _reconcile_tiny_entry_fills(self):
        tracked = self._open_order
        if (self.config.tiny is None or self._tiny_entry_order_id is None
                or tracked is None or tracked.order_id != self._tiny_entry_order_id
                or tracked.order is None):
            return
        order_fills = getattr(tracked.order, "order_fills", None)
        if not isinstance(order_fills, dict):
            return
        base_asset = self.config.trading_pair.split("-")[0]
        for fill_id, fill in order_fills.items():
            fee_base = fill.fee.fee_amount_in_token(
                self.config.trading_pair, fill.fill_price, fill.fill_base_amount, base_asset
            )
            self._record_tiny_entry_fill(
                fill_id, fill.fill_base_amount, fill.fill_quote_amount, fee_base
            )

    def _finalize_tiny_entry_if_ready(self):
        if not self._tiny_entry_finished:
            return
        self._reconcile_tiny_entry_fills()
        if self._tiny_filled_amount > 0:
            return
        if self._tiny_entry_order_id is not None and not self._tiny_entry_terminal:
            tracked = self._open_order
            if (tracked is not None and tracked.order_id == self._tiny_entry_order_id
                    and tracked.order is not None and tracked.order.is_done):
                self._tiny_entry_terminal = True
            else:
                return
        self.close_type = CloseType.COMPLETED
        self._status = RunnableStatus.SHUTTING_DOWN

    def finish_tiny_entry(self, cycle_id: str) -> bool:
        if self.config.tiny is None or self.config.tiny.cycle_id != cycle_id:
            return False
        if self._tiny_entry_finished:
            return True
        self._tiny_entry_finished = True
        self._finalize_tiny_entry_if_ready()
        if self._open_order and self._open_order.order and self._open_order.order.is_open:
            self.cancel_open_order()
        return True

    def _record_tiny_exit_fill_event(self, event: OrderFilledEvent):
        tracked = self._take_profit_limit_order
        if (self.config.tiny is None or tracked is None
                or tracked.order_id != event.order_id):
            return
        fill_id = event.exchange_trade_id or f"{event.order_id}:{event.timestamp}:{event.amount}:{event.price}"
        self._tiny_exit_fill_events.setdefault((event.order_id, fill_id), event)

    def _publish_tiny_merge_receipt(self, tracked: TrackedOrder):
        if (not self._tiny_merge_pending or self._tiny_merge_reconciled
                or tracked.order_id != self._tiny_merge_order_id):
            return
        order = tracked.order
        checkpoint = set()
        # Keep the historical checkpoint for idempotency, but calculate the merge
        # remainder solely from the actual TP being cancelled.
        self._current_l1_exit_totals(
            fill_checkpoint=checkpoint,
            fill_events=self._tiny_exit_fill_events,
        )
        original_amount = (
            order.amount if order is not None else self._last_take_profit_order_amount
        )
        order_fills = getattr(order, "order_fills", None) if order is not None else None
        baseline = self._tiny_exit_aggregate_baselines.get(tracked.order_id)
        baseline_trade_ids = baseline["trade_ids"] if baseline is not None else set()
        if isinstance(order_fills, dict) and order_fills:
            filled_base = baseline["filled_base"] if baseline is not None else Decimal("0")
            filled_base += sum(
                (fill.fill_base_amount for fill_id, fill in order_fills.items()
                 if fill_id not in baseline_trade_ids),
                Decimal("0"),
            )
            current_fill_ids = set(order_fills) | baseline_trade_ids
        else:
            filled_base = (
                baseline["filled_base"] if baseline is not None else tracked.executed_amount_base
            )
            current_fill_ids = baseline_trade_ids
        for (order_id, fill_id), event in self._tiny_exit_fill_events.items():
            if order_id != tracked.order_id or fill_id in current_fill_ids:
                continue
            if baseline is None and not order_fills and tracked.executed_amount_base > 0:
                continue  # Aggregate-only connectors already include this event.
            filled_base += event.amount
        if order is not None and order.is_filled:
            missing = max(original_amount - filled_base, Decimal("0"))
            if missing > 0:
                checkpoint.add(f"{tracked.order_id}:terminal")
            filled_base = max(filled_base, original_amount)

        remaining = max(original_amount - filled_base, Decimal("0"))
        self._tiny_merge_remaining_amount = remaining
        net_entry_amount = self.open_filled_amount
        self._tiny_merge_cost_basis = (
            self._tiny_filled_quote * remaining / net_entry_amount
            if net_entry_amount > 0 else Decimal("0")
        )
        self._tiny_merge_fill_checkpoint = sorted(checkpoint)
        self._tiny_merge_ready = remaining > 0
        self._tiny_merge_completed = remaining == 0
        self._tiny_merge_reconciled = True

    def prepare_tiny_merge(self, cycle_id: str, merge_id: str) -> bool:
        if (self.config.tiny is None or self.config.tiny.cycle_id != cycle_id
                or not merge_id or self._tiny_merge_finalized or self._tiny_merge_completed):
            return False
        if self._tiny_merge_pending:
            return self._tiny_merge_id == merge_id
        tracked = self._take_profit_limit_order
        if tracked is None or not tracked.is_open or self._tiny_merge_reconciliation_required:
            return False
        self._tiny_merge_pending = True
        self._tiny_merge_id = merge_id
        self._tiny_merge_order_id = tracked.order_id
        self._tiny_merge_take_profit_price = tracked.price
        self._tiny_merge_ready = False
        self._tiny_merge_restored = False
        self._tiny_merge_reconciled = False
        self._tiny_merge_remaining_amount = Decimal("0")
        self._tiny_merge_cost_basis = Decimal("0")
        self._tiny_merge_fill_checkpoint = []
        try:
            self.cancel_take_profit()
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Tiny TP cancellation result is unknown; reconciliation required: {error}")
            return False
        return True

    def has_acknowledged_tiny_merge(self, merge_id: str) -> bool:
        order_id = self._applied_tiny_merge_order_ids.get(merge_id)
        tracked = self._take_profit_limit_order
        return bool(
            merge_id in self._applied_tiny_merge_ids
            and order_id
            and tracked is not None
            and tracked.order_id == order_id
            and tracked.is_open
        )

    def finalize_tiny_merge(self, cycle_id: str, merge_id: str,
                            target: Optional["PositionExecutor"] = None) -> bool:
        if self.config.tiny is None or self.config.tiny.cycle_id != cycle_id or self._tiny_merge_id != merge_id:
            return False
        if self._tiny_merge_finalized:
            return True
        source_lot = (target.merged_exit_lots.get(self.config.id)
                      if target is not None and target.config.id == self.config.tiny.parent_l1_executor_id
                      else None)
        if (not self._tiny_merge_pending or not self._tiny_merge_ready
                or self._tiny_merge_reconciliation_required
                or target is None or source_lot is None or source_lot.cycle_id != cycle_id
                or not target.has_acknowledged_tiny_merge(merge_id)):
            return False
        self._tiny_merge_finalized = True
        self._tiny_merge_pending = False
        self._tiny_merge_ready = False
        self.close_type = CloseType.COMPLETED
        self.close_timestamp = self._strategy.current_timestamp
        self.stop()
        return True

    def restore_tiny_exit(self, cycle_id: str) -> bool:
        if (self.config.tiny is None or self.config.tiny.cycle_id != cycle_id
                or not self._tiny_merge_pending or not self._tiny_merge_ready
                or self._tiny_merge_finalized or self._tiny_merge_reconciliation_required
                or self._tiny_merge_remaining_amount <= 0
                or self._tiny_merge_take_profit_price is None
                or self._take_profit_limit_order is not None):
            return False
        try:
            self.place_take_profit_limit_order(
                amount=self._tiny_merge_remaining_amount,
                price=self._tiny_merge_take_profit_price,
            )
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Tiny TP restoration result is unknown; reconciliation required: {error}")
            return False
        if self._take_profit_limit_order is None:
            return False
        self._tiny_merge_pending = False
        self._tiny_merge_ready = False
        self._tiny_merge_restored = True
        return True

    def _current_exit_orders(self):
        orders = {}
        candidates = [
            self._take_profit_limit_order,
            self._close_order,
            *self._loss_exit_orders.values(),
            *self._failed_orders,
        ]
        for tracked in candidates:
            if tracked is None or tracked.order is None:
                continue
            # _failed_orders also contains entry orders; only actual exits belong here.
            if tracked.order.trade_type != self.close_order_side:
                continue
            orders.setdefault(tracked.order_id or id(tracked), tracked)
        return orders

    def _current_l1_exit_totals(self, fill_checkpoint=None, fill_events=None):
        filled_base = Decimal("0")
        filled_quote = Decimal("0")
        fees_quote = Decimal("0")
        checkpoint = fill_checkpoint if fill_checkpoint is not None else set()
        quote_asset = self.config.trading_pair.split("-")[1]
        orders = self._current_exit_orders()
        for tracked in orders.values():
            order = tracked.order
            baseline = self._tiny_exit_aggregate_baselines.get(tracked.order_id)
            baseline_trade_ids = set()
            if baseline is not None:
                filled_base += baseline["filled_base"]
                filled_quote += baseline["filled_quote"]
                fees_quote += baseline["fees_quote"]
                baseline_trade_ids = baseline["trade_ids"]
                checkpoint.update(baseline_trade_ids)
            order_fills = getattr(order, "order_fills", None)
            if isinstance(order_fills, dict) and order_fills:
                for fill_id, fill in order_fills.items():
                    if fill_id in checkpoint:
                        continue
                    checkpoint.add(fill_id)
                    filled_base += fill.fill_base_amount
                    filled_quote += fill.fill_quote_amount
                    fees_quote += fill.fee.fee_amount_in_token(
                        self.config.trading_pair, fill.fill_price, fill.fill_base_amount, quote_asset
                    )
            else:
                amount = tracked.executed_amount_base
                quote = tracked.executed_amount_quote
                if amount > 0 and quote == 0:
                    price = tracked.average_executed_price or tracked.price or self.config.entry_price
                    quote = amount * price
                if baseline is None:
                    filled_base += amount
                    filled_quote += quote
                    fees_quote += tracked.cum_fees_quote
                else:
                    new_aggregate_events = [
                        (fill_id, event) for (order_id, fill_id), event in (fill_events or {}).items()
                        if order_id == tracked.order_id and fill_id not in baseline_trade_ids
                    ]
                    event_fees = sum(
                        (event.trade_fee.fee_amount_in_token(
                            self.config.trading_pair, event.price, event.amount, quote_asset
                        ) for _, event in new_aggregate_events),
                        Decimal("0"),
                    )
                    current_fees = max(
                        tracked.cum_fees_quote,
                        baseline["fees_quote"] + event_fees,
                    )
                    base_delta = max(amount - baseline["filled_base"], Decimal("0"))
                    quote_delta = max(quote - baseline["filled_quote"], Decimal("0"))
                    fee_delta = max(current_fees - baseline["fees_quote"], Decimal("0"))
                    filled_base += base_delta
                    filled_quote += quote_delta
                    fees_quote += fee_delta
                    baseline["filled_base"] += base_delta
                    baseline["filled_quote"] += quote_delta
                    baseline["fees_quote"] += fee_delta
                    new_trade_ids = {fill_id for fill_id, _ in new_aggregate_events}
                    baseline_trade_ids.update(new_trade_ids)
                    checkpoint.update(new_trade_ids)
        for (order_id, fill_id), event in (fill_events or {}).items():
            if fill_id in checkpoint:
                continue
            tracked = orders.get(order_id)
            order_fills = getattr(tracked.order, "order_fills", None) if tracked is not None else None
            if (tracked is not None and not order_fills
                    and tracked.executed_amount_base > 0):
                # Aggregate-only connectors already include this event in the totals above.
                checkpoint.add(fill_id)
                continue
            checkpoint.add(fill_id)
            filled_base += event.amount
            filled_quote += event.amount * event.price
            fees_quote += event.trade_fee.fee_amount_in_token(
                self.config.trading_pair, event.price, event.amount, quote_asset
            )
        return filled_base, filled_quote, fees_quote

    def reject_tiny_merge(self, merge_id: str, reason: str):
        self._tiny_merge_rejected = True
        self._tiny_merge_rejected_merge_id = merge_id
        self._tiny_merge_rejected_reason = reason[:200]

    def merge_tiny_position(self, merge_id: str, cycle_id: str, source_executor_id: str,
                            remaining_amount: Decimal, cost_quote: Decimal) -> bool:
        # This guard must stay first: duplicate actions cannot even inspect or cancel the TP.
        if merge_id in self._applied_tiny_merge_ids:
            return False
        if self._pending_l1_merge is not None:
            return False
        if (self.config.tiny is not None or not merge_id or not cycle_id or not source_executor_id
                or source_executor_id in self.merged_exit_lots
                or not remaining_amount.is_finite() or remaining_amount <= 0
                or not cost_quote.is_finite() or cost_quote < 0
                or self._tiny_merge_reconciliation_required or self._loss_exit_activated
                or self.close_type == CloseType.TAKE_PROFIT):
            return False
        tracked = self._take_profit_limit_order
        if (tracked is None
                or (tracked.order is not None and not tracked.is_open)
                or (tracked.order is None and self._last_take_profit_order_amount <= 0)):
            return False

        if not self.merged_exit_lots:
            filled_base, filled_quote, fees_quote = self._current_l1_exit_totals()
            entry_amount = self.open_filled_amount
            if entry_amount > 0:
                l1_remaining = max(entry_amount - filled_base, Decimal("0"))
                l1_entry_quote = self.open_filled_amount_quote
            else:
                tp_amount = (tracked.order.amount if tracked.order is not None
                             else self._last_take_profit_order_amount)
                l1_remaining = max(tp_amount - filled_base, Decimal("0"))
                l1_entry_quote = self.config.entry_price * (l1_remaining + filled_base)
            if l1_remaining <= 0:
                return False
            self.merged_exit_lots[self.config.id] = TinyExitLot(
                lot_id=self.config.id,
                cycle_id=None,
                entry_quote=l1_entry_quote,
                remaining_amount=l1_remaining,
                side=self.config.side,
                exited_amount=filled_base,
                exit_quote=filled_quote,
                fees_quote=fees_quote,
            )
            order_fills = getattr(tracked.order, "order_fills", None)
            if isinstance(order_fills, dict):
                self._merged_exit_fill_ids.update(
                    (tracked.order_id, fill_id) for fill_id in order_fills
                )
            for order_id, historical in self._current_exit_orders().items():
                self._merged_exit_order_fees[order_id] = historical.cum_fees_quote
        if self.amount_to_close <= 0:
            return False

        self._pending_l1_merge = TinyMergeReceipt(
            merge_id=merge_id,
            cycle_id=cycle_id,
            source_executor_id=source_executor_id,
            amount=remaining_amount,
            price=(tracked.price if tracked.price is not None else self._last_take_profit_order_price),
        )
        self._pending_l1_merge_order_id = tracked.order_id
        self._pending_l1_merge_cost_quote = cost_quote
        try:
            self.cancel_take_profit()
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"L1 TP merge cancellation result is unknown; reconciliation required: {error}")
            return False
        return True

    def _place_pending_l1_merge(self):
        receipt = self._pending_l1_merge
        if receipt is None or self._tiny_merge_reconciliation_required:
            return
        self.merged_exit_lots[receipt.source_executor_id] = TinyExitLot(
            lot_id=receipt.source_executor_id,
            cycle_id=receipt.cycle_id,
            entry_quote=self._pending_l1_merge_cost_quote,
            remaining_amount=receipt.amount,
            side=self.config.side,
        )
        try:
            self.place_take_profit_limit_order(amount=self.amount_to_close, price=receipt.price)
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Merged L1 TP creation result is unknown; reconciliation required: {error}")
            return
        if self._take_profit_limit_order is None:
            self._tiny_merge_reconciliation_required = True
            return
        self._applied_tiny_merge_ids.add(receipt.merge_id)
        self._applied_tiny_merge_order_ids[receipt.merge_id] = self._take_profit_limit_order.order_id
        self._pending_l1_merge = None
        self._pending_l1_merge_order_id = None

    def _resume_recovered_l1_merge(self) -> bool:
        """Submit a deferred replacement only through the post-READY recovery gate."""
        if not self._recovery_resume_pending_l1_merge:
            return False
        receipt = self._pending_l1_merge
        if receipt is None:
            raise RuntimeError("Recovered Tiny merge intent has no pending receipt")
        if receipt.merge_id in self._applied_tiny_merge_ids:
            self._recovery_resume_pending_l1_merge = False
            return False
        if self._take_profit_limit_order is not None:
            raise RuntimeError("Recovered Tiny merge conflicts with an existing parent TP")
        self._place_pending_l1_merge()
        if self._tiny_merge_reconciliation_required or self._pending_l1_merge is not None:
            raise RuntimeError("Unable to resume recovered parent TP replacement")
        self._recovery_resume_pending_l1_merge = False
        return True

    def _allocate_merged_exit_fill(self, order_id: str, fill_id: str, amount: Decimal,
                                   quote: Decimal, fees: Decimal):
        if not self.merged_exit_lots or amount <= 0:
            return
        fill_key = (order_id, fill_id)
        if fill_key in self._merged_exit_fill_ids:
            return
        try:
            allocate_exit_fill(self.merged_exit_lots, amount, quote, fees)
        except ValueError as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Merged exit fill reconciliation required: {error}")
            return
        self._merged_exit_fill_ids.add(fill_key)
        self._merged_exit_order_fees[order_id] = self._merged_exit_order_fees.get(order_id, Decimal("0")) + fees

    def _record_merged_exit_fill_event(self, event: OrderFilledEvent):
        tracked = self._take_profit_limit_order
        if tracked is None or tracked.order_id != event.order_id:
            tracked = self._close_order
        if tracked is None or tracked.order_id != event.order_id:
            return
        fill_id = event.exchange_trade_id or f"{event.order_id}:{event.timestamp}:{event.amount}:{event.price}"
        quote_asset = self.config.trading_pair.split("-")[1]
        fees = event.trade_fee.fee_amount_in_token(
            self.config.trading_pair, event.price, event.amount, quote_asset
        )
        self._allocate_merged_exit_fill(
            event.order_id, fill_id, event.amount, event.amount * event.price, fees
        )

    def _reconcile_merged_exit_order(self, tracked: TrackedOrder):
        if not self.merged_exit_lots or tracked is None:
            return
        order = tracked.order
        order_fills = getattr(order, "order_fills", None) if order is not None else None
        if isinstance(order_fills, dict):
            quote_asset = self.config.trading_pair.split("-")[1]
            for fill_id, fill in order_fills.items():
                fees = fill.fee.fee_amount_in_token(
                    self.config.trading_pair, fill.fill_price, fill.fill_base_amount, quote_asset
                )
                self._allocate_merged_exit_fill(
                    tracked.order_id, fill_id, fill.fill_base_amount, fill.fill_quote_amount, fees
                )
        remaining = self.amount_to_close
        if order is not None and order.is_filled and remaining > 0:
            price = order.average_executed_price or tracked.price
            allocated_fees = self._merged_exit_order_fees.get(tracked.order_id, Decimal("0"))
            fees = max(tracked.cum_fees_quote - allocated_fees, Decimal("0"))
            self._allocate_merged_exit_fill(
                tracked.order_id, f"{tracked.order_id}:terminal", remaining, remaining * price, fees
            )

    def control_open_order(self):
        """
        This method is responsible for controlling the open order. It checks if the open order is not placed and if the
        close price is within the activation bounds to place the open order.

        :return: None
        """
        if self._tiny_entry_finished:
            return
        if not self._open_order:
            if self._is_within_activation_bounds(self.config.entry_price, self.config.side,
                                                 self.config.triple_barrier_config.open_order_type):
                self.place_open_order()
        else:
            if self._open_order.order and not self._open_order.is_filled and \
                    not self._is_within_activation_bounds(self.config.entry_price, self.config.side,
                                                          self.config.triple_barrier_config.open_order_type):
                self.cancel_open_order()

    def _is_within_activation_bounds(self, order_price: Decimal, side: TradeType, order_type: OrderType) -> bool:
        """
        This method is responsible for checking if the close price is within the activation bounds to place the open
        order. If the activation bounds are not set, it returns True. This makes the executor more capital efficient.

        :param close_price: The close price to be checked.
        :return: True if the close price is within the activation bounds, False otherwise.
        """
        activation_bounds = self.config.activation_bounds
        mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        if activation_bounds:
            if order_type.is_limit_type():
                if side == TradeType.BUY:
                    return order_price >= mid_price * (1 - activation_bounds[0])
                else:
                    return order_price <= mid_price * (1 + activation_bounds[0])
            else:
                if side == TradeType.BUY:
                    min_price_to_buy = order_price * (1 - activation_bounds[0])
                    max_price_to_buy = order_price * (1 + activation_bounds[1])
                    return min_price_to_buy <= mid_price <= max_price_to_buy
                else:
                    min_price_to_sell = order_price * (1 - activation_bounds[1])
                    max_price_to_sell = order_price * (1 + activation_bounds[0])
                    return min_price_to_sell <= mid_price <= max_price_to_sell
        else:
            return True

    def _order_creation_allowed(self, amount, price, allow_during_no_budget=False, side=None):
        now = self._strategy.current_timestamp
        if not allow_during_no_budget and OrderBudgetGuard.is_paused(self.config.controller_id, now, side=side):
            return False
        allowed, reason = OrderBudgetGuard.check_minimum(
            self.config.controller_id, amount, price, self.config.min_order_amount_quote
        )
        if not allowed:
            if self._loss_exit is not None:
                self._loss_exit_last_error = reason
            if OrderBudgetGuard.should_log(self.config.controller_id, reason, now):
                self.logger().warning(reason)
        return allowed

    def place_open_order(self):
        """
        This method is responsible for placing the open order.

        :return: None
        """
        if not self._order_creation_allowed(self.config.amount, self.entry_price, side=self.config.side):
            return
        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_type=self.config.triple_barrier_config.open_order_type,
            amount=self.config.amount,
            price=self.entry_price,
            side=self.config.side,
            position_action=PositionAction.OPEN,
        )
        self._open_order = TrackedOrder(order_id=order_id)
        if self.config.tiny is not None:
            self._tiny_entry_order_id = order_id
            self._tiny_entry_terminal = False
        self.logger().debug(f"Executor ID: {self.config.id} - Placing open order {order_id}")

    def control_barriers(self):
        """
        This method is responsible for controlling the barriers. It controls the stop loss, take profit, time limit and
        trailing stop.

        :return: None
        """
        if self.config.tiny is not None and self._tiny_entry_finished:
            if self._tiny_merge_pending or self._tiny_merge_finalized:
                return
            if (self._tiny_filled_amount > 0
                    and self.config.triple_barrier_config.take_profit_order_type.is_limit_type()
                    and self.open_filled_amount >= self.trading_rules.min_order_size
                    and self.open_filled_amount_quote >= self.trading_rules.min_notional_size):
                self.control_take_profit()
            return
        if self._open_order and self._open_order.is_filled and self.open_filled_amount >= self.trading_rules.min_order_size \
                and self.open_filled_amount_quote >= self.trading_rules.min_notional_size:
            self.control_stop_loss()
            if self.status != RunnableStatus.RUNNING:
                return
            self.control_trailing_stop()
            if self.status != RunnableStatus.RUNNING:
                return
            self.control_take_profit()
            if self.status != RunnableStatus.RUNNING:
                return
        self.control_time_limit()

    def place_close_order_and_cancel_open_orders(self, close_type: CloseType, price: Decimal = Decimal("NaN")):
        """
        This method is responsible for placing the close order and canceling the open orders. If the difference between
        the open filled amount and the close filled amount is greater than the minimum order size, it places the close
        order. It also cancels the open orders.

        :param close_type: The type of the close order.
        :param price: The price to be used in the close order.
        :return: None
        """
        self.cancel_open_orders()
        if self.amount_to_close >= self.trading_rules.min_order_size and close_type != CloseType.POSITION_HOLD:
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=OrderType.MARKET,
                amount=self.amount_to_close,
                price=price,
                side=self.close_order_side,
                position_action=self.close_position_action,
            )
            self._close_order = TrackedOrder(order_id=order_id)
            self.logger().debug(f"Executor ID: {self.config.id} - Placing close order {order_id} --> Filled amount: {self.open_filled_amount}")
        self.close_type = close_type
        self.close_timestamp = self._strategy.current_timestamp
        self._status = RunnableStatus.SHUTTING_DOWN

    def _cancel_open_loss_exit_orders(self):
        for order_id, order in self._loss_exit_orders.items():
            if (order_id not in self._loss_exit_terminal_order_ids
                    and (order.is_open or order.order is None)):
                self._strategy.cancel(
                    connector_name=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    order_id=order_id,
                )

    def cancel_open_orders(self):
        """
        This method is responsible for canceling the open orders.

        :return: None
        """
        if self._open_order and self._open_order.order and self._open_order.order.is_open:
            self.cancel_open_order()
        if (self._take_profit_limit_order and self._take_profit_limit_order.order
                and self._take_profit_limit_order.order.is_open
                and self._take_profit_limit_order.order_id not in self._loss_exit_orders):
            self.cancel_take_profit()
        self._cancel_open_loss_exit_orders()

    def control_stop_loss(self):
        """
        This method is responsible for controlling the stop loss. If the net pnl percentage is less than the stop loss
        percentage, it places the close order and cancels the open orders.

        :return: None
        """
        if self.config.triple_barrier_config.stop_loss:
            if self.net_pnl_pct <= -self.config.triple_barrier_config.stop_loss:
                self.place_close_order_and_cancel_open_orders(close_type=CloseType.STOP_LOSS)

    def _tiny_tp_renewal_targets(self):
        connector = self.connectors[self.config.connector_name]
        filled_base, _, _ = self._current_l1_exit_totals(
            fill_events=self._tiny_exit_fill_events
        )
        target_amount = connector.quantize_order_amount(
            trading_pair=self.config.trading_pair,
            amount=max(self.open_filled_amount - filled_base, Decimal("0")),
        )
        target_price = connector.quantize_order_price(
            trading_pair=self.config.trading_pair, price=self.take_profit_price
        )
        return target_amount, target_price

    def _request_tiny_tp_renewal(self, amount: Decimal, price: Decimal):
        tracked = self._take_profit_limit_order
        if tracked is None or not tracked.is_open:
            return
        self._tiny_tp_renewal_order_id = tracked.order_id
        self._tiny_tp_renewal_amount = amount
        self._tiny_tp_renewal_price = price
        try:
            self.cancel_take_profit()
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Tiny TP renewal cancellation result is unknown: {error}")

    def _clear_tiny_tp_renewal(self, order_id: Optional[str] = None):
        if order_id is not None and self._tiny_tp_renewal_order_id != order_id:
            return
        self._tiny_tp_renewal_order_id = None
        self._tiny_tp_renewal_amount = None
        self._tiny_tp_renewal_price = None

    def _place_tiny_tp_renewal_after_cancel(self, order_id: str):
        if self._tiny_tp_renewal_order_id != order_id:
            return
        try:
            # Recompute after the terminal event so fills and late entry fills are included.
            amount, price = self._tiny_tp_renewal_targets()
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Tiny TP renewal reconciliation failed: {error}")
            return
        self._clear_tiny_tp_renewal(order_id)
        if amount <= 0:
            return
        try:
            self.place_take_profit_limit_order(amount=amount, price=price)
        except Exception as error:
            self._tiny_merge_reconciliation_required = True
            self.logger().error(f"Tiny TP renewal creation result is unknown: {error}")

    def control_take_profit(self):
        """
        This method is responsible for controlling the take profit. If the net pnl percentage is greater than the take
        profit percentage, it places the close order and cancels the open orders. If the take profit order type is limit,
        it places the take profit limit order. If the amount of the take profit order is different than the total amount
        executed in the open order, it renews the take profit order (can happen with partial fills).

        :return: None
        """
        if self._pending_l1_merge is not None or self._tiny_merge_reconciliation_required:
            return
        if self._tiny_tp_renewal_order_id is not None:
            tracked = self._take_profit_limit_order
            if (tracked is not None and tracked.order_id == self._tiny_tp_renewal_order_id
                    and tracked.is_open and not tracked.is_filled):
                self._tiny_tp_renewal_amount, self._tiny_tp_renewal_price = (
                    self._tiny_tp_renewal_targets()
                )
            return
        if self._loss_exit is not None:
            self._update_loss_exit_state()
            if self._loss_exit.state in (LossExitState.ACTIVATING, LossExitState.ACTIVE):
                self._control_loss_exit()
                return
        if self.config.triple_barrier_config.take_profit:
            if self.config.triple_barrier_config.take_profit_order_type.is_limit_type():
                is_within_activation_bounds = self._is_within_activation_bounds(
                    self.take_profit_price, self.close_order_side,
                    self.config.triple_barrier_config.take_profit_order_type)
                if not self._take_profit_limit_order:
                    if is_within_activation_bounds:
                        self.place_take_profit_limit_order()
                else:
                    if self._take_profit_limit_order.is_open and not self._take_profit_limit_order.is_filled:
                        if self.config.tiny is not None and self._tiny_entry_finished:
                            target_amount, target_price = self._tiny_tp_renewal_targets()
                            order = self._take_profit_limit_order.order
                            if order.amount != target_amount or order.price != target_price:
                                self._request_tiny_tp_renewal(target_amount, target_price)
                        elif not is_within_activation_bounds:
                            self.cancel_take_profit()
            elif self.net_pnl_pct >= self.config.triple_barrier_config.take_profit:
                self.place_close_order_and_cancel_open_orders(close_type=CloseType.TAKE_PROFIT)

    def control_time_limit(self):
        """
        This method is responsible for controlling the time limit. If the position is expired, it places the close order
        and cancels the open orders.

        :return: None
        """
        if self.is_expired:
            self.place_close_order_and_cancel_open_orders(close_type=CloseType.TIME_LIMIT)

    def place_take_profit_limit_order(self, amount: Optional[Decimal] = None,
                                      price: Optional[Decimal] = None):
        """
        This method is responsible for placing the take profit limit order.

        :return: None
        """
        order_amount = self.amount_to_close if amount is None else amount
        order_price = self.take_profit_price if price is None else price
        is_loss_exit_order = (self._loss_exit is not None
                              and self._loss_exit.state in (LossExitState.ACTIVATING, LossExitState.ACTIVE)
                              and self._loss_exit_activated)
        if not self._order_creation_allowed(
                order_amount, order_price, allow_during_no_budget=is_loss_exit_order,
                side=self.close_order_side):
            return
        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            amount=order_amount,
            price=order_price,
            order_type=self.config.triple_barrier_config.take_profit_order_type,
            position_action=self.close_position_action,
            side=self.close_order_side,
        )
        self._take_profit_limit_order = TrackedOrder(order_id=order_id)
        self._last_take_profit_order_amount = order_amount
        self._last_take_profit_order_price = order_price
        self.logger().debug(f"Executor ID: {self.config.id} - Placing take profit order {order_id}")

    def renew_take_profit_order(self):
        """
        This method is responsible for renewing the take profit order.

        :return: None
        """
        self.cancel_take_profit()
        self.place_take_profit_limit_order()
        self.logger().debug("Renewing take profit order")

    def cancel_take_profit(self):
        """
        This method is responsible for canceling the take profit order.

        :return: None
        """
        self._strategy.cancel(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_id=self._take_profit_limit_order.order_id
        )
        self.logger().debug("Removing take profit")

    def cancel_take_profit_for_no_budget(self) -> bool:
        if (self.status != RunnableStatus.RUNNING
                or self._take_profit_limit_order is None
                or not self._take_profit_limit_order.is_open):
            return False
        order_id = self._take_profit_limit_order.order_id
        self.cancel_take_profit()
        self._no_budget_tp_cancel_requested = True
        self.early_stop(keep_position=True)
        self.logger().info(
            f"Cancelled distant TP {order_id} to release budget; no replacement order was placed."
        )
        return True

    def cancel_open_order(self):
        """
        This method is responsible for canceling the open order.

        :return: None
        """
        self._strategy.cancel(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_id=self._open_order.order_id
        )
        self.logger().debug("Removing open order")

    def early_stop(self, keep_position: bool = False):
        """
        This method allows strategy to stop the executor early.

        :return: None
        """
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP
        self._status = RunnableStatus.SHUTTING_DOWN

    def stop(self):
        if self._loss_exit is not None and self._loss_exit.state != LossExitState.COMPLETED:
            self._loss_exit.terminate(completed=False)
        self._loss_exit_cancel_requested = False
        super().stop()

    def _collect_held_position_orders(self) -> List[Dict]:
        """Collect entry and all historical exit fills, deduplicated by client order ID."""
        held = list(self._held_position_orders)
        seen = {order.get("client_order_id") for order in held}
        tracked_orders = [
            self._open_order,
            self._close_order,
            self._take_profit_limit_order,
            *self._loss_exit_orders.values(),
        ]
        for tracked in tracked_orders:
            if (tracked is not None and tracked.order is not None
                    and (tracked.is_filled or tracked.executed_amount_base > 0)
                    and tracked.order.client_order_id not in seen):
                seen.add(tracked.order.client_order_id)
                held.append(tracked.order.to_json())
        orders_by_id = {order.get("client_order_id"): order for order in held}
        for (order_id, fill_id), event in self._loss_exit_fill_events.items():
            synthetic_id = f"{order_id}:{fill_id}"
            snapshot = orders_by_id.get(order_id)
            snapshot_fills = snapshot.get("order_fills", {}) if snapshot else {}
            if synthetic_id in seen or fill_id in snapshot_fills:
                continue
            if snapshot is not None and not snapshot_fills:
                continue
            quote_asset = event.trading_pair.split("-")[1]
            fee_quote = event.trade_fee.fee_amount_in_token(
                event.trading_pair, event.price, event.amount, quote_asset
            )
            held.append({
                "client_order_id": synthetic_id,
                "exchange_order_id": None,
                "trading_pair": event.trading_pair,
                "order_type": event.order_type.name,
                "trade_type": event.trade_type.name,
                "price": str(event.price),
                "amount": str(event.amount),
                "executed_amount_base": str(event.amount),
                "executed_amount_quote": str(event.amount * event.price),
                "order_fills": {},
                "cumulative_fee_paid_quote": fee_quote,
                "position": self.close_position_action.value,
            })
            seen.add(synthetic_id)
            orders_by_id[synthetic_id] = held[-1]
        # Merged L1 exit orders already contain both L1 and Tiny exit fills. Add only
        # each transferred Tiny entry so POSITION_HOLD rebuilds the same total exposure.
        for lot in self.merged_exit_lots.values():
            if lot.cycle_id is None:
                continue
            transferred_amount = lot.remaining_amount + lot.exited_amount
            synthetic_id = f"tiny-merge-entry:{lot.cycle_id}:{lot.lot_id}"
            if transferred_amount <= 0 or synthetic_id in seen:
                continue
            held.append({
                "client_order_id": synthetic_id,
                "exchange_order_id": None,
                "trading_pair": self.config.trading_pair,
                "order_type": OrderType.LIMIT.name,
                "trade_type": lot.side.name,
                "price": str(lot.entry_quote / transferred_amount),
                "amount": str(transferred_amount),
                "executed_amount_base": str(transferred_amount),
                "executed_amount_quote": str(lot.entry_quote),
                "order_fills": {},
                "cumulative_fee_paid_quote": Decimal("0"),
                "position": PositionAction.OPEN.value,
            })
            seen.add(synthetic_id)
        return held

    def _is_paper_trade(self) -> bool:
        return self.config.connector_name.endswith("_paper_trade")

    def _update_paper_trade_order_state(self, event, new_state: OrderState):
        order = self._paper_trade_orders.get(event.order_id)
        if order is not None:
            order.update_with_order_update(OrderUpdate(
                trading_pair=order.trading_pair,
                update_timestamp=event.timestamp,
                new_state=new_state,
                client_order_id=event.order_id,
                exchange_order_id=getattr(event, "exchange_order_id", None) or order.exchange_order_id,
            ))

    def update_tracked_orders_with_order_id(self, order_id: str):
        """
        This method is responsible for updating the tracked orders with the information from the InFlightOrder, using
        the order_id as a reference.

        :param order_id: The order_id to be used as a reference.
        :return: None
        """
        in_flight_order = (self._paper_trade_orders.get(order_id) if self._is_paper_trade()
                           else self.get_in_flight_order(self.config.connector_name, order_id))
        if self._open_order and self._open_order.order_id == order_id:
            self._open_order.order = in_flight_order
        elif self._close_order and self._close_order.order_id == order_id:
            self._close_order.order = in_flight_order
        elif self._take_profit_limit_order and self._take_profit_limit_order.order_id == order_id:
            self._take_profit_limit_order.order = in_flight_order
        elif order_id in self._loss_exit_orders:
            self._loss_exit_orders[order_id].order = in_flight_order

    def process_order_created_event(self, _, market, event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        """
        This method is responsible for processing the order created event. Here we will update the TrackedOrder with the
        order_id.
        """
        if self._is_paper_trade() and event.order_id not in self._paper_trade_orders:
            trade_type = TradeType.BUY if isinstance(event, BuyOrderCreatedEvent) else TradeType.SELL
            self._paper_trade_orders[event.order_id] = InFlightOrder(
                client_order_id=event.order_id,
                trading_pair=event.trading_pair,
                order_type=event.type,
                trade_type=trade_type,
                amount=event.amount,
                creation_timestamp=event.creation_timestamp,
                price=event.price,
                exchange_order_id=event.exchange_order_id,
                initial_state=OrderState.OPEN,
                leverage=event.leverage or 1,
                position=PositionAction(event.position or PositionAction.NIL.value),
            )
        self.update_tracked_orders_with_order_id(event.order_id)

    def process_order_filled_event(self, _, market, event: OrderFilledEvent):
        """
        This method is responsible for processing the order filled event. Here we will update the value of
        _total_executed_amount_backup, that can be used if the InFlightOrder
        is not available.
        """
        OrderBudgetGuard.note_fill(self.config.controller_id, side=event.trade_type)
        if self._is_paper_trade():
            order = self._paper_trade_orders.get(event.order_id)
            if order is not None:
                fill_id = event.exchange_trade_id or f"{event.order_id}:{event.timestamp}:{event.amount}:{event.price}"
                order.update_with_trade_update(TradeUpdate(
                    trade_id=fill_id,
                    client_order_id=event.order_id,
                    exchange_order_id=event.exchange_order_id or event.order_id,
                    trading_pair=event.trading_pair,
                    fill_timestamp=event.timestamp,
                    fill_price=event.price,
                    fill_base_amount=event.amount,
                    fill_quote_amount=event.amount * event.price,
                    fee=event.trade_fee,
                ))
        self.update_tracked_orders_with_order_id(event.order_id)
        self._record_tiny_exit_fill_event(event)
        self._record_merged_exit_fill_event(event)
        if self.config.tiny is not None and event.order_id == self._tiny_entry_order_id:
            fill_id = event.exchange_trade_id or f"{event.order_id}:{event.timestamp}:{event.amount}:{event.price}"
            fee_base = event.trade_fee.fee_amount_in_token(
                event.trading_pair, event.price, event.amount,
                self.config.trading_pair.split("-")[0],
            )
            self._record_tiny_entry_fill(
                fill_id, event.amount, event.amount * event.price, fee_base
            )
        is_exit_fill = event.order_id in self._loss_exit_orders
        is_risk_close_fill = (self._close_order is not None
                              and event.order_id == self._close_order.order_id)
        if (self._loss_exit is not None
                and self._loss_exit.state in (LossExitState.ACTIVATING, LossExitState.ACTIVE)
                and (is_exit_fill or is_risk_close_fill)):
            fill_id = event.exchange_trade_id or f"{event.order_id}:{event.timestamp}:{event.amount}:{event.price}"
            fill_key = (event.order_id, fill_id)
            tracked = (self._loss_exit_orders.get(event.order_id)
                       if is_exit_fill else self._close_order)
            order_fills = (getattr(tracked.order, "order_fills", None)
                           if tracked.order is not None else None)
            already_in_order = isinstance(order_fills, dict) and fill_id in order_fills
            if fill_key not in self._loss_exit_fill_events and not already_in_order:
                self._loss_exit_fill_events[fill_key] = event
                self._loss_exit_fill_ids.add(fill_id)
                self._loss_exit_filled_amount += event.amount

    def process_order_completed_event(self, _, market, event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        This method is responsible for processing the order completed event. Here we will check if the id is one of the
        tracked orders and update the state
        """
        if (self._loss_exit_activated and self._loss_exit.state == LossExitState.COMPLETED
                and event.order_id in self._loss_exit_terminal_order_ids):
            return
        if self._is_paper_trade():
            self._update_paper_trade_order_state(event, OrderState.FILLED)
        self._total_executed_amount_backup += event.base_asset_amount
        self.update_tracked_orders_with_order_id(event.order_id)
        if self.config.tiny is not None and event.order_id == self._tiny_entry_order_id:
            self._tiny_entry_terminal = True
            self._finalize_tiny_entry_if_ready()

        tracked_exit = (self._take_profit_limit_order
                        if self._take_profit_limit_order is not None
                        and self._take_profit_limit_order.order_id == event.order_id else None)
        if tracked_exit is not None:
            self._reconcile_merged_exit_order(tracked_exit)
            self._publish_tiny_merge_receipt(tracked_exit)
            self._clear_tiny_tp_renewal(event.order_id)

        historical_exit_order = self._loss_exit_orders.get(event.order_id)
        if historical_exit_order is not None:
            self._loss_exit_terminal_order_ids.add(event.order_id)
            if (self._take_profit_limit_order is None
                    or self._take_profit_limit_order.order_id == event.order_id):
                self._take_profit_limit_order = historical_exit_order
            completed_order = historical_exit_order
        else:
            completed_order = (self._take_profit_limit_order
                               if self._take_profit_limit_order
                               and self._take_profit_limit_order.order_id == event.order_id else None)
        if completed_order is not None:
            if self._loss_exit is not None:
                self._loss_exit_filled_amount = self.open_filled_amount
                self._loss_exit.terminate(completed=True)
                self._loss_exit_cancel_requested = False
            self.close_type = CloseType.TAKE_PROFIT
            self._close_order = completed_order
            self._status = RunnableStatus.SHUTTING_DOWN
            if historical_exit_order is not None:
                self._cancel_open_loss_exit_orders()

    def process_order_canceled_event(self, _, market: ConnectorBase, event: OrderCancelledEvent):
        """
        This method is responsible for processing the order canceled event
        """
        if (self._loss_exit_activated and self._loss_exit.state == LossExitState.COMPLETED
                and event.order_id in self._loss_exit_terminal_order_ids):
            self.logger().debug(f"Ignoring late cancellation for completed loss exit order {event.order_id}")
            return
        if self._is_paper_trade():
            self._update_paper_trade_order_state(event, OrderState.CANCELED)
        if self.config.tiny is not None and event.order_id == self._tiny_entry_order_id:
            self._tiny_entry_terminal = True
            self._finalize_tiny_entry_if_ready()
        if event.order_id in self._loss_exit_orders:
            self._loss_exit_terminal_order_ids.add(event.order_id)
        if self._close_order and event.order_id == self._close_order.order_id:
            self._failed_orders.append(self._close_order)
            self._close_order = None
        if self._open_order and event.order_id == self._open_order.order_id:
            self._failed_orders.append(self._open_order)
            self._open_order = None
        if self._take_profit_limit_order and event.order_id == self._take_profit_limit_order.order_id:
            cancelled_tp = self._take_profit_limit_order
            self._reconcile_merged_exit_order(cancelled_tp)
            self._publish_tiny_merge_receipt(cancelled_tp)
            place_pending_merge = (
                self._pending_l1_merge is not None
                and self._pending_l1_merge_order_id == event.order_id
            )
            if (self._loss_exit is not None and self._loss_exit.state == LossExitState.ACTIVE
                    and event.order_id in self._loss_exit_orders):
                self._loss_exit.note_order_failure(self._strategy.current_timestamp)
                self._loss_exit_last_error = "Active exit order cancelled externally; retry after cooldown"
            self._failed_orders.append(cancelled_tp)
            self._take_profit_limit_order = None
            self._loss_exit_cancel_requested = False
            if place_pending_merge:
                self._place_pending_l1_merge()
            elif self.config.tiny is not None and not self._tiny_merge_pending:
                self._place_tiny_tp_renewal_after_cancel(event.order_id)

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        """
        This method is responsible for processing the order failed event. Here we will add the InFlightOrder to the
        failed orders list.
        """
        if (self._loss_exit_activated and self._loss_exit.state == LossExitState.COMPLETED
                and event.order_id in self._loss_exit_terminal_order_ids):
            self.logger().debug(f"Ignoring late failure for completed loss exit order {event.order_id}")
            return
        message = event.error_message or ""
        if self.config.tiny is None and OrderBudgetGuard.is_no_budget_error(message):
            failure_side = self.config.side
            if ((self._take_profit_limit_order
                 and event.order_id == self._take_profit_limit_order.order_id)
                    or (self._close_order and event.order_id == self._close_order.order_id)
                    or event.order_id in self._loss_exit_orders):
                failure_side = self.close_order_side
            OrderBudgetGuard.note_no_budget(
                self.config.controller_id,
                self._strategy.current_timestamp,
                self.config.no_budget_retry_seconds,
                message,
                side=failure_side,
            )
        if self._is_paper_trade():
            self._update_paper_trade_order_state(event, OrderState.FAILED)
        if self.config.tiny is not None and event.order_id == self._tiny_entry_order_id:
            self._tiny_entry_terminal = True
            self._finalize_tiny_entry_if_ready()
        if event.order_id in self._loss_exit_orders:
            self._loss_exit_terminal_order_ids.add(event.order_id)
        if self._open_order and event.order_id == self._open_order.order_id:
            self._failed_orders.append(self._open_order)
            self._open_order = None
            self.logger().error(f"Open order failed {event.order_id}. Retrying {self._current_retries}/{self._max_retries}")
            self._current_retries += 1
        elif self._close_order and event.order_id == self._close_order.order_id:
            self._failed_orders.append(self._close_order)
            self._close_order = None
            self.logger().error(f"Close order failed {event.order_id}. Retrying {self._current_retries}/{self._max_retries}")
            self._current_retries += 1
        elif self._take_profit_limit_order and event.order_id == self._take_profit_limit_order.order_id:
            failed_tp = self._take_profit_limit_order
            # A terminal failure carries a known FAILED state: reconcile it like a
            # terminal cancellation before any merge receipt or replacement.
            self._reconcile_merged_exit_order(failed_tp)
            self._publish_tiny_merge_receipt(failed_tp)
            place_pending_merge = (
                self._pending_l1_merge is not None
                and self._pending_l1_merge_order_id == event.order_id
            )
            self._failed_orders.append(failed_tp)
            self._take_profit_limit_order = None
            self.logger().error(f"Take profit order failed {event.order_id}. Retrying {self._current_retries}/{self._max_retries}")
            if self._loss_exit is not None and self._loss_exit.state in (
                    LossExitState.ACTIVATING, LossExitState.ACTIVE):
                self._loss_exit.note_order_failure(self._strategy.current_timestamp)
                self._loss_exit_last_error = "Exit order failed; retry after cooldown"
                self._loss_exit_cancel_requested = False
            if place_pending_merge:
                self._place_pending_l1_merge()
            elif self.config.tiny is not None and not self._tiny_merge_pending:
                self._place_tiny_tp_renewal_after_cancel(event.order_id)

    def snapshot_recovery_state(self) -> Dict:
        from hummingbot.strategy_v2.executors.position_executor.recovery import ExecutorRuntimeRestorer
        return ExecutorRuntimeRestorer.snapshot(self)

    def restore_recovery_state(self, record: Dict, snapshots: Dict) -> None:
        from hummingbot.strategy_v2.executors.position_executor.recovery import ExecutorRuntimeRestorer
        ExecutorRuntimeRestorer.restore(self, record, snapshots)

    def get_custom_info(self) -> Dict:
        info = {
            "level_id": self.config.level_id,
            "current_position_average_price": self.entry_price,
            "current_market_price": self.current_market_price,
            "open_filled_amount": self.open_filled_amount,
            "close_filled_amount": self.close_filled_amount,
            "close_filled_amount_quote": self.close_filled_amount_quote,
            "remaining_position_amount": max(self.amount_to_close, Decimal("0")),
            "side": self.config.side,
            "current_retries": self._current_retries,
            "max_retries": self._max_retries,
            "close_price": self.close_price,
            "open_order_last_update": self._open_order.last_update_timestamp if self._open_order else None,
            "order_ids": [order.order_id for order in [self._open_order, self._close_order, self._take_profit_limit_order] if order],
            "open_order_id": self._open_order.order_id if self._open_order else None,
            "take_profit_order_id": (
                self._take_profit_limit_order.order_id if self._take_profit_limit_order else None
            ),
            "take_profit_order_open": bool(self._take_profit_limit_order and self._take_profit_limit_order.is_open),
            "take_profit_order_price": (
                str(self._take_profit_limit_order.price)
                if self._take_profit_limit_order and self._take_profit_limit_order.is_open else None
            ),
            "held_position_orders": self._held_position_orders,
            "no_budget_tp_cancel_requested": self._no_budget_tp_cancel_requested,
            "recovery_adopted": self._recovery_adopted,
            "merged_tiny_remaining_amount": sum(
                (lot.remaining_amount for lot in self.merged_exit_lots.values() if lot.cycle_id is not None),
                Decimal("0"),
            ),
            "merged_tiny_cycle_ids": [lot.cycle_id for lot in self.merged_exit_lots.values()
                                      if lot.cycle_id is not None],
            "merged_exit_lots": {lot_id: lot.model_dump() for lot_id, lot in self.merged_exit_lots.items()},
            "applied_tiny_merge_ids": sorted(self._applied_tiny_merge_ids),
            "pending_l1_merge": self._pending_l1_merge.model_dump() if self._pending_l1_merge else None,
            "tiny_merge_reconciliation_required": self._tiny_merge_reconciliation_required,
            "tiny_merge_rejected": self._tiny_merge_rejected,
            "tiny_merge_rejected_merge_id": self._tiny_merge_rejected_merge_id,
            "tiny_merge_rejected_reason": self._tiny_merge_rejected_reason,
        }
        if self.config.tiny is not None:
            info.update({
                "tiny_managed": True,
                "tiny_cycle_id": self.config.tiny.cycle_id,
                "tiny_parent_l1_executor_id": self.config.tiny.parent_l1_executor_id,
                "tiny_l1_generation": self.config.tiny.parent_l1_generation,
                "tiny_side": self.config.tiny.side,
                "tiny_entry_finished": self._tiny_entry_finished,
                "tiny_filled_amount": self._tiny_filled_amount,
                "tiny_cost_quote": self._tiny_filled_quote,
                "tiny_merge_pending": self._tiny_merge_pending,
                "tiny_merge_id": self._tiny_merge_id,
                "tiny_merge_ready": self._tiny_merge_ready,
                "tiny_merge_completed": self._tiny_merge_completed,
                "tiny_merge_finalized": self._tiny_merge_finalized,
                "tiny_merge_restored": self._tiny_merge_restored,
                "tiny_merge_remaining_amount": self._tiny_merge_remaining_amount,
                "tiny_merge_cost_basis": self._tiny_merge_cost_basis,
                "tiny_merge_cost_quote": self._tiny_merge_cost_basis,
                "tiny_merge_fill_checkpoint": list(self._tiny_merge_fill_checkpoint),
                "tiny_merge_take_profit_price": self._tiny_merge_take_profit_price,
            })
        if self._loss_exit is not None:
            info.update({
                "loss_exit_state": self._loss_exit.state.value,
                "loss_pct": str(self._loss_exit.loss_pct),
                "loss_condition_since": self._loss_exit.condition_since,
                "eligible_since": self._loss_exit.eligible_since,
                "last_successful_observation_at": self._loss_exit.last_successful_observation_at,
                "loss_exit_lock_held": self.loss_exit_lock_held,
                "loss_exit_reconciliation_required": self._loss_exit_order_reconciliation_required,
                "active_exit_order_id": self._take_profit_limit_order.order_id
                if self.loss_exit_lock_held and self._take_profit_limit_order else None,
                "active_exit_price": str(self._take_profit_limit_order.price)
                if self.loss_exit_lock_held and self._take_profit_limit_order else None,
                "remaining_exit_amount": str(self.amount_to_close) if self.loss_exit_lock_held else "0",
                "last_requote_at": self._loss_exit.last_requote_at,
                "requote_count": self._loss_exit.requote_count,
                "loss_exit_snapshot_at": self._strategy.current_timestamp,
                "last_error": self._loss_exit_last_error[:200] if self._loss_exit_last_error else None,
            })
        info.update(OrderBudgetGuard.snapshot(self.config.controller_id, self._strategy.current_timestamp))
        info["min_order_amount_quote"] = str(self.config.min_order_amount_quote)
        return info

    def to_format_status(self, scale=1.0):
        lines = []
        current_price = self.get_price(self.config.connector_name, self.config.trading_pair)
        amount_in_quote = self.entry_price * (self.open_filled_amount if self.open_filled_amount > Decimal("0") else self.config.amount)
        quote_asset = self.config.trading_pair.split("-")[1]
        if self.is_closed:
            lines.extend([f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Side: {self.config.side}
| Entry price: {self.entry_price:.6f} | Close price: {self.close_price:.6f} | Amount: {amount_in_quote:.4f} {quote_asset}
| Realized PNL: {self.trade_pnl_quote:.6f} {quote_asset} | Total Fee: {self.cum_fees_quote:.6f} {quote_asset}
| PNL (%): {self.net_pnl_pct * 100:.2f}% | PNL (abs): {self.net_pnl_quote:.6f} {quote_asset} | Close Type: {self.close_type}
"""])
        else:
            lines.extend([f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Side: {self.config.side} |
| Entry price: {self.entry_price:.6f} | Close price: {self.close_price:.6f} | Amount: {amount_in_quote:.4f} {quote_asset}
| Unrealized PNL: {self.trade_pnl_quote:.6f} {quote_asset} | Total Fee: {self.cum_fees_quote:.6f} {quote_asset}
| PNL (%): {self.net_pnl_pct * 100:.2f}% | PNL (abs): {self.net_pnl_quote:.6f} {quote_asset} | Close Type: {self.close_type}
        """])

        if self.is_trading:
            progress = 0
            if self.config.triple_barrier_config.time_limit:
                time_scale = int(scale * 60)
                seconds_remaining = (self.end_time - self._strategy.current_timestamp)
                time_progress = (self.config.triple_barrier_config.time_limit - seconds_remaining) / self.config.triple_barrier_config.time_limit
                time_bar = "".join(['*' if i < time_scale * time_progress else '-' for i in range(time_scale)])
                lines.extend([f"Time limit: {time_bar}"])

            if self.config.triple_barrier_config.take_profit and self.config.triple_barrier_config.stop_loss:
                price_scale = int(scale * 60)
                stop_loss_price = self.entry_price * (1 - self.config.triple_barrier_config.stop_loss) if self.config.side == TradeType.BUY \
                    else self.entry_price * (1 + self.config.triple_barrier_config.stop_loss)
                take_profit_price = self.entry_price * (1 + self.config.triple_barrier_config.take_profit) if self.config.side == TradeType.BUY \
                    else self.entry_price * (1 - self.config.triple_barrier_config.take_profit)
                if self.config.side == TradeType.BUY:
                    price_range = take_profit_price - stop_loss_price
                    progress = (current_price - stop_loss_price) / price_range
                elif self.config.side == TradeType.SELL:
                    price_range = stop_loss_price - take_profit_price
                    progress = (stop_loss_price - current_price) / price_range
                price_bar = [f'--{current_price:.5f}--' if i == int(price_scale * progress) else '-' for i in range(price_scale)]
                price_bar.insert(0, f"SL:{stop_loss_price:.5f}")
                price_bar.append(f"TP:{take_profit_price:.5f}")
                lines.extend(["".join(price_bar)])
            if self.config.triple_barrier_config.trailing_stop:
                lines.extend([f"Trailing stop pnl trigger: {self._trailing_stop_trigger_pct:.5f}"])
            lines.extend(["-----------------------------------------------------------------------------------------------------------"])
        return lines

    def control_trailing_stop(self):
        if self.config.triple_barrier_config.trailing_stop:
            net_pnl_pct = self.get_net_pnl_pct()
            if not self._trailing_stop_trigger_pct:
                if net_pnl_pct > self.config.triple_barrier_config.trailing_stop.activation_price:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta
            else:
                if net_pnl_pct < self._trailing_stop_trigger_pct:
                    self.place_close_order_and_cancel_open_orders(close_type=CloseType.TRAILING_STOP)
                if net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta > self._trailing_stop_trigger_pct:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta

    async def validate_sufficient_balance(self):
        if (self._open_order and self._open_order.is_done
                and self._take_profit_limit_order and self._take_profit_limit_order.is_open):
            return
        if self.is_perpetual:
            order_candidate = PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=self.config.amount,
                price=self.entry_price,
                leverage=Decimal(self.config.leverage),
            )
        else:
            order_candidate = OrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=self.config.amount,
                price=self.entry_price,
            )
        adjusted_order_candidates = self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if adjusted_order_candidates[0].amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            message = "Not enough budget to open position."
            if self.config.tiny is None:
                OrderBudgetGuard.note_no_budget(
                    self.config.controller_id,
                    self._strategy.current_timestamp,
                    self.config.no_budget_retry_seconds,
                    message,
                    side=self.config.side,
                )
            self.logger().error(message)
            self.stop()

    async def _sleep(self, delay: float):
        """
        This method is responsible for sleeping the executor for a specific time.

        :param delay: The time to sleep.
        :return: None
        """
        await asyncio.sleep(delay)
