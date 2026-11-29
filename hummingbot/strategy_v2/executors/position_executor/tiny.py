from pydantic import BaseModel, ConfigDict

from hummingbot.core.data_type.common import TradeType


class TinyExecutionConfig(BaseModel):
    cycle_id: str
    parent_l1_executor_id: str
    parent_l1_generation: int
    side: TradeType
    model_config = ConfigDict(frozen=True)
