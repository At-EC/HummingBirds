from decimal import Decimal
from typing import Optional, TypeVar

from pydantic import BaseModel

from hummingbot.strategy_v2.executors.data_types import ExecutorConfigBase

ExecutorConfigType = TypeVar("ExecutorConfigType", bound=ExecutorConfigBase)


class ExecutorAction(BaseModel):
    """
    Base class for bot actions.
    """
    controller_id: Optional[str] = "main"


class CreateExecutorAction(ExecutorAction):
    """
    Action to create an executor.
    """
    executor_config: ExecutorConfigType


class StopExecutorAction(ExecutorAction):
    """
    Action to stop an executor.
    """
    executor_id: str
    keep_position: Optional[bool] = False


class FinishTinyEntryAction(ExecutorAction):
    """Finish one Tiny entry without closing its filled position."""
    executor_id: str
    cycle_id: str


class StoreExecutorAction(ExecutorAction):
    """
    Action to store an executor.
    """
    executor_id: str


class ActivateLossExitAction(ExecutorAction):
    """Activate loss exit on one already eligible PositionExecutor."""
    executor_id: str


class CancelTakeProfitAction(ExecutorAction):
    """Cancel a distant TP to release budget without placing an exit order."""
    executor_id: str


class PrepareTinyMergeAction(ExecutorAction):
    """Cancel and reconcile one Tiny TP before merging its remaining position."""
    executor_id: str
    cycle_id: str
    merge_id: str


class MergeTinyPositionAction(ExecutorAction):
    """Merge one reconciled Tiny remainder into an existing L1 TP."""
    executor_id: str
    source_executor_id: str
    cycle_id: str
    merge_id: str
    remaining_amount: Decimal
    cost_quote: Decimal


class FinalizeTinyMergeAction(ExecutorAction):
    """End the source Tiny executor after the merged L1 TP is acknowledged."""
    executor_id: str
    cycle_id: str
    merge_id: str


class RestoreTinyExitAction(ExecutorAction):
    """Restore the source Tiny TP when its L1 merge cannot proceed."""
    executor_id: str
    cycle_id: str
