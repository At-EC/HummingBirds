from decimal import Decimal, localcontext
from typing import Dict, Optional

from pydantic import BaseModel, ConfigDict

from hummingbot.core.data_type.common import TradeType


class TinyExecutionConfig(BaseModel):
    cycle_id: str
    parent_l1_executor_id: str
    parent_l1_generation: int
    side: TradeType
    model_config = ConfigDict(frozen=True)


class TinyExitLot(BaseModel):
    lot_id: str
    cycle_id: Optional[str]
    entry_quote: Decimal
    remaining_amount: Decimal
    side: TradeType = TradeType.BUY
    exited_amount: Decimal = Decimal("0")
    exit_quote: Decimal = Decimal("0")
    fees_quote: Decimal = Decimal("0")

    @property
    def realized_pnl_quote(self) -> Decimal:
        """Realized lot PnL, with entry cost prorated to the exited base."""
        original_amount = self.remaining_amount + self.exited_amount
        if original_amount <= 0:
            return Decimal("0")
        exited_cost = self.entry_quote * self.exited_amount / original_amount
        gross_pnl = (self.exit_quote - exited_cost if self.side == TradeType.BUY
                     else exited_cost - self.exit_quote)
        return gross_pnl - self.fees_quote


class TinyMergeReceipt(BaseModel):
    merge_id: str
    cycle_id: str
    source_executor_id: str
    amount: Decimal
    price: Decimal


def allocate_exit_fill(lots: Dict[str, TinyExitLot], amount: Decimal, quote: Decimal, fees: Decimal):
    """Allocate one merged exit fill using every lot's pre-fill remaining amount."""
    values = (amount, quote, fees)
    if any(not value.is_finite() or value < 0 for value in values):
        raise ValueError("exit fill values must be finite and non-negative")
    if any(not lot.remaining_amount.is_finite() or lot.remaining_amount < 0 for lot in lots.values()):
        raise ValueError("negative virtual lot remaining")
    active = [lot for lot in lots.values() if lot.remaining_amount > 0]
    total = sum((lot.remaining_amount for lot in active), Decimal("0"))
    if amount > total:
        raise ValueError("exit fill exceeds merged remaining amount")
    if amount == 0:
        if quote != 0 or fees != 0:
            raise ValueError("zero base fill cannot carry quote or fees")
        return
    if total <= 0:
        raise ValueError("exit fill exceeds merged remaining amount")

    # Calculate every delta before mutating any lot. The final active lot receives
    # residuals so repeated Decimal rounding cannot break exact conservation.
    with localcontext() as context:
        context.prec = 50
        deltas = []
        base_left, quote_left, fees_left = amount, quote, fees
        for index, lot in enumerate(active):
            last = index == len(active) - 1
            if amount == total:
                base = lot.remaining_amount
            else:
                ratio = lot.remaining_amount / total
                base = base_left if last else amount * ratio
            exit_quote = quote_left if last else quote * lot.remaining_amount / total
            fee = fees_left if last else fees * lot.remaining_amount / total
            new_remaining = lot.remaining_amount - base
            if new_remaining < 0:
                raise ValueError("negative virtual lot remaining")
            deltas.append((lot, base, exit_quote, fee, new_remaining))
            base_left -= base
            quote_left -= exit_quote
            fees_left -= fee

        for lot, base, exit_quote, fee, new_remaining in deltas:
            lot.remaining_amount = new_remaining
            lot.exited_amount += base
            lot.exit_quote += exit_quote
            lot.fees_quote += fee
