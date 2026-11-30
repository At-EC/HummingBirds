import pytest
from pydantic import ValidationError

from hummingbot.core.data_type.common import OrderType
from order_budget_controller_regression import make_config


PAPER_LIMIT_MAKER_ERROR = "PaperTradeExchange does not support LIMIT_MAKER; use LIMIT"


def assert_paper_limit_maker_error(exc_info, field_name):
    message = str(exc_info.value)
    assert PAPER_LIMIT_MAKER_ERROR in message
    assert field_name in message


def test_paper_rejects_explicit_limit_maker_entry_and_take_profit():
    with pytest.raises(ValidationError) as exc_info:
        make_config(
            open_order_type=OrderType.LIMIT_MAKER,
            take_profit_order_type=OrderType.LIMIT_MAKER,
        )

    assert_paper_limit_maker_error(exc_info, "open_order_type")
    assert_paper_limit_maker_error(exc_info, "take_profit_order_type")
    assert "tiny_order_type" not in str(exc_info.value)


@pytest.mark.parametrize(
    "field_name",
    ["open_order_type", "take_profit_order_type", "tiny_order_type"],
)
def test_paper_rejects_explicit_limit_maker_for_active_order_field(field_name):
    values = {
        "open_order_type": OrderType.LIMIT,
        "take_profit_order_type": OrderType.LIMIT,
        "tiny_enabled": True,
        "buy_spreads": [0.0028],
        "sell_spreads": [0.0028],
        "tiny_order_type": OrderType.LIMIT,
        field_name: OrderType.LIMIT_MAKER,
    }

    with pytest.raises(ValidationError) as exc_info:
        make_config(**values)

    assert_paper_limit_maker_error(exc_info, field_name)


def test_non_paper_still_accepts_limit_maker_for_all_order_fields():
    config = make_config(
        connector_name="binance",
        open_order_type=OrderType.LIMIT_MAKER,
        take_profit_order_type=OrderType.LIMIT_MAKER,
        tiny_order_type=OrderType.LIMIT_MAKER,
        tiny_enabled=True,
        buy_spreads=[0.0028],
        sell_spreads=[0.0028],
    )

    assert config.open_order_type == OrderType.LIMIT_MAKER
    assert config.take_profit_order_type == OrderType.LIMIT_MAKER
    assert config.tiny_order_type == OrderType.LIMIT_MAKER


def test_paper_accepts_limit_for_all_active_order_fields():
    config = make_config(
        open_order_type=OrderType.LIMIT,
        take_profit_order_type=OrderType.LIMIT,
        tiny_enabled=True,
        buy_spreads=[0.0028],
        sell_spreads=[0.0028],
        tiny_order_type=OrderType.LIMIT,
    )

    assert config.open_order_type == OrderType.LIMIT
    assert config.take_profit_order_type == OrderType.LIMIT
    assert config.tiny_order_type == OrderType.LIMIT


def test_paper_disabled_tiny_ignores_limit_maker_default():
    config = make_config(
        open_order_type=OrderType.LIMIT,
        take_profit_order_type=OrderType.LIMIT,
        tiny_enabled=False,
    )

    assert config.tiny_order_type == OrderType.LIMIT_MAKER


def test_paper_disabled_tiny_does_not_hide_invalid_entry_and_take_profit():
    with pytest.raises(ValidationError) as exc_info:
        make_config(
            open_order_type=OrderType.LIMIT_MAKER,
            take_profit_order_type=OrderType.LIMIT_MAKER,
            tiny_enabled=False,
            tiny_order_type=OrderType.LIMIT_MAKER,
        )

    assert_paper_limit_maker_error(exc_info, "open_order_type")
    assert_paper_limit_maker_error(exc_info, "take_profit_order_type")
    assert "tiny_order_type" not in str(exc_info.value)


@pytest.mark.parametrize("take_profit", [None, ""])
def test_paper_without_take_profit_ignores_limit_maker_type(take_profit):
    config = make_config(
        open_order_type=OrderType.LIMIT,
        take_profit=take_profit,
        take_profit_order_type=OrderType.LIMIT_MAKER,
        tiny_enabled=False,
    )

    assert config.take_profit is None
