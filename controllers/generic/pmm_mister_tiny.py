from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Optional
from uuid import uuid4


class TinyState(StrEnum):
    WAIT_L1 = "WAIT_L1"
    ENTRY_ACTIVE = "ENTRY_ACTIVE"
    ENTRY_CLOSING = "ENTRY_CLOSING"
    TP_ACTIVE = "TP_ACTIVE"
    DUAL_EXIT = "DUAL_EXIT"
    TP_WAIT_REFRESH = "TP_WAIT_REFRESH"
    MERGE_CANCELLING = "MERGE_CANCELLING"
    MERGED = "MERGED"
    RECONCILE = "RECONCILE"


@dataclass(frozen=True)
class TinyBand:
    generation: int
    buy_executor_id: str
    sell_executor_id: str
    buy_price: Decimal
    sell_price: Decimal


@dataclass(frozen=True)
class TinyTpView:
    cycle_id: str
    source_executor_id: str
    parent_l1_executor_id: str
    parent_l1_filled: bool
    price: Decimal
    status: str


@dataclass(frozen=True)
class TinyDecision:
    create_entries: bool = False
    retain_tp: bool = False
    prepare_merge: bool = False
    merge_cycle_id: Optional[str] = None
    reason: str = ""


class TinyCoordinator:
    def __init__(self):
        self.state = TinyState.WAIT_L1
        self.generation = 0
        self.not_before_generation = 0
        self.cycle_id = None
        self.cooldown_until = 0.0
        self.applied_merge_ids = set()
        self.merge_id = None
        self.merge_source_executor_id = None
        self.last_error = None

    def snapshot(self):
        return {
            "state": self.state.value,
            "cycle_id": self.cycle_id,
            "generation": self.generation,
            "not_before_generation": self.not_before_generation,
            "cooldown_until": self.cooldown_until,
            "applied_merge_ids": sorted(self.applied_merge_ids),
            "merge_id": self.merge_id,
            "merge_source_executor_id": self.merge_source_executor_id,
            "last_error": self.last_error,
        }

    def restore(self, data):
        self.state = TinyState(data.get("state", TinyState.WAIT_L1.value))
        self.cycle_id = data.get("cycle_id")
        self.generation = int(data.get("generation", 0))
        self.not_before_generation = int(data.get("not_before_generation", self.generation))
        self.cooldown_until = float(data.get("cooldown_until", 0))
        self.applied_merge_ids = set(data.get("applied_merge_ids", []))
        self.merge_id = data.get("merge_id")
        self.merge_source_executor_id = data.get("merge_source_executor_id")
        self.last_error = data.get("last_error")

    def can_start(self, generation: int, now: float) -> bool:
        return (
            generation > self.not_before_generation
            and now >= self.cooldown_until
            and self.state in {
                TinyState.WAIT_L1, TinyState.TP_WAIT_REFRESH, TinyState.MERGED
            }
        )

    def decide_l1(self, band, now, tp, budget_allowed):
        self.generation = band.generation
        if tp and tp.status in {"OPEN", "PARTIALLY_FILLED"}:
            outside = not band.buy_price <= tp.price <= band.sell_price
            if tp.parent_l1_filled and outside:
                self.state = TinyState.MERGE_CANCELLING
                return TinyDecision(prepare_merge=True, merge_cycle_id=tp.cycle_id)
            self.state = TinyState.TP_ACTIVE
            return TinyDecision(retain_tp=True)
        if not budget_allowed:
            return TinyDecision(reason="budget")
        if self.can_start(band.generation, now):
            self.not_before_generation = band.generation
            self.cycle_id = uuid4().hex
            self.state = TinyState.ENTRY_ACTIVE
            return TinyDecision(create_entries=True)
        return TinyDecision(reason="waiting")

    def note_entry_filled(self):
        self.state = TinyState.ENTRY_CLOSING

    def note_tp_closed(self, cycle_id, now, cooldown_seconds):
        self.cycle_id = cycle_id
        self.state = TinyState.TP_WAIT_REFRESH
        self.not_before_generation = self.generation
        self.cooldown_until = now + cooldown_seconds

    def note_merged(self, cycle_id, merge_id, now, cooldown_seconds):
        if merge_id in self.applied_merge_ids:
            return
        self.cycle_id = cycle_id
        self.applied_merge_ids.add(merge_id)
        self.state = TinyState.MERGED
        self.not_before_generation = self.generation
        self.cooldown_until = now + cooldown_seconds
