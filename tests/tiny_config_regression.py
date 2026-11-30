from decimal import Decimal

import pytest
from pydantic import ValidationError

from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from order_budget_controller_regression import make_config


def test_tiny_defaults_disabled_and_prices_stay_inside_l1():
    config = make_config()
    assert config.tiny_enabled is False
    assert config.tiny_order_type == OrderType.LIMIT_MAKER

    enabled = make_config(
        connector_name="binance",
        tiny_enabled=True,
        buy_spreads=[0.0028], sell_spreads=[0.0028],
        tiny_buy_spread="0.001", tiny_sell_spread="0.001",
    )
    reference = Decimal("700")
    assert enabled.tiny_price(reference, TradeType.BUY) == Decimal("699.300")
    assert enabled.tiny_price(reference, TradeType.SELL) == Decimal("700.700")


def test_tiny_spread_must_be_strictly_inside_l1():
    with pytest.raises(ValueError, match="tiny_buy_spread"):
        make_config(
            tiny_enabled=True,
            buy_spreads=[0.001], tiny_buy_spread="0.001",
            tiny_order_type=OrderType.LIMIT,
        )


def test_disabled_tiny_does_not_require_parameter_changes():
    config = make_config(tiny_enabled=False, tiny_buy_spread="0.9")
    assert config.tiny_enabled is False


def test_tiny_execution_metadata_is_frozen_and_optional():
    from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExecutionConfig

    executor = PositionExecutorConfig(
        id="executor-1",
        trading_pair="BTC-USDT",
        connector_name="binance_paper_trade",
        side=TradeType.BUY,
        amount=Decimal("1"),
    )
    assert executor.tiny is None

    tiny = TinyExecutionConfig(
        cycle_id="cycle-1",
        parent_l1_executor_id="executor-1",
        parent_l1_generation=0,
        side=TradeType.BUY,
    )
    with pytest.raises(ValidationError):
        tiny.cycle_id = "cycle-2"

    executor_with_tiny = PositionExecutorConfig(
        id="executor-2",
        trading_pair="BTC-USDT",
        connector_name="binance_paper_trade",
        side=TradeType.BUY,
        amount=Decimal("1"),
        tiny=tiny,
    )
    assert executor_with_tiny.tiny == tiny


def test_tiny_order_type_parses_actual_yaml_limit_maker():
    from pathlib import Path

    import yaml
    from controllers.generic.pmm_mister_loss_exit import PMMisterLossExitConfig

    path = Path("controllers/generic/pmm_mister_loss_exit.example.yml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["tiny_order_type"] == "LIMIT_MAKER"

    config = PMMisterLossExitConfig(**data)

    assert config.tiny_order_type == OrderType.LIMIT_MAKER


def test_tiny_order_type_parses_string_limit():
    assert make_config(tiny_order_type="LIMIT").tiny_order_type == OrderType.LIMIT


@pytest.mark.parametrize("value", ["MARKET", "NOT_AN_ORDER"])
def test_tiny_order_type_rejects_invalid_values(value):
    with pytest.raises(ValidationError):
        make_config(
            tiny_enabled=True,
            buy_spreads=[0.0028], sell_spreads=[0.0028],
            tiny_buy_spread="0.001", tiny_sell_spread="0.001",
            tiny_order_type=value,
        )
